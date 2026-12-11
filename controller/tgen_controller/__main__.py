# SPDX-License-Identifier: MIT
"""tgen-controller: serve | set-password | backup | restore | versions.

  python3 -m tgen_controller serve [--host 127.0.0.1] [--port 8080]
  python3 -m tgen_controller set-password        # asks twice, writes the scrypt hash to controller.toml
  python3 -m tgen_controller backup [FILE] [--no-mrt]
  python3 -m tgen_controller restore FILE [--force]   # controller stopped
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import sys
from pathlib import Path

from . import __version__
from .auth import hash_password


def set_password(config: Path) -> int:
    pw = os.environ.get("TGEN_ADMIN_PASSWORD") or getpass.getpass("new admin password: ")
    if not os.environ.get("TGEN_ADMIN_PASSWORD") and pw != getpass.getpass("again: "):
        print("passwords differ", file=sys.stderr)
        return 1
    if len(pw) < 10:
        print("use at least 10 characters", file=sys.stderr)
        return 1
    line = f'password_hash = "{hash_password(pw)}"'
    text = config.read_text() if config.exists() else ""
    if re.search(r"(?m)^password_hash\s*=.*$", text):
        text = re.sub(r"(?m)^password_hash\s*=.*$", lambda _: line, text)
    else:
        text = line + "\n" + text
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text)
    config.chmod(0o640)
    try:   # a password changed in the web page (S6) is kept in the database: this one replaces it
        from .settings import load
        from .store import Store
        st = Store(load(config).db_path)
        st.set_setting("password_hash", None)
        st.set_setting("session_epoch", int(st.setting("session_epoch", 0) or 0) + 1)   # P7c: old sessions end
    except Exception as e:  # noqa: BLE001
        print(f"note: could not reset the password saved from the web page ({e})", file=sys.stderr)
    print(f"password set in {config}; restart tgen-controller to apply")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="tgen-controller", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--config", default=os.environ.get("TGEN_CONTROLLER_CONFIG", "/etc/tgen/controller.toml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    sub.add_parser("set-password")
    b = sub.add_parser("backup", help="runs, MRT dumps, database and configuration into one .tar.gz")
    b.add_argument("file", nargs="?", help="default /var/backups/tgen-<time>.tar.gz")
    b.add_argument("--no-mrt", action="store_true", help="leave the MRT dumps out (they can be large)")
    r = sub.add_parser("restore", help="put a backup back (stop the controller first)")
    r.add_argument("file")
    r.add_argument("--force", action="store_true", help="also replace controller.toml when it differs")
    sub.add_parser("versions", help="installed package versions and the check against the tested ones")
    a = ap.parse_args()
    if a.cmd == "set-password":
        return set_password(Path(a.config))
    if a.cmd == "versions":
        import json
        import time
        from .versions import check, installed
        have = installed()
        print(json.dumps({"recorded": time.strftime("%Y-%m-%d"), "packages": have}, indent=1))
        for w in check(have):
            print("warning:", w, file=sys.stderr)
        return 0
    if a.cmd in ("backup", "restore"):
        from .backup import main_backup, main_restore
        return (main_backup if a.cmd == "backup" else main_restore)(a, Path(a.config))
    import uvicorn

    from .app import create_app
    from .settings import load
    cfg = load(a.config)
    if not cfg.password_hash:
        print("warning: no admin password set (tgen-controller set-password); logins will fail", file=sys.stderr)
    uvicorn.run(create_app(cfg), host=a.host, port=a.port, log_level="info", proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", ws_ping_interval=20)
    return 0


if __name__ == "__main__":
    sys.exit(main())
