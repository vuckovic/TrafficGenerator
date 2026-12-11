# SPDX-License-Identifier: MIT
"""P7c: the software versions the controller runs on, checked against the versions it was
tested with (tested-versions.json beside this file, from the acceptance run on the cluster).

A different major.minor of a listed package is a warning at start-up (log and /api/health),
never a refusal: Debian security updates change only the patch level."""
from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
from importlib import metadata
from pathlib import Path

TESTED_FILE = Path(__file__).with_name("tested-versions.json")
# Debian package -> Python distribution (fallback when dpkg is not there, e.g. a venv)
PACKAGES = {"python3-fastapi": "fastapi", "python3-starlette": "starlette", "python3-uvicorn": "uvicorn",
            "python3-httpx": "httpx", "python3-pydantic": "pydantic", "python3-websockets": "websockets",
            "python3-netmiko": "netmiko", "sshpass": None, "snmp": None, "caddy": None}


def installed() -> dict:
    out = {"python3": platform.python_version()}
    dpkg = {}
    if shutil.which("dpkg-query"):
        r = subprocess.run(["dpkg-query", "-W", "-f", "${Package} ${Version} ${db:Status-Abbrev}\\n", *PACKAGES],
                           capture_output=True, text=True)
        for line in r.stdout.splitlines():
            p = line.split()
            if len(p) >= 3 and p[2].startswith("ii"):
                dpkg[p[0]] = p[1]
    for deb, dist in PACKAGES.items():
        if deb in dpkg:
            out[deb] = dpkg[deb]
        elif dist:
            try:
                out[deb] = metadata.version(dist)
            except metadata.PackageNotFoundError:
                pass
    return out


def major_minor(v: str) -> str:
    v = re.sub(r"^\d+:", "", v or "")          # Debian epoch
    m = re.match(r"(\d+)(?:\.(\d+))?", v)
    return f"{m.group(1)}.{m.group(2) or 0}" if m else v


def tested() -> dict:
    try:
        return json.loads(TESTED_FILE.read_text())
    except (OSError, ValueError):
        return {}


def check(have: dict | None = None, ref: dict | None = None) -> list[str]:
    have = installed() if have is None else have
    ref = (tested() if ref is None else ref).get("packages") or {}
    warn = []
    for name, want in ref.items():
        got = have.get(name)
        if got is None:
            warn.append(f"{name} is not installed (tested with {want})")
        elif major_minor(got) != major_minor(want):
            warn.append(f"{name} {got} differs from the tested {want}")
    return warn
