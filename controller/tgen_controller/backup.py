# SPDX-License-Identifier: MIT
"""P7c backup and restore of the controller's data (docs/12 §2).

  sudo tgen-controller backup  [FILE] [--no-mrt]   # default /var/backups/tgen-YYYYmmdd-HHMMSS.tar.gz
  sudo tgen-controller restore FILE [--force]      # with tgen-controller stopped

A backup is a .tar.gz with:
  data/...              everything under data_dir (runs, MRT dumps, session key, ssh known_hosts),
                        the SQLite database copied with SQLite's online backup, so a backup taken
                        while the controller runs is consistent
  etc/controller.toml   the configuration (password hash, agents, limits from the file)
  MANIFEST.json         version, time, host, sizes
Restore refuses to run while the controller is active, moves the current data directory aside
to <data_dir>.before-restore-<time> (nothing is deleted) and gives the files back to the owner of
the data directory (tgen)."""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from . import __version__

DB = "controller.db"


def _skip(rel: str, no_mrt: bool) -> bool:
    top = rel.split("/", 1)[0]
    if top in (DB, DB + "-wal", DB + "-shm"):
        return True
    return no_mrt and top == "mrt"


def backup(data_dir: Path, config: Path, out: Path | None, no_mrt: bool = False) -> Path:
    data_dir = Path(data_dir)
    out = Path(out or f"/var/backups/tgen-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz")
    out.parent.mkdir(parents=True, exist_ok=True)
    files = 0
    size = 0
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / DB
        if (data_dir / DB).exists():
            src = sqlite3.connect(f"file:{data_dir / DB}?mode=ro", uri=True)
            dst = sqlite3.connect(str(db_copy))
            with dst:
                src.backup(dst)
            src.close()
            dst.close()
        part = out.with_name(out.name + ".part")
        with tarfile.open(part, "w:gz") as tar:
            if db_copy.exists():
                tar.add(db_copy, arcname=f"data/{DB}")
                files += 1
                size += db_copy.stat().st_size
            for root, dirs, names in os.walk(data_dir):
                dirs.sort()
                for n in sorted(names):
                    p = Path(root) / n
                    rel = p.relative_to(data_dir).as_posix()
                    if _skip(rel, no_mrt) or n.endswith(".part"):
                        continue
                    try:
                        tar.add(p, arcname=f"data/{rel}", recursive=False)
                    except (FileNotFoundError, PermissionError):
                        continue    # a file that vanished meanwhile (retention) or a lock file
                    files += 1
                    size += p.stat().st_size if p.exists() else 0
            if config.exists():
                tar.add(config, arcname="etc/controller.toml")
            man = json.dumps({"version": __version__, "created": int(time.time()), "host": socket.gethostname(),
                              "data_dir": str(data_dir), "files": files, "bytes": size, "mrt": not no_mrt},
                             indent=1).encode()
            ti = tarfile.TarInfo("MANIFEST.json")
            ti.size, ti.mtime = len(man), int(time.time())
            tar.addfile(ti, io.BytesIO(man))
        part.replace(out)
    out.chmod(0o600)     # session key and password hash inside
    return out


def controller_active() -> bool:
    if not shutil.which("systemctl"):
        return False
    return subprocess.run(["systemctl", "is-active", "--quiet", "tgen-controller"]).returncode == 0


def _safe_members(tar: tarfile.TarFile):
    for m in tar.getmembers():
        name = m.name
        if name.startswith("/") or ".." in Path(name).parts or not (m.isfile() or m.isdir()):
            raise ValueError(f"refusing archive entry {name!r}")
        yield m


def restore(archive: Path, data_dir: Path, config: Path, force: bool = False) -> dict:
    data_dir = Path(data_dir)
    if controller_active():
        raise RuntimeError("tgen-controller is running: sudo systemctl stop tgen-controller first")
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
        if "MANIFEST.json" not in names or not any(n.startswith("data/") for n in names):
            raise ValueError(f"{archive} is not a tgen-controller backup")
        man = json.loads(tar.extractfile("MANIFEST.json").read())
        st = data_dir.stat() if data_dir.exists() else None
        moved = None
        if data_dir.exists() and any(data_dir.iterdir()):
            moved = data_dir.with_name(data_dir.name + ".before-restore-" + time.strftime("%Y%m%d-%H%M%S"))
            data_dir.rename(moved)
        data_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=data_dir.parent) as tmp:
            tar.extractall(tmp, members=list(_safe_members(tar)))
            for p in (Path(tmp) / "data").iterdir():
                shutil.move(str(p), data_dir / p.name)
            cfg_new = Path(tmp) / "etc" / "controller.toml"
            cfg_note = None
            if cfg_new.exists():
                if config.exists() and cfg_new.read_bytes() != config.read_bytes() and not force:
                    cfg_note = f"{config} differs from the backup's; kept yours (use --force to take the backup's)"
                else:
                    if config.exists():
                        shutil.copy2(config, str(config) + ".before-restore")
                    shutil.copy2(cfg_new, config)
    if st is not None and os.geteuid() == 0:
        for root, dirs, names in os.walk(data_dir):
            for n in [*dirs, *names]:
                os.chown(Path(root) / n, st.st_uid, st.st_gid, follow_symlinks=False)
        os.chown(data_dir, st.st_uid, st.st_gid)
    return {"manifest": man, "moved_aside": str(moved) if moved else None, "config_note": cfg_note}


def _data_dir(cfg_path: Path) -> Path:
    """From controller.toml without settings.load(): that one creates files, and run as root
    it would leave root-owned files in the data directory."""
    import tomllib
    raw = tomllib.loads(cfg_path.read_text()) if cfg_path.exists() else {}
    return Path(raw.get("data_dir") or os.environ.get("TGEN_DATA_DIR", "/var/lib/tgen"))


def main_backup(a, cfg_path: Path) -> int:
    out = backup(_data_dir(cfg_path), cfg_path, Path(a.file) if a.file else None, a.no_mrt)
    print(f"backup written: {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


def main_restore(a, cfg_path: Path) -> int:
    data_dir = _data_dir(cfg_path)
    try:
        r = restore(Path(a.file), data_dir, cfg_path, a.force)
    except (RuntimeError, ValueError, OSError, tarfile.TarError) as e:
        print(f"restore failed: {e}", file=sys.stderr)
        return 1
    m = r["manifest"]
    print(f"restored backup of {time.strftime('%Y-%m-%d %H:%M', time.localtime(m['created']))} "
          f"(version {m['version']}, {m['files']} files) into {data_dir}")
    if r["moved_aside"]:
        print(f"the previous data is in {r['moved_aside']}")
    if r["config_note"]:
        print(r["config_note"])
    print("start the controller: sudo systemctl start tgen-controller")
    return 0
