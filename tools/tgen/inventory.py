# SPDX-License-Identifier: MIT
"""DUT inventory: the devices under test, one profile per device.

Where it is read from, first match wins:
  TGEN_DUTS_STORE           the controller's own table (set by the controller to
                            <data_dir>/duts.json; edited on the Nodes & settings page)
  TGEN_DUTS_FILE            tests
  /var/lib/tgen/duts.json   the controller's table, if this user can read it (sudo)
  deploy/duts.toml          a customised file in the checkout
  deploy/duts.example.toml  the lab as shipped
The first time the controller starts without duts.json it copies the file it would
otherwise read into it; from then on the web table is the configuration. A device that
duts.example.toml gains later is added to the table once (add_shipped); removing it sticks.

A profile fills in command-line defaults; anything given on the command line wins.
All peer addresses are kept out of the router pool.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ADAPTERS = {"mikrotik", "cisco", "bird-ssh", "frr", "quagga"}
ROLES = {"router", "route_reflector", "route_server"}

# profile field -> argparse dest (tgen_p2.py / tgen_dut.py)
ARG_MAP = {"adapter": "dut", "peer_ip": "dut_ip", "ssh_host": "dut_ssh_host", "ssh_port": "dut_port",
           "user": "dut_user", "asn": "dut_asn", "role": "role", "max_routes": "dut_max_routes",
           "min_free_mem_pct": "dut_min_free_mem_pct", "link_mbps": "dut_link_mbps",
           "ssh_legacy": "dut_ssh_legacy", "interface": "dut_interface", "mrai_s": "dut_mrai"}


class InventoryError(ValueError):
    pass


STORE_DEFAULT = Path("/var/lib/tgen/duts.json")
SHIPPED = REPO / "deploy" / "duts.example.toml"
SHIPPED_FIRST = ("mikrotik", "asr920", "c1841")     # in every table written before "shipped" was recorded
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
SECRET_KEYS = ("snmp_community", "community", "password")


def path() -> Path:
    if os.environ.get("TGEN_DUTS_STORE"):           # the controller's table
        return Path(os.environ["TGEN_DUTS_STORE"])
    return source_path()


def source_path() -> Path:
    """The inventory as the files give it, ignoring the controller's own store variable."""
    if os.environ.get("TGEN_DUTS_FILE"):            # tests
        return Path(os.environ["TGEN_DUTS_FILE"])
    if os.access(STORE_DEFAULT, os.R_OK):
        return STORE_DEFAULT
    own = REPO / "deploy" / "duts.toml"
    return own if own.exists() else SHIPPED


def load_raw(p: Path | None = None) -> dict[str, dict]:
    """The profiles as stored (no defaults filled in), TOML or JSON by file suffix."""
    p = p or path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text()) if p.suffix == ".json" else tomllib.loads(p.read_text())
    except (tomllib.TOMLDecodeError, json.JSONDecodeError) as e:
        raise InventoryError(f"{p}: {e}") from e
    if isinstance(data, dict) and isinstance(data.get("devices"), dict):    # duts.json
        data = data["devices"]
    return {n: d for n, d in data.items() if isinstance(d, dict)}


def check(name: str, d: dict, where: str = "inventory") -> None:
    """Raises InventoryError when a profile is not usable."""
    if not NAME_RE.match(name or ""):
        raise InventoryError(f"{where} [{name}]: name must be 1-32 letters, digits, - or _")
    if d.get("adapter") not in ADAPTERS:
        raise InventoryError(f"{where} [{name}]: adapter must be one of {sorted(ADAPTERS)}")
    if not d.get("peer_ip"):
        raise InventoryError(f"{where} [{name}]: peer_ip missing")
    try:
        ipaddress.IPv4Address(str(d["peer_ip"]))
    except ValueError:
        raise InventoryError(f"{where} [{name}]: peer_ip {d['peer_ip']!r} is not an IPv4 address") from None
    if any(k in d for k in SECRET_KEYS):
        raise InventoryError(f"{where} [{name}]: no secrets in the inventory: use TGEN_DUT_PASSWORD_* / TGEN_DUT_SNMP_* "
                             "in /etc/tgen/dut-passwords.env")
    if d.get("role", "router") not in ROLES:
        raise InventoryError(f"{where} [{name}]: role must be one of {sorted(ROLES)}")


