# SPDX-License-Identifier: MIT
"""P7c hardening (docs/12 §2): SSH known_hosts and default user, retention, backup/restore,
version check, sessions after a password change, URL fetch limits.
  python3 -m pytest tests/controller/test_hardening.py
"""
from __future__ import annotations

import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "controller"))
sys.path.insert(0, str(REPO / "tools"))
from tgen.dut import make  # noqa: E402
from tgen.dut.base import DutError, ssh_opts  # noqa: E402
from tgen_controller import auth, backup, retention, versions  # noqa: E402
from tgen_controller.mrtstore import MrtStoreError, check_url  # noqa: E402
from tgen_controller.store import Store  # noqa: E402


def test_known_hosts_option(monkeypatch):
    monkeypatch.delenv("TGEN_SSH_KNOWN_HOSTS", raising=False)
    assert not any("UserKnownHostsFile" in o for o in ssh_opts())
    monkeypatch.setenv("TGEN_SSH_KNOWN_HOSTS", "/var/lib/tgen/ssh/known_hosts")
    assert "UserKnownHostsFile=/var/lib/tgen/ssh/known_hosts" in ssh_opts()


def test_default_user_named_in_error():
    d = make("bird-ssh", "192.0.2.1")
    assert d.user == "root" and d.user_is_default
    hint = d._auth_hint("Permission denied, please try again.")
    assert "root" in hint and "user field was empty" in hint
    d2 = make("bird-ssh", "192.0.2.1", "vuckovic")
    assert not d2.user_is_default and "empty" not in d2._auth_hint("Permission denied")
    assert d2._auth_hint("Connection refused") == ""
    assert issubclass(DutError, RuntimeError)


def _store_with_runs(tmp: Path, n: int, size: int = 1000) -> Store:
    tmp.mkdir(parents=True, exist_ok=True)
    st = Store(tmp / "controller.db")
    for i in range(n):
        rid = f"r-{i:03d}"
        d = tmp / "runs" / rid
        d.mkdir(parents=True)
        (d / "x.bin").write_bytes(b"x" * size)
        st.create_run(rid, rid, {}, str(d))
        st.update_run(rid, state="done", created_ms=1000 + i)
    return st


class _NoMrt:
    root = Path("/nonexistent")

    def list(self):
        return []


def test_retention_count_pins_and_schemes(tmp_path):
    st = _store_with_runs(tmp_path, 6)
    st.pin("r-000", True)
    st.save_scheme("s1", "done", 1, {"id": "s1", "runs": ["r-001"]})
    st.update_run("r-005", state="running")
    out = retention.prune(st, _NoMrt(), {"keep_runs": 2})
    left = {r["id"] for r in st.runs(100)}
    # newest finished unprotected kept: r-004, r-003; r-002 deleted; pinned/scheme/running kept
    assert set(out["runs"]) == {"r-002"} and left == {"r-000", "r-001", "r-003", "r-004", "r-005"}
    assert not (tmp_path / "runs" / "r-002").exists()


def test_retention_size(tmp_path):
    st = _store_with_runs(tmp_path, 5, size=1_000_000)
    out = retention.prune(st, _NoMrt(), {"keep_runs_gb": 0.0025})   # 2.5 MB -> the two newest stay
    assert sorted(out["runs"]) == ["r-000", "r-001", "r-002"] and out["freed"] >= 3_000_000


def test_retention_mrt(tmp_path):
    from tgen_controller.mrtstore import MrtStore
    m = MrtStore(SimpleNamespace(data_dir=tmp_path, raw={}))
    ids = []
    for i, state in enumerate(["ready", "ready", "scanning", "ready", "error"]):
        mid, d, meta = m._new(f"d{i}", "upload")
        meta["state"] = state
        m._save(d, meta)
        ids.append(mid)
    st = Store(tmp_path / "controller.db")
    out = retention.prune(st, m, {"keep_mrt": 2})
    left = {x["id"] for x in m.list()}
    assert len(out["mrt"]) == 2 and ids[2] in left and len(left) == 3     # a dump being scanned is never deleted


