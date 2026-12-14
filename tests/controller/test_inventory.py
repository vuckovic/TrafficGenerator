# SPDX-License-Identifier: MIT
"""DUT table on the Nodes & settings page: duts.json seeded from the file inventory, add,
change, rename and remove over the API, and the CLI tools reading the same table.
  python3 -m pytest tests/controller/test_inventory.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "controller"))
sys.path.insert(0, str(REPO / "tools"))
from tgen import inventory  # noqa: E402

PASSWORD = "inventory-test-pw"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from tgen_controller.app import create_app
    from tgen_controller.auth import hash_password
    from tgen_controller.settings import load

    monkeypatch.delenv("TGEN_DUTS_STORE", raising=False)
    monkeypatch.setenv("TGEN_DUTS_FILE", str(REPO / "deploy" / "duts.example.toml"))
    (tmp_path / "token").write_text("t" * 32 + "\n")
    (tmp_path / "cluster.env").write_text((REPO / "deploy" / "cluster.env.example").read_text())
    (tmp_path / "controller.toml").write_text(
        f'password_hash = "{hash_password(PASSWORD)}"\ndata_dir = "{tmp_path / "data"}"\n'
        f'cluster_env = "{tmp_path / "cluster.env"}"\nagent_token_file = "{tmp_path / "token"}"\nsecure_cookie = false\n')
    cfg = load(tmp_path / "controller.toml")
    with TestClient(create_app(cfg)) as c:
        assert c.post("/api/login", json={"password": PASSWORD}).status_code == 200
        yield c, cfg


NEW = {"name": "bird6", "label": "BIRD on CMNODE06", "adapter": "bird-ssh", "peer_ip": "10.100.0.60",
       "ssh_host": "192.168.100.16", "user": "vuckovic", "asn": 64500, "role": "route_server",
       "smoke": {"routers": 6, "prefixes": 500},
       "series": {"routers": 6, "prefixes": 500, "rates": [50, 10], "mrai": ["default", 0]},
       "scale": {"steps": [[6, 500], [12, 1000]]}}


def test_seeded_from_file(client):
    c, cfg = client
    store = cfg.data_dir / "duts.json"
    assert os.environ["TGEN_DUTS_STORE"] == str(store) and store.exists()
    inv = c.get("/api/inventory").json()
    assert list(inv["devices"]) == ["mikrotik", "asr920", "c1841"]
    assert "ssh_host" in inv["devices"]["mikrotik"] and "name" not in inv["devices"]["mikrotik"]
    assert set(c.get("/api/duts").json()) == {"mikrotik", "asr920", "c1841"}


def test_add_change_rename_remove(client):
    c, cfg = client
    r = c.post("/api/inventory", json=NEW)
    assert r.status_code == 201, r.text
    assert c.post("/api/inventory", json=NEW).status_code == 409                 # same name
    dup = NEW | {"name": "other"}
    assert c.post("/api/inventory", json=dup).status_code == 422                 # same BGP address
    duts = c.get("/api/duts").json()
    assert duts["bird6"]["series"]["rates"] == [10, 50] and duts["bird6"]["role"] == "route_server"
    # the scheme planner sees it at once
    plan = c.post("/api/schemes/plan", json={"devices": ["bird6"], "steps": ["smoke", "series", "scale"], "pause_s": 5})
    assert plan.status_code == 200, plan.text
    assert plan.json()["bird6"]["scale"] == [[6, 500], [12, 1000]]
    # rename, keeping its place
    r = c.put("/api/inventory/bird6", json=NEW | {"name": "bird-06", "asn": 65001})
    assert r.status_code == 200, r.text
    assert list(r.json()["devices"]) == ["mikrotik", "asr920", "c1841", "bird-06"]
    assert r.json()["devices"]["bird-06"]["asn"] == 65001
    assert c.put("/api/inventory/nope", json=NEW).status_code == 404
    assert c.put("/api/inventory/bird-06", json=NEW | {"name": "asr920"}).status_code == 409
    assert c.delete("/api/inventory/bird-06").status_code == 200
    assert c.delete("/api/inventory/bird-06").status_code == 404
    assert "bird-06" not in json.loads((cfg.data_dir / "duts.json").read_text())["devices"]


@pytest.mark.parametrize("bad", [
    {"peer_ip": "10.100.0.300"}, {"adapter": "juniper"}, {"name": "has space"}, {"role": "hub"},
    {"password": "x"}, {"series": {"routers": 6, "prefixes": 5, "rates": [-1]}},
    {"peer_ip": "10.100.0.11"},    # CMNODE01's test address
])
def test_rejected(client, bad):
    c, _ = client
    assert c.post("/api/inventory", json=NEW | bad).status_code == 422


def test_cli_reads_the_store(tmp_path, monkeypatch):
    store = tmp_path / "duts.json"
    monkeypatch.setenv("TGEN_DUTS_FILE", str(REPO / "deploy" / "duts.example.toml"))
    monkeypatch.delenv("TGEN_DUTS_STORE", raising=False)
    assert inventory.seed(store) and not inventory.seed(store)
    monkeypatch.setenv("TGEN_DUTS_STORE", str(store))
    raw = inventory.load_raw()
    del raw["c1841"]
    inventory.save(raw)
    assert list(inventory.load()) == ["mikrotik", "asr920"]
    assert inventory.load()["asr920"]["device_mrai_s"] == 30
    with pytest.raises(inventory.InventoryError):
        inventory.save({"a": {"adapter": "cisco", "peer_ip": "10.0.0.1"}, "b": {"adapter": "cisco", "peer_ip": "10.0.0.1"}})
