# SPDX-License-Identifier: MIT
"""MRT imports on the controller (P6f, doc 11 §2.6): upload or download a RIB dump, scan it once
in the background, preview a choice of peers, and give the engine the prefix lists of a run.

Layout: <data_dir>/mrt/<id>/ holds the dump (`dump`), its index (`dump.idx`), `meta.json` and
cached selections (`sel-<hash>.json`)."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import shutil
import time
import urllib.request
from pathlib import Path

from tgen import mrt
from tgen.prefixes import DEFAULT_EXCLUDE

MAX_BYTES = 4 * 1024 ** 3              # a RIPE RIS rrc00 bview is about 0.5 GB compressed
ID_RE = re.compile(r"^m-\d{8}-\d{6}-[0-9a-f]{4}$")


class MrtStoreError(ValueError):
    pass


def lab_exclude(cfg, extra: list[str] | None = None) -> list[str]:
    """Networks an imported prefix must not overlap: the traffic subnet, the /24 of every node's
    management and traffic address, reserved addresses, and the user's own list (limits)."""
    out = list(DEFAULT_EXCLUDE)
    for n in cfg.nodes:
        for ip in (n.mgmt_ip, n.traffic_ip):
            if ip:
                out.append(str(ipaddress.ip_network(f"{ip}/24", strict=False)))
    for ip in cfg.reserved_ips:
        out.append(str(ipaddress.ip_network(ip, strict=False)))
    out += list(extra or [])
    return sorted(set(out), key=lambda s: (ipaddress.ip_network(s).version, ipaddress.ip_network(s)))