def test_backup_restore(tmp_path, monkeypatch):
    data = tmp_path / "data"
    st = _store_with_runs(data, 2)
    (data / "session.key").write_bytes(b"k" * 32)
    (data / "mrt" / "m-1").mkdir(parents=True)
    (data / "mrt" / "m-1" / "dump").write_bytes(b"d" * 10)
    cfg = tmp_path / "controller.toml"
    cfg.write_text('password_hash = "x"\n')
    out = backup.backup(data, cfg, tmp_path / "b.tar.gz", no_mrt=True)
    with tarfile.open(out) as t:
        names = t.getnames()
    assert "data/controller.db" in names and "data/session.key" in names and "etc/controller.toml" in names
    assert not any(n.startswith("data/mrt") for n in names)
    st.update_run("r-000", name="changed after the backup")
    monkeypatch.setattr(backup, "controller_active", lambda: False)
    r = backup.restore(out, data, cfg)
    assert r["moved_aside"] and Path(r["moved_aside"]).exists()
    st2 = Store(data / "controller.db")
    assert st2.run("r-000")["name"] == "r-000" and (data / "runs" / "r-001" / "x.bin").exists()
    monkeypatch.setattr(backup, "controller_active", lambda: True)
    with pytest.raises(RuntimeError):
        backup.restore(out, data, cfg)


def test_restore_refuses_bad_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "controller_active", lambda: False)
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as t:
        p = tmp_path / "f"
        p.write_text("x")
        t.add(p, arcname="../evil")
    with pytest.raises(ValueError):
        backup.restore(bad, tmp_path / "data", tmp_path / "c.toml")


def test_version_check():
    have = {"python3": "3.13.5", "python3-fastapi": "0.115.6-1"}
    assert versions.check(have, {"packages": {}}) == []
    assert versions.check(have, {"packages": {"python3-fastapi": "0.115.0-2", "python3": "3.13.1"}}) == []
    w = versions.check(have, {"packages": {"python3-fastapi": "0.116.1", "python3-httpx": "0.28"}})
    assert len(w) == 2 and "differs" in w[0] and "not installed" in w[1]
    assert versions.major_minor("1:2.4.7-3") == "2.4"


def test_password_change_ends_sessions():
    key = b"s" * 32
    tok = auth.make_token(key, 1, epoch=0)
    assert auth.valid_token(key, tok, 0) and not auth.valid_token(key, tok, 1)
    old = auth.make_token.__defaults__   # tokens from before P7c carry no epoch: valid for epoch 0
    assert old == (0,)


def test_url_fetch_public_only():
    for url in ("http://127.0.0.1/x.gz", "http://192.168.100.12:7700/v1/status", "http://[::1]/a",
                "http://10.100.0.16/a", "http://169.254.169.254/latest"):
        with pytest.raises(MrtStoreError):
            check_url(url)
    check_url("http://127.0.0.1/x.gz", allow_private=True)
    with pytest.raises(MrtStoreError):
        check_url("file:///etc/passwd", allow_private=True)


def test_health_peak_time():
    from tgen_controller.health import Health
    h = Health()
    h.reset_run()
    h._max("cpu_pct", 50)
    h._max("cpu_pct", 20)
    assert h.run_max["cpu_pct"] == 50 and "cpu_pct_at_s" in h.run_max


def test_mikrotik_dataplane_settings():
    """P7b: blackhole for the pools and redirects off on RouterOS, both undone."""
    from tgen.dut.mikrotik import MikroTik
    calls = []

    class Fake(MikroTik):
        def run(self, command, timeout=60, check=True):
            calls.append(command)
            if command == "/ip settings print":
                return "  send-redirects: yes\n  accept-redirects: no\n"
            if "count-only" in command:
                return "0\n"
            return ""
    d = Fake("192.0.2.1", "admin")
    st = d.dataplane_prepare("10.100.0.111", ["10.0.0.0/8"])
    assert st["redirects"] and len(st["routes"]) == 1
    assert "/ip settings set send-redirects=no" in calls
    assert any("blackhole distance=254" in c and "10.0.0.0/8" in c for c in calls)
    calls.clear()
    done = d.dataplane_restore(st)
    assert any('remove [find where comment="tgen-discard"]' in c for c in calls)
    assert "/ip settings set send-redirects=yes" in calls and len(done) == 2