def load(p: Path | None = None) -> dict[str, dict]:
    p = p or path()
    out = {}
    for name, d in load_raw(p).items():
        check(name, d, str(p))
        d = dict(d)
        d.setdefault("label", name)
        d.setdefault("ssh_host", d["peer_ip"])
        d.setdefault("role", "router")
        d.setdefault("link_mbps", 1000)
        d.setdefault("min_free_mem_pct", 0)
        d.setdefault("ssh_legacy", False)
        d["name"] = name
        out[name] = d
    return out


def _shipped(store: Path) -> list[str]:
    """Devices of duts.example.toml the table has already been offered."""
    if not store.exists():
        return list(load_raw(SHIPPED))
    data = json.loads(store.read_text())
    return list(data["shipped"]) if isinstance(data.get("shipped"), list) else list(SHIPPED_FIRST)


def save(raw: dict[str, dict], p: Path | None = None, shipped: list[str] | None = None) -> Path:
    """Write the controller's table (JSON), atomically. Checks every profile and that no two
    devices share a BGP address."""
    p = p or path()
    if p.suffix != ".json":
        raise InventoryError(f"{p}: only the controller's duts.json can be written")
    seen: dict[str, str] = {}
    for name, d in raw.items():
        check(name, d, p.name)
        ip = str(d["peer_ip"])
        if ip in seen:
            raise InventoryError(f"{name} and {seen[ip]} have the same BGP address {ip}")
        seen[ip] = name
    shipped = _shipped(p) if shipped is None else shipped
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "shipped": shipped, "devices": raw}, indent=2) + "\n")
    tmp.chmod(0o640)
    tmp.replace(p)
    return p


def seed(store: Path) -> bool:
    """First start of the controller: copy the file inventory into its table. True if copied."""
    if store.exists():
        return False
    raw = load_raw(source_path())
    for n, d in raw.items():
        check(n, d, source_path().name)
    save(raw, store)
    return True


def add_shipped(store: Path) -> list[str]:
    """Controller start: add the devices duts.example.toml gained since this table was written,
    each one once. A name or BGP address already in the table is left as it is. Returns the
    names added."""
    known, lab = _shipped(store), load_raw(SHIPPED)
    new = [n for n in lab if n not in known]
    if not new:
        return []
    raw = load_raw(store)
    ips = {str(d.get("peer_ip")) for d in raw.values()}
    added = [n for n in new if n not in raw and str(lab[n]["peer_ip"]) not in ips]
    raw.update({n: lab[n] for n in added})
    save(raw, store, shipped=known + new)
    return added


def reserved_ips(inv: dict[str, dict] | None = None) -> list[str]:
    inv = load() if inv is None else inv
    return [d["peer_ip"] for d in inv.values()]


def effective_mrai(prof: dict | None, override: float | None = None) -> float:
    """Seconds the DUT may hold back updates per neighbour (MRAI): what we push, else what
    the device does by default (profile device_mrai_s), else 0."""
    if override is not None:
        return float(override)
    if not prof:
        return 0.0
    return float(prof["mrai_s"] if prof.get("mrai_s") is not None else prof.get("device_mrai_s", 0))


def password_env(name: str) -> str:
    return "TGEN_DUT_PASSWORD_" + "".join(c if c.isalnum() else "_" for c in name).upper()


def apply_profile(ap: argparse.ArgumentParser, argv: list[str] | None = None) -> dict | None:
    """If --dut-profile NAME is given, set the parser's defaults from that profile
    (call before ap.parse_args). Also maps TGEN_DUT_PASSWORD_<NAME> to
    TGEN_DUT_PASSWORD (the device's own password wins). Returns the profile or None."""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--dut-profile", default=None)
    known, _ = pre.parse_known_args(argv)
    if not known.dut_profile:
        return None
    inv = load()
    if known.dut_profile not in inv:
        ap.error(f"unknown --dut-profile {known.dut_profile}; profiles in {path().name}: {', '.join(inv) or 'none'}")
    prof = inv[known.dut_profile]
    dests = {a.dest for a in ap._actions}
    ap.set_defaults(**{dest: prof[k] for k, dest in ARG_MAP.items() if k in prof and dest in dests})
    pw = os.environ.get(password_env(prof["name"]))
    if pw:      # the device's own password wins over a general TGEN_DUT_PASSWORD left in the shell
        os.environ["TGEN_DUT_PASSWORD"] = pw
    return prof