def check_url(url: str, allow_private: bool = False) -> None:
    """P7c (SSRF): the controller fetches only from public addresses, so a URL cannot reach the
    agents, the DUTs or the controller itself. controller.toml mrt_fetch_private = true lifts it
    (a local mirror)."""
    import socket
    from urllib.parse import urlsplit
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise MrtStoreError("give an http(s) URL of an MRT RIB file")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise MrtStoreError(f"cannot resolve {u.hostname}: {e}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise MrtStoreError(f"{u.hostname} is {ip}, not a public address; downloads go only to public servers")


def _opener(allow_private: bool):
    class Redirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            check_url(newurl, allow_private)        # every redirect target too
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    return urllib.request.build_opener(Redirect)


class MrtStore:
    def __init__(self, cfg):
        self.cfg = cfg
        self.allow_private = bool((getattr(cfg, "raw", None) or {}).get("mrt_fetch_private", False))
        self.root = Path(cfg.data_dir) / "mrt"
        self.root.mkdir(parents=True, exist_ok=True)
        self.tasks: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ meta
    def _dir(self, mid: str) -> Path:
        if not ID_RE.match(mid or ""):
            raise MrtStoreError("bad MRT import id")
        d = self.root / mid
        if not d.is_dir():
            raise KeyError(mid)
        return d

    def _meta(self, d: Path) -> dict:
        return json.loads((d / "meta.json").read_text())

    def _save(self, d: Path, meta: dict) -> None:
        tmp = d / "meta.json.part"
        tmp.write_text(json.dumps(meta))
        tmp.replace(d / "meta.json")

    def _new(self, name: str, source: str) -> tuple[str, Path, dict]:
        mid = time.strftime("m-%Y%m%d-%H%M%S-") + hashlib.sha1(f"{time.time_ns()}{name}".encode()).hexdigest()[:4]
        d = self.root / mid
        d.mkdir()
        meta = {"id": mid, "name": name, "source": source, "created": int(time.time()), "size": 0,
                "state": "receiving", "progress": 0.0, "error": None, "info": None}
        self._save(d, meta)
        return mid, d, meta

    def list(self) -> list[dict]:
        out = []
        for d in sorted(self.root.iterdir(), reverse=True):
            if d.is_dir() and ID_RE.match(d.name) and (d / "meta.json").exists():
                m = self._meta(d)
                out.append(self._brief(m))
        return out

    @staticmethod
    def _brief(m: dict) -> dict:
        b = {k: m[k] for k in ("id", "name", "source", "created", "size", "state", "progress", "error")}
        if m.get("info"):
            i = m["info"]
            b.update(format=i["format"], collector=i["collector"], view=i["view"], time=i["time"],
                     v4_prefixes=i["v4_prefixes"], v6_prefixes=i["v6_prefixes"], peer_count=len(i["peers"]),
                     full_tables=sum(1 for p in i["peers"] if p["v4"] >= 0.8 * max(1, i["v4_prefixes"])))
        return b

    def get(self, mid: str) -> dict:
        return self._meta(self._dir(mid))

    def delete(self, mid: str) -> None:
        d = self._dir(mid)
        t = self.tasks.pop(mid, None)
        if t and not t.done():
            t.cancel()
        shutil.rmtree(d, ignore_errors=True)

    # ------------------------------------------------------------------ input
    async def upload(self, name: str, chunks) -> dict:
        """Raw request body, streamed to disk; the scan then runs in the background."""
        mid, d, meta = self._new(_safe(name), "upload")
        size = 0
        try:
            with open(d / "dump", "wb") as f:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise MrtStoreError(f"file larger than {MAX_BYTES // 1024 ** 3} GB")
                    f.write(chunk)
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
        if not size:
            shutil.rmtree(d, ignore_errors=True)
            raise MrtStoreError("empty file")
        meta.update(size=size, state="scanning")
        self._save(d, meta)
        self.tasks[mid] = asyncio.create_task(self._scan(mid, d, meta))
        return self._brief(meta)

    async def fetch(self, url: str) -> dict:
        """Download on the controller (RIPE RIS / RouteViews URL), then scan."""
        if not re.match(r"^https?://[^\s/]+/\S+$", url or ""):
            raise MrtStoreError("give an http(s) URL of an MRT RIB file")
        await asyncio.to_thread(check_url, url, self.allow_private)   # P7c: no requests into the lab
        name = _safe(url.rstrip("/").rsplit("/", 1)[-1])
        mid, d, meta = self._new(name, url)
        meta["state"] = "downloading"
        self._save(d, meta)
        self.tasks[mid] = asyncio.create_task(self._download_then_scan(mid, d, meta, url))
        return self._brief(meta)

    async def _download_then_scan(self, mid: str, d: Path, meta: dict, url: str) -> None:
        def get():
            req = urllib.request.Request(url, headers={"User-Agent": "tgen-controller"})
            with _opener(self.allow_private).open(req, timeout=60) as r, open(d / "dump", "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                size, last = 0, 0.0
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    size += len(b)
                    if size > MAX_BYTES:
                        raise MrtStoreError(f"file larger than {MAX_BYTES // 1024 ** 3} GB")
                    f.write(b)
                    if total and size / total - last >= 0.02:
                        last = size / total
                        meta.update(progress=round(last, 3), size=size)
                        self._save(d, meta)
                return size
        try:
            size = await asyncio.to_thread(get)
            meta.update(size=size, state="scanning", progress=0.0)
            self._save(d, meta)
        except Exception as e:  # noqa: BLE001
            meta.update(state="error", error=f"download failed: {e}"[:300])
            self._save(d, meta)
            (d / "dump").unlink(missing_ok=True)
            return
        await self._scan(mid, d, meta)

    async def _scan(self, mid: str, d: Path, meta: dict) -> None:
        def prog(p: float) -> None:
            meta["progress"] = round(p, 3)
            self._save(d, meta)
        try:
            info = await asyncio.to_thread(mrt.scan, d / "dump", d / "dump.idx", prog)
            meta.update(state="ready", progress=1.0, info=info)
        except Exception as e:  # noqa: BLE001
            meta.update(state="error", error=str(e)[:300])
        self._save(d, meta)

    # ------------------------------------------------------------------ selection
    def selection(self, mid: str, peers: list[int], max_total: int | None, max_per_router: int | None,
                  exclude: list[str], seed: int = 1, with_prefixes: bool = True) -> dict:
        """Cached by its parameters (the preview and the run that follows read the same file)."""
        d = self._dir(mid)
        meta = self._meta(d)
        if meta["state"] != "ready":
            raise MrtStoreError(f"MRT import {mid} is {meta['state']}")
        n = len(meta["info"]["peers"])
        bad = [p for p in peers if p < 0 or p >= n]
        if bad:
            raise MrtStoreError(f"peer {bad[0]} is not in the dump's peer table (0-{n - 1})")
        key = json.dumps([peers, max_total, max_per_router, exclude, seed])
        f = d / f"sel-{hashlib.sha1(key.encode()).hexdigest()[:16]}.json"
        if f.exists():
            sel = json.loads(f.read_text())
        else:
            sel = mrt.select(d / "dump.idx", peers, max_total, max_per_router, exclude, seed)
            tmp = f.with_suffix(".part")
            tmp.write_text(json.dumps(sel))
            tmp.replace(f)
        bypeer = {p["i"]: p for p in meta["info"]["peers"]}
        sel["routers"] = [{"peer": p, "ip": bypeer[p]["ip"], "asn": bypeer[p]["asn"], "prefixes": c}
                          for p, c in zip(sel["peers"], sel["counts"])]
        sel["name"], sel["id"], sel["exclude"] = meta["name"], mid, exclude
        if not with_prefixes:
            sel.pop("prefixes", None)
        return sel


def _safe(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name or "").name)[:80]
    return s or "dump"
