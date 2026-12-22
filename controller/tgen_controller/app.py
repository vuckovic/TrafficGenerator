# SPDX-License-Identifier: MIT
"""HTTP API and WebSocket (docs/08 §3)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from . import REPO, __version__, auth
from .engine import LIMIT_DEFAULTS, Busy, Engine, LimitError
from .health import Health
from .live import Hub
from .scenario import PRESETS, Dut, MrtSource, Scenario
from .advisor import PARAMS as ADVISOR_PARAMS, AdvisorError, AdvisorRunner
from .scheme import STEPS, SchemeError, SchemeRunner
from .settings import Settings, load
from .store import Store, now_ms

log = logging.getLogger("tgen.controller")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


class Login(BaseModel):
    password: str


class PasswordChange(BaseModel):
    current: str
    new: str = Field(min_length=10, max_length=200)


class DutLogSettings(BaseModel):
    platform: str = Field("auto", pattern="^(auto|cisco|mikrotik|bird|frr)$")
    offset: float | str = "auto"

    @field_validator("offset")
    @classmethod
    def _off(cls, v):
        if isinstance(v, str) and v != "auto":
            raise ValueError("offset is 'auto' or a number of seconds")
        if not isinstance(v, str) and abs(v) > 86400 * 2:
            raise ValueError("offset larger than two days")
        return v


class Notes(BaseModel):
    notes: str = Field("", max_length=20000)


class Limits(BaseModel):
    """S3 safety limits."""
    max_routers: int = Field(ge=1, le=600)
    max_prefixes_total: int = Field(ge=1, le=10_000_000)
    max_duration_s: float = Field(ge=60, le=86400)
    max_rate_mbps: float = Field(gt=0, le=1000)
    subnet_allow: list[str] = Field(default_factory=list, max_length=50)
    # P6f: networks MRT prefixes must not overlap (on top of the lab subnets), and whether MRT
    # prefixes (real public addresses) may go to a hardware DUT, which installs them in its FIB
    mrt_exclude: list[str] = Field(default_factory=list, max_length=200)
    mrt_on_hardware: bool = False
    # P7c retention: 0 = no limit
    keep_runs: int = Field(0, ge=0, le=100000)
    keep_runs_gb: float = Field(10.0, ge=0, le=10000)
    keep_mrt: int = Field(5, ge=0, le=1000)


class PinBody(BaseModel):
    pinned: bool


class MrtFetch(BaseModel):
    """P6f: download an MRT dump on the controller. Module level: with postponed annotations
    FastAPI cannot see a model defined inside create_app and takes it for a query parameter."""
    url: str = Field(max_length=500)


class MrtPreview(MrtSource):
    seed: int = 1


class DutAction(BaseModel):
    password: str | None = None
    enable: str | None = None
    snmp_community: str | None = Field(None, max_length=64)
    routers: int = Field(60, ge=1, le=600)
    role: str | None = None


class DutRequest(BaseModel):
    """U14 buttons for any device: a profile, explicit fields, or both (as a scenario's dut)."""
    dut: Dut
    routers: int = Field(60, ge=1, le=600)


DUT_ACTIONS = ("test", "preview", "push", "remove", "status", "snmp")


class DutSmoke(BaseModel):
    routers: int = Field(ge=1, le=600)
    prefixes: int = Field(ge=1, le=1_000_000)


class DutSeries(DutSmoke):
    rates: list[float] = Field(min_length=1, max_length=20)
    mrai: list[Literal["default", 0]] = Field(default_factory=lambda: ["default"], min_length=1, max_length=2)

    @field_validator("rates")
    @classmethod
    def _rates(cls, v):
        if any(r <= 0 or r > 100000 for r in v):
            raise ValueError("rates are prefixes/s per router, above 0")
        return sorted(set(v))


class DutScale(BaseModel):
    steps: list[tuple[int, int]] = Field(min_length=1, max_length=20)

    @field_validator("steps")
    @classmethod
    def _steps(cls, v):
        if any(not (1 <= r <= 600 and 1 <= p <= 1_000_000) for r, p in v):
            raise ValueError("steps are [routers 1-600, prefixes 1-1000000]")
        return v


class DutProfile(BaseModel):
    """One row of the DUT table (Nodes & settings). Same fields as deploy/duts.example.toml; no secrets."""
    model_config = {"extra": "forbid"}
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
    label: str | None = Field(None, max_length=120)
    adapter: Literal["mikrotik", "cisco", "bird-ssh", "frr", "quagga"]
    peer_ip: str
    ssh_host: str | None = Field(None, max_length=253, pattern=r"^[A-Za-z0-9.:_-]+$")
    ssh_port: int | None = Field(None, ge=1, le=65535)
    user: str | None = Field(None, max_length=64, pattern=r"^[^\s]+$")
    asn: int | None = Field(None, ge=1, le=4294967295)
    role: Literal["router", "route_reflector", "route_server"] = "router"
    link_mbps: int | None = Field(None, ge=1, le=100000)
    max_routes: int | None = Field(None, ge=1, le=100_000_000)
    min_free_mem_pct: float | None = Field(None, ge=0, le=90)
    ssh_legacy: bool = False
    interface: str | None = Field(None, max_length=64, pattern=r"^[^\s]+$")
    mrai_s: float | None = Field(None, ge=0, le=600)
    device_mrai_s: float | None = Field(None, ge=0, le=600)
    snmp: bool = False
    snmp_host: str | None = Field(None, max_length=253, pattern=r"^[A-Za-z0-9.:_-]+$")
    snmp_port: int | None = Field(None, ge=1, le=65535)
    smoke: DutSmoke | None = None
    series: DutSeries | None = None
    scale: DutScale | None = None

    @field_validator("peer_ip")
    @classmethod
    def _ip(cls, v):
        import ipaddress
        return str(ipaddress.IPv4Address(v.strip()))

    def stored(self) -> dict:
        """What goes into duts.json: set fields only, false flags left out."""
        d = self.model_dump(exclude={"name"}, exclude_none=True)
        for k in ("ssh_legacy", "snmp"):
            if not d.get(k):
                d.pop(k, None)
        if "scale" in d:
            d["scale"]["steps"] = [list(s) for s in d["scale"]["steps"]]
        return {k: v for k, v in d.items() if v != ""}


class SchemeDevice(BaseModel):
    profile: str
    password: str | None = None    # kept in memory for the scheme only
    enable: str | None = None


class SchemeRequest(BaseModel):
    """K2-K6: devices in order, steps, pause between runs, stop a device on failure."""
    devices: list[SchemeDevice] = Field(min_length=1, max_length=20)
    steps: list[str] = list(STEPS)
    pause_s: float = Field(30, ge=0, le=600)
    stop_on_failure: bool = True


class AdvisorDim(BaseModel):
    param: str
    values: list[str] = Field(min_length=1, max_length=12)

    @field_validator("param")
    @classmethod
    def _param(cls, v):
        if v not in ADVISOR_PARAMS:
            raise ValueError(f"param must be one of {', '.join(ADVISOR_PARAMS)}")
        return v


class AdvisorSearch(BaseModel):
    """RFC 2544 binary search: top and lowest rate (total L1 Mbit/s), resolution, loss threshold, trial length."""
    max_mbps: float = Field(992, gt=0)
    min_mbps: float = Field(5, gt=0)
    resolution_pct: float = Field(2, ge=0.5, le=25)
    loss_pct: float = Field(0, ge=0, le=5)
    trial_s: float = Field(30, ge=10, le=600)
    ramp_s: float = Field(2, ge=0, le=30)
    pause_s: float = Field(2, ge=0, le=120)


class AdvisorRequest(BaseModel):
    name: str = "advisor"
    base: dict
    dims: list[AdvisorDim] = Field(min_length=1, max_length=2)
    search: AdvisorSearch = AdvisorSearch()


class SchemePlanRequest(BaseModel):
    devices: list[str] = Field(min_length=1, max_length=20)
    steps: list[str] = list(STEPS)
    pause_s: float = Field(30, ge=0, le=600)


def create_app(cfg: Settings | None = None) -> FastAPI:
    cfg = cfg or load()
    health = Health()
    hub = Hub(health)
    store = Store(cfg.db_path)
    engine = Engine(cfg, store, health, hub)
    schemes = SchemeRunner(engine, store, hub, cfg)
    advisor = AdvisorRunner(engine, store, hub)
    lockout = auth.Lockout()
    started = time.time()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        for rid in store.fail_unfinished():   # §4.3: a restart during a run fails it
            store.event(rid, "run", "error", "controller restarted during the run")
        store.fail_unfinished_schemes()
        store.fail_unfinished_sweeps()
        await engine.prune()                  # P7c retention
        from .versions import check
        app.state.version_warnings = await asyncio.to_thread(check)
        for w in app.state.version_warnings:  # P7c: not the versions the acceptance run passed with
            log.warning("version check: %s", w)
        mon = asyncio.create_task(health.loop_monitor())
        yield
        mon.cancel()
        if schemes.active():
            schemes.stop_flag.set()
        if advisor.active():
            advisor.stop_flag.set()
        if engine.ctx and engine.task and not engine.task.done():
            await engine.stop(engine.ctx.id, "controller shutting down")
            with contextlib.suppress(Exception):
                await asyncio.wait_for(engine.task, 60)
        await engine.client.aclose()
        engine.pool.shutdown(cancel_futures=True)

    app = FastAPI(title="tgen-controller", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url="/api/openapi.json")
    app.state.cfg, app.state.engine, app.state.store, app.state.health, app.state.hub = cfg, engine, store, health, hub
    app.state.schemes = schemes
    app.state.advisor = advisor

    @app.middleware("http")
    async def timing(request: Request, call_next):
        t0 = time.perf_counter()
        resp = await call_next(request)
        health.request((time.perf_counter() - t0) * 1000)
        if not request.url.path.startswith("/api/") and "cache-control" not in resp.headers:
            # page, scripts, labels: always revalidate (ETag), so an update never mixes old and new modules
            resp.headers["Cache-Control"] = "no-cache"
        # P7c security headers (Caddy adds HSTS); scripts only from this site, no framing
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    sess = {"epoch": int(store.setting("session_epoch", 0) or 0)}   # P7c: a password change ends all sessions

    def need_session(request: Request) -> None:
        if not auth.valid_token(cfg.secret, request.cookies.get(auth.COOKIE), sess["epoch"]):
            raise HTTPException(401, "login required")

    def set_session(response: Response) -> None:
        response.set_cookie(auth.COOKIE, auth.make_token(cfg.secret, cfg.session_hours, sess["epoch"]), httponly=True,
                            samesite="strict", secure=cfg.secure_cookie, max_age=int(cfg.session_hours * 3600))

    S = [Depends(need_session)]

    # ---------------------------------------------------------- session
    @app.post("/api/login")
    async def login(body: Login, request: Request, response: Response):
        addr = request.client.host if request.client else "?"
        wait = lockout.is_blocked(addr)
        if wait:
            raise HTTPException(429, f"too many failed logins, try again in {int(wait // 60) + 1} min")
        ph = store.setting("password_hash") or cfg.password_hash     # changed in the page (S6) wins over the file
        ok = bool(ph) and await asyncio.to_thread(auth.check_password, body.password, ph)
        if not ok:
            lockout.failure(addr)
            raise HTTPException(401, "wrong password")
        lockout.success(addr)
        set_session(response)
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(response: Response):
        response.delete_cookie(auth.COOKIE)
        return {"ok": True}

    @app.get("/api/me", dependencies=S)
    async def me():
        return {"user": "admin"}

    @app.post("/api/password", dependencies=S)
    async def change_password(body: PasswordChange, request: Request, response: Response):
        """S6: the new hash goes to the database (the controller cannot write /etc); set-password resets it.
        P7c: wrong current passwords count toward the lock-out, and every other session ends."""
        addr = request.client.host if request.client else "?"
        wait = lockout.is_blocked(addr)
        if wait:
            raise HTTPException(429, f"too many failed attempts, try again in {int(wait // 60) + 1} min")
        ph = store.setting("password_hash") or cfg.password_hash
        if not (ph and await asyncio.to_thread(auth.check_password, body.current, ph)):
            lockout.failure(addr)
            raise HTTPException(403, "current password is wrong")
        store.set_setting("password_hash", await asyncio.to_thread(auth.hash_password, body.new))
        sess["epoch"] += 1
        store.set_setting("session_epoch", sess["epoch"])
        set_session(response)                 # this browser stays logged in
        return {"ok": True}

    # ---------------------------------------------------------- settings (S1, S3)
    @app.get("/api/settings/limits", dependencies=S)
    async def get_limits():
        return {"limits": engine.limits(), "defaults": dict(LIMIT_DEFAULTS, max_duration_s=float(cfg.max_duration_s))}

    @app.put("/api/settings/limits", dependencies=S)
    async def put_limits(body: Limits):
        import ipaddress
        try:
            nets = [str(ipaddress.ip_network(n.strip(), strict=False)) for n in body.subnet_allow if n.strip()]
            mex = [str(ipaddress.ip_network(n.strip(), strict=False)) for n in body.mrt_exclude if n.strip()]
        except ValueError as e:
            raise HTTPException(422, f"subnet: {e}")
        if engine.task and not engine.task.done():
            raise HTTPException(409, "a run is active")
        store.set_setting("limits", body.model_dump() | {"subnet_allow": nets, "mrt_exclude": mex})
        return {"limits": engine.limits()}

    # ---------------------------------------------------------- storage (P7c retention)
    @app.get("/api/settings/storage", dependencies=S)
    async def get_storage():
        from .retention import usage
        return await asyncio.to_thread(usage, store, engine.mrt, cfg.data_dir)

    @app.post("/api/settings/storage/prune", dependencies=S)
    async def prune_now():
        if engine.task and not engine.task.done():
            raise HTTPException(409, "a run is active")
        return await engine.prune()

    @app.post("/api/nodes/{name}/restart", dependencies=S)
    async def restart_agent(name: str):
        if engine.task and not engine.task.done() or schemes.active() or advisor.active():
            raise HTTPException(409, "a run, test scheme or advisor sweep is active")
        ag = next((a for a in engine.agents() if a.node.name == name), None)
        if not ag:
            raise HTTPException(404, "no such node")
        try:
            await ag.restart()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"{name}: {e}")
        return {"ok": True}

    # ---------------------------------------------------------- status
    @app.get("/api/health")
    async def get_health():
        c = engine.ctx
        return {"version": __version__, "uptime_s": round(time.time() - started), "health": health.snapshot(),
                "violations": health.violations(), "run_max": health.run_max,
                "version_warnings": getattr(app.state, "version_warnings", []),
                "run": {"id": c.id, "state": c.state} if c else None,
                "scheme": {"id": schemes.doc["id"], "state": schemes.doc["state"]} if schemes.doc else None,
                "advisor": {"id": advisor.doc["id"], "state": advisor.doc["state"]} if advisor.doc else None}

    @app.get("/api/cluster", dependencies=S)
    async def cluster():
        return {"controller_node": cfg.controller_node, "nodes": await engine.cluster()}

    @app.get("/api/presets", dependencies=S)
    async def presets():
        return PRESETS

    @app.get("/api/duts", dependencies=S)
    async def duts():
        from tgen import inventory
        safe = ("label", "adapter", "peer_ip", "ssh_host", "user", "asn", "role", "link_mbps", "max_routes",
                "min_free_mem_pct", "ssh_legacy", "interface", "mrai_s", "device_mrai_s", "smoke", "series", "scale",
                "snmp", "snmp_host", "snmp_port")
        from tgen.snmp import available, community_env
        return {name: {k: v for k, v in p.items() if k in safe} | {
                    "password_set": bool(os.environ.get(inventory.password_env(name))),
                    "snmp_set": bool(os.environ.get(community_env(name))), "snmp_tools": available()}
                for name, p in inventory.load().items()}

    # ---------------------------------------------------------- DUT table (Nodes & settings)
    def _inv_edit(fn) -> dict:
        from tgen import inventory
        if engine.task and not engine.task.done() or schemes.active():
            raise HTTPException(409, "a run or test scheme is active")
        try:
            raw = inventory.load_raw()
            fn(raw)
            inventory.save(raw)
        except inventory.InventoryError as e:
            raise HTTPException(422, str(e))
        return {"devices": raw, "file": str(inventory.path())}

    def _no_node_ip(d: DutProfile) -> None:
        # TRAFFIC_RESERVED is not checked: it lists the DUTs, to keep emulated routers off their addresses
        taken = {n.traffic_ip: n.name for n in cfg.nodes}
        if d.peer_ip in taken:
            raise HTTPException(422, f"{d.peer_ip} is used by {taken[d.peer_ip]}")

    @app.get("/api/inventory", dependencies=S)
    async def inventory_get():
        """The DUT table as stored (no defaults filled in), for the editor."""
        from tgen import inventory
        try:
            return {"devices": inventory.load_raw(), "file": str(inventory.path())}
        except inventory.InventoryError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/inventory", status_code=201, dependencies=S)
    async def inventory_add(body: DutProfile):
        _no_node_ip(body)

        def add(raw):
            if body.name in raw:
                raise HTTPException(409, f"a device named {body.name} exists")
            raw[body.name] = body.stored()
        r = _inv_edit(add)
        log.info("DUT %s added (%s %s)", body.name, body.adapter, body.peer_ip)
        return r

    @app.put("/api/inventory/{name}", dependencies=S)
    async def inventory_put(name: str, body: DutProfile):
        """Change a device; body.name differs from name to rename it (keeps its place in the table)."""
        _no_node_ip(body)

        def put(raw):
            if name not in raw:
                raise HTTPException(404, f"no device {name}")
            if body.name != name and body.name in raw:
                raise HTTPException(409, f"a device named {body.name} exists")
            items = [(body.name, body.stored()) if k == name else (k, v) for k, v in raw.items()]
            raw.clear()
            raw.update(items)
        r = _inv_edit(put)
        log.info("DUT %s changed%s", name, f" (now {body.name})" if body.name != name else "")
        return r

    @app.delete("/api/inventory/{name}", dependencies=S)
    async def inventory_delete(name: str):
        def rm(raw):
            if name not in raw:
                raise HTTPException(404, f"no device {name}")
            del raw[name]
        r = _inv_edit(rm)
        log.info("DUT %s removed", name)
        return r

    def _dut_guard(action: str) -> None:
        if action not in DUT_ACTIONS:
            raise HTTPException(404, f"unknown action {action}")
        if action in ("push", "remove") and (engine.task and not engine.task.done() or schemes.active() or advisor.active()):
            raise HTTPException(409, "a run or test scheme is active")

    @app.post("/api/duts/{profile}/{action}", dependencies=S)
    async def dut_action(profile: str, action: str, body: DutAction):
        _dut_guard(action)
        d = Dut(profile=profile, role=body.role, password=body.password, enable=body.enable, snmp_community=body.snmp_community)
        return await asyncio.to_thread(_dut_action, d, action, body.routers) | {"profile": profile}

    @app.post("/api/dut/{action}", dependencies=S)
    async def dut_action_any(action: str, body: DutRequest):
        _dut_guard(action)
        return await asyncio.to_thread(_dut_action, body.dut, action, body.routers)

    # ---------------------------------------------------------- test scheme (P3c-2, K1-K12)
    @app.post("/api/schemes/plan", dependencies=S)
    async def scheme_plan(body: SchemePlanRequest):
        from tgen import inventory
        inv = inventory.load()
        bad = [n for n in body.devices if n not in inv]
        if bad:
            raise HTTPException(422, "unknown devices: " + ", ".join(bad))
        return SchemeRunner.plan(inv, body.devices, body.steps, body.pause_s)

    @app.post("/api/schemes", status_code=202, dependencies=S)
    async def scheme_start(body: SchemeRequest):
        try:
            sid = await schemes.start([d.model_dump() | {"password": d.password, "enable": d.enable} for d in body.devices],
                                      body.steps, body.pause_s, body.stop_on_failure)
        except SchemeError as e:
            raise HTTPException(409 if "running" in str(e) or "active" in str(e) else 422, str(e))
        return {"id": sid}

    @app.get("/api/schemes", dependencies=S)
    async def scheme_list():
        return [{k: d.get(k) for k in ("id", "state", "created_ms", "ended_ms", "devices", "steps", "error")}
                for d in store.schemes(50)]

    @app.get("/api/schemes/{sid}", dependencies=S)
    async def scheme_get(sid: str):
        d = schemes.doc if schemes.doc and schemes.doc["id"] == sid else store.scheme(sid)
        if not d:
            raise HTTPException(404, "no such scheme")
        return d

    @app.post("/api/schemes/{sid}/stop", dependencies=S)
    async def scheme_stop(sid: str):
        if not (schemes.doc and schemes.doc["id"] == sid and await schemes.stop()):
            raise HTTPException(409, "scheme is not running")
        return {"ok": True}

    # ---------------------------------------------------------- advisor sweep (P7f, docs/14)
    def _advisor_args(body: AdvisorRequest) -> tuple:
        base = dict(body.base)
        base.pop("rate_kpps", None)
        return base, [d.model_dump() for d in body.dims], body.search.model_dump()

    @app.post("/api/advisor/plan", dependencies=S)
    async def advisor_plan(body: AdvisorRequest):
        base, dims, search = _advisor_args(body)
        try:
            pl = AdvisorRunner.plan(base, dims, search)
        except AdvisorError as e:
            raise HTTPException(422, str(e))
        return {"profiles": [{"label": p["label"], "values": p["values"]} for p in pl["profiles"]],
                "trials_max": pl["trials_max"], "estimate_s": pl["estimate_s"]}

    @app.post("/api/advisor", status_code=202, dependencies=S)
    async def advisor_start(body: AdvisorRequest):
        base, dims, search = _advisor_args(body)
        try:
            aid = await advisor.start(body.name.strip() or "advisor", base, dims, search)
        except AdvisorError as e:
            raise HTTPException(409 if "running" in str(e) or "active" in str(e) else 422, str(e))
        return {"id": aid}

    @app.get("/api/advisor", dependencies=S)
    async def advisor_list():
        return [{k: d.get(k) for k in ("id", "name", "state", "created_ms", "ended_ms", "error")}
                | {"dims": [x["param"] for x in d.get("dims", [])]} for d in store.sweeps(50)]

    @app.get("/api/advisor/{aid}", dependencies=S)
    async def advisor_get(aid: str):
        d = advisor.doc if advisor.doc and advisor.doc["id"] == aid else store.sweep(aid)
        if not d:
            raise HTTPException(404, "no such sweep")
        return d

    @app.post("/api/advisor/{aid}/stop", dependencies=S)
    async def advisor_stop(aid: str):
        if not (advisor.doc and advisor.doc["id"] == aid and await advisor.stop()):
            raise HTTPException(409, "sweep is not running")
        return {"ok": True}

    @app.get("/api/topology", dependencies=S)
    async def topology():
        return _topology()

    def _topology() -> dict:
        """K12: the lab as configured (cluster.env, controller.toml, duts.toml). No secrets."""
        from tgen import inventory
        from tgen_p2 import load_env
        env = load_env(Path(cfg.raw.get("cluster_env") or REPO / "deploy" / "cluster.env"))
        devs = [{"profile": n, "label": p["label"], "adapter": p["adapter"], "bgp_ip": p["peer_ip"],
                 "ssh_ip": p["ssh_host"], "asn": p.get("asn", 64500), "interface": p.get("interface"),
                 "link_mbps": p.get("link_mbps"), "role": p.get("role")} for n, p in inventory.load().items()]
        return {"nodes": [{"name": n.name, "mgmt_ip": n.mgmt_ip, "test_ip": n.traffic_ip,
                           "controller": n.name == cfg.controller_node, "agent_port": int(env.get("AGENT_PORT") or 7700)}
                          for n in cfg.nodes],
                "devices": devs,
                "mgmt_net": f'{env.get("MGMT_PREFIX", "192.168.100")}.0/{env.get("MGMT_CIDR", 24)}',
                "test_net": f'{env.get("TRAFFIC_PREFIX", "10.100.0")}.0/{env.get("TRAFFIC_CIDR", 24)}',
                "gateway": cfg.raw.get("gateway") or env.get("MGMT_GW") or None,
                "public": cfg.raw.get("public_url"), "board_switch": cfg.raw.get("board_switch", "DeskPi Super6C"),
                "router_first_ip": f'{env.get("TRAFFIC_PREFIX", "10.100.0")}.20',
                "lab_switch": cfg.raw.get("lab_switch")}

    @app.get("/api/i18n")
    async def i18n():
        return _i18n()

    # ---------------------------------------------------------- MRT import (P6f, D4)
    from .mrtstore import MrtStoreError

    @app.get("/api/mrt", dependencies=S)
    async def mrt_list():
        return {"imports": engine.mrt.list()}

    @app.post("/api/mrt", status_code=202, dependencies=S)
    async def mrt_upload(request: Request, name: str = "dump"):
        """Raw body (the dump as it is, plain, .gz or .bz2), streamed to disk; the scan runs in the background."""
        try:
            return await engine.mrt.upload(name, request.stream())
        except MrtStoreError as e:
            raise HTTPException(413 if "larger" in str(e) else 422, str(e))

    @app.post("/api/mrt/fetch", status_code=202, dependencies=S)
    async def mrt_fetch(body: MrtFetch):
        try:
            return await engine.mrt.fetch(body.url.strip())
        except MrtStoreError as e:
            raise HTTPException(422, str(e))

    def _mrt_get(mid: str) -> dict:
        try:
            return engine.mrt.get(mid)
        except KeyError:
            raise HTTPException(404, "no such MRT import")
        except MrtStoreError as e:
            raise HTTPException(422, str(e))

    @app.get("/api/mrt/{mid}", dependencies=S)
    async def mrt_get(mid: str):
        m = _mrt_get(mid)
        if m.get("info"):   # the full-table share helps pick peers
            n4 = max(1, m["info"]["v4_prefixes"])
            for p in m["info"]["peers"]:
                p["full"] = p["v4"] >= 0.8 * n4
        return m

    @app.delete("/api/mrt/{mid}", dependencies=S)
    async def mrt_delete(mid: str):
        _mrt_get(mid)
        engine.mrt.delete(mid)
        return {"ok": True}

    @app.post("/api/mrt/{mid}/preview", dependencies=S)
    async def mrt_preview(mid: str, body: dict):
        """Counts per router after duplicates, lab overlaps and caps; the run reuses this selection."""
        _mrt_get(mid)
        try:
            m = MrtPreview.model_validate(body | {"id": mid})
        except ValidationError as e:
            raise HTTPException(422, str(e)[:1000])
        try:
            return await engine.mrt_select(m, m.seed, with_prefixes=False)
        except LimitError as e:
            raise HTTPException(422, str(e))

    # ---------------------------------------------------------- runs
    @app.post("/api/runs", status_code=202, dependencies=S)
    async def create_run(request: Request):
        try:
            sc = Scenario.model_validate((await request.json()).get("scenario"))
        except (ValidationError, ValueError, AttributeError) as e:
            raise HTTPException(422, str(e)[:2000])
        try:
            rid = await engine.start(sc)
        except Busy as e:
            raise HTTPException(409, str(e))
        except LimitError as e:
            raise HTTPException(422, str(e))
        return {"id": rid}

    @app.get("/api/runs", dependencies=S)
    async def list_runs(limit: int = 50):
        return store.runs(min(max(limit, 1), 500))

    def _get(rid: str) -> dict:
        r = store.run(rid)
        if not r:
            raise HTTPException(404, "no such run")
        return r

    @app.get("/api/runs/{rid}", dependencies=S)
    async def get_run(rid: str):
        r = _get(rid)
        return r | {"phases": store.phases(rid), "events": store.events(rid)}

    @app.get("/api/runs/{rid}/ticks", dependencies=S)
    async def get_ticks(rid: str):
        _get(rid)
        return store.ticks(rid)

    @app.post("/api/runs/{rid}/stop", dependencies=S)
    async def stop_run(rid: str):
        _get(rid)
        if not await engine.stop(rid):
            raise HTTPException(409, "run is not active")
        return {"ok": True}

    @app.get("/api/runs/{rid}/report", dependencies=S)
    async def report(rid: str):
        f = Path(_get(rid)["dir"]) / "report.json"
        if not f.exists():
            raise HTTPException(404, "no report (yet)")
        return JSONResponse(json.loads(f.read_text()))

    @app.get("/api/runs/{rid}/figures", dependencies=S)
    async def figures(rid: str):
        """F1-F12 data (P4); runs analysed before P4 get it with Regenerate."""
        d = Path(_get(rid)["dir"])
        f = d / "figures.json"
        if not f.exists():
            err = d / "figures-error.txt"
            raise HTTPException(404, err.read_text().strip() if err.exists() else "no figures (regenerate the report)")
        return Response(f.read_text(), media_type="application/json")

    # ---------------------------------------------------------- DUT logs (P5, L1-L6)
    @app.get("/api/runs/{rid}/dutlog", dependencies=S)
    async def dutlog(rid: str):
        d = Path(_get(rid)["dir"])
        f = d / "dut-events.json"
        files = sorted(p.name for p in (d / "dutlogs").iterdir()) if (d / "dutlogs").is_dir() else []
        if not f.exists():
            err = d / "dutlog-error.txt"
            return {"missing": True, "uploads": files, "error": err.read_text().strip() if err.exists() else None,
                    "has_log": (d / "dut-bgp.log").exists()}
        return Response(json.dumps(json.loads(f.read_text()) | {"uploads": files}), media_type="application/json")

    @app.post("/api/runs/{rid}/dutlog/files", dependencies=S)
    async def dutlog_upload(rid: str, request: Request, name: str):
        """L1: one file per request, raw body (.txt/.log/.gz, at most 50 MB); the analysis runs again."""
        d = Path(_get(rid)["dir"])
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).name)[:80]
        if not safe or safe.startswith(".") or not re.search(r"\.(txt|log|gz)$", safe, re.I):
            raise HTTPException(422, "file must be .txt, .log or .gz")
        cap = 50 * 1024 * 1024               # P7c: checked while reading, not after the whole body is in memory
        if int(request.headers.get("content-length") or 0) > cap:
            raise HTTPException(413, "file larger than 50 MB")
        buf = bytearray()
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > cap:
                raise HTTPException(413, "file larger than 50 MB")
        body = bytes(buf)
        (d / "dutlogs").mkdir(exist_ok=True)
        (d / "dutlogs" / safe).write_bytes(body)
        store.event(rid, "dut", "info", f"DUT log uploaded: {safe} ({len(body)} bytes)")
        return await _dutlog_again(rid)

    @app.delete("/api/runs/{rid}/dutlog/files/{fname}", dependencies=S)
    async def dutlog_delete(rid: str, fname: str):
        d = Path(_get(rid)["dir"]) / "dutlogs"
        f = d / Path(fname).name
        if not f.is_file():
            raise HTTPException(404, "no such file")
        f.unlink()
        return await _dutlog_again(rid)

    @app.put("/api/runs/{rid}/dutlog/settings", dependencies=S)
    async def dutlog_settings(rid: str, body: DutLogSettings):
        """L3, L4: platform (auto or fixed) and clock offset (auto or seconds, DUT clock minus ours)."""
        d = Path(_get(rid)["dir"])
        (d / "dutlog-settings.json").write_text(json.dumps({"platform": body.platform, "offset": body.offset}))
        return await _dutlog_again(rid)

    async def _dutlog_again(rid: str):
        try:
            await engine.regenerate(rid)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return await dutlog(rid)

    @app.get("/api/runs/{rid}/report.csv", dependencies=S)
    async def report_csv(rid: str):
        """X1 export: the report's figures as metric,value rows (lists of values are left out)."""
        import csv
        import io
        r = _get(rid)
        f = Path(r["dir"]) / "report.json"
        if not f.exists():
            raise HTTPException(404, "no report (yet)")
        rep = json.loads(f.read_text())
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["metric", "value"])

        def walk(p: str, v) -> None:
            if isinstance(v, dict):
                for k, x in v.items():
                    walk(f"{p}.{k}" if p else k, x)
            elif isinstance(v, list):
                if p == "gate":
                    for g in v:
                        w.writerow([f"gate.{g['name']}", "INFO" if g["passed"] is None else "PASS" if g["passed"] else "FAIL"])
                elif all(not isinstance(x, (dict, list)) for x in v) and len(v) <= 20:
                    w.writerow([p, " ".join(map(str, v))])
            else:
                w.writerow([p, "" if v is None else v])
        walk("", rep)
        if r.get("notes"):
            w.writerow(["notes", r["notes"]])
        return Response(out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{rid}-report.csv"'})

    @app.put("/api/runs/{rid}/pin", dependencies=S)
    async def pin_run(rid: str, body: PinBody):
        if not store.run(rid):
            raise HTTPException(404, "no such run")
        store.pin(rid, body.pinned)
        return {"id": rid, "pinned": body.pinned}

    @app.put("/api/runs/{rid}/notes", dependencies=S)
    async def put_notes(rid: str, body: Notes):
        _get(rid)
        store.update_run(rid, notes=body.notes)
        return {"ok": True}

    @app.post("/api/runs/{rid}/regenerate", dependencies=S)
    async def regenerate(rid: str):
        _get(rid)
        try:
            return {"summary": await engine.regenerate(rid)}
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.get("/api/runs/{rid}/files", dependencies=S)
    async def files(rid: str):
        d = Path(_get(rid)["dir"])
        return [{"name": p.name, "bytes": p.stat().st_size} for p in sorted(d.iterdir()) if p.is_file()]

    @app.get("/api/runs/{rid}/files/{name}", dependencies=S)
    async def file(rid: str, name: str):
        d = Path(_get(rid)["dir"]).resolve()
        f = (d / name).resolve()
        if f.parent != d or not f.is_file():
            raise HTTPException(404, "no such file")
        return FileResponse(f)

    @app.delete("/api/runs/{rid}", dependencies=S)
    async def delete_run(rid: str):
        _get(rid)
        if not engine.delete_run(rid):
            raise HTTPException(409, "run is still active")
        return {"ok": True}

    # ---------------------------------------------------------- live
    @app.websocket("/ws/live")
    async def live(ws: WebSocket):
        if not auth.valid_token(cfg.secret, ws.cookies.get(auth.COOKIE), sess["epoch"]):
            await ws.close(code=4401)
            return
        origin = ws.headers.get("origin")       # P7c: no cross-site WebSocket (CSWSH)
        if origin and origin.split("://", 1)[-1] != ws.headers.get("host"):
            await ws.close(code=4403)
            return
        await ws.accept()
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            await hub.serve(ws)

    def _dut_action(d: Dut, action: str, routers: int) -> dict:
        from .dutspec import action as dut_action, snmp_test
        try:
            if action == "snmp":
                return snmp_test(d)
            return dut_action(d, action, routers, str(cfg.raw.get("cluster_env") or REPO / "deploy" / "cluster.env"))
        except ValueError as e:
            raise HTTPException(422, str(e))

    _i18n_cache: dict = {}

    def _i18n() -> dict:
        """ui/i18n/labels.csv as JSON: languages (from the _lang.* rows) and texts."""
        import csv
        f = REPO / "ui" / "i18n" / "labels.csv"
        m = f.stat().st_mtime
        if _i18n_cache.get("m") != m:
            rows = list(csv.reader(f.open(encoding="utf-8")))
            langs = rows[0][2:]
            meta = {r[0][6:]: r[2:] for r in rows[1:] if r and r[0].startswith("_lang.")}
            _i18n_cache.update(m=m, data={
                "languages": [{"tag": tag, **{k: v[i] for k, v in meta.items() if i < len(v)}} for i, tag in enumerate(langs)],
                "texts": {r[0]: {tag: r[2 + i] for i, tag in enumerate(langs) if 2 + i < len(r) and r[2 + i]}
                          for r in rows[1:] if r and not r[0].startswith("_lang.")}})
        return _i18n_cache["data"]

    # ---------------------------------------------------------- web interface (P3c), same origin
    flags = REPO / "ui" / "i18n" / "flags"
    web = Path(cfg.raw.get("web_dir") or REPO / "ui" / "web")
    if flags.is_dir():
        app.mount("/i18n/flags", StaticFiles(directory=flags), name="flags")
    if web.is_dir():
        app.mount("/", StaticFiles(directory=web, html=True), name="web")

    return app
