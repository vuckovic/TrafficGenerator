# SPDX-License-Identifier: MIT
"""P7c retention (docs/12 §2): runs and MRT dumps under /var/lib/tgen do not grow without bound.

Runs: keep the newest `keep_runs` finished runs (0 = no count limit), then delete the oldest
until the run directories fit in `keep_runs_gb` (0 = no size limit). Never deleted: pinned
runs, runs of a test scheme (its comparison report reads them), and any run not finished.
MRT dumps: keep the newest `keep_mrt` ready or failed imports (0 = keep all); imports still
receiving, downloading or scanning are never touched.

Runs after every run, at start-up and from Settings > Storage ("Clean up now")."""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger("tgen.retention")
ACTIVE = ("created", "preparing", "running", "finishing")
MRT_BUSY = ("receiving", "downloading", "scanning")


def dir_size(p: str | Path) -> int:
    total = 0
    stack = [str(p)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def scheme_runs(store) -> set[str]:
    out: set[str] = set()
    for s in store.schemes(limit=100000):
        out.update(s.get("runs") or [])
    return out


def usage(store, mrt, data_dir: Path) -> dict:
    """Settings > Storage: what the data directory holds."""
    runs = [r for r in store.runs(limit=1000000)]
    run_bytes = sum(dir_size(r["dir"]) for r in runs if r.get("dir"))
    dumps = mrt.list()
    mrt_bytes = dir_size(mrt.root)
    db = sum(Path(str(data_dir / "controller.db") + s).stat().st_size
             for s in ("", "-wal") if Path(str(data_dir / "controller.db") + s).exists())
    du = shutil.disk_usage(data_dir)
    return {"runs": len(runs), "runs_pinned": sum(1 for r in runs if r.get("pinned")), "runs_bytes": run_bytes,
            "mrt": len(dumps), "mrt_bytes": mrt_bytes, "db_bytes": db,
            "disk_total": du.total, "disk_free": du.free}


def prune(store, mrt, limits: dict) -> dict:
    """Deletes what the limits allow; returns {"runs": [...ids], "mrt": [...ids], "freed": bytes}."""
    keep_n = int(limits.get("keep_runs") or 0)
    keep_b = float(limits.get("keep_runs_gb") or 0) * 1e9
    keep_m = int(limits.get("keep_mrt") or 0)
    protected = scheme_runs(store)
    gone: list[str] = []
    freed = 0
    runs = store.runs(limit=1000000)                     # newest first
    cand = [r for r in runs if r["state"] not in ACTIVE and not r.get("pinned") and r["id"] not in protected]
    doomed: list[dict] = []
    if keep_n:
        doomed += cand[keep_n:]
        cand = cand[:keep_n]
    if keep_b:
        sizes = {r["id"]: dir_size(r["dir"]) if r.get("dir") else 0 for r in runs}
        total = sum(v for k, v in sizes.items() if k not in {d["id"] for d in doomed})
        for r in reversed(cand):                         # oldest first
            if total <= keep_b:
                break
            doomed.append(r)
            total -= sizes[r["id"]]
    for r in doomed:
        if r.get("dir"):
            freed += dir_size(r["dir"])
            shutil.rmtree(r["dir"], ignore_errors=True)
        store.delete_run(r["id"])
        gone.append(r["id"])
    mgone: list[str] = []
    if keep_m:
        done = [m for m in mrt.list() if m.get("state") not in MRT_BUSY]   # newest first
        for m in done[keep_m:]:
            try:
                d = mrt.root / m["id"]
                freed += dir_size(d)
                mrt.delete(m["id"])
                mgone.append(m["id"])
            except (KeyError, Exception):  # noqa: BLE001 - a vanished dump is fine
                pass
    if gone or mgone:
        log.info("retention: deleted %d runs, %d MRT dumps, %.1f MB", len(gone), len(mgone), freed / 1e6)
    return {"runs": gone, "mrt": mgone, "freed": freed}
