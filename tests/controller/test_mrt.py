# SPDX-License-Identifier: MIT
"""P6f: MRT RIB import (tools/tgen/mrt.py). Builds small RFC 6396 dumps in memory."""
from __future__ import annotations

import bz2
import gzip
import ipaddress
import struct
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))
from tgen import mrt  # noqa: E402


def _attrs(asn: int) -> bytes:
    origin = bytes([0x40, 1, 1, 0])
    path = bytes([2, 1]) + struct.pack(">I", asn)                       # AS_SEQUENCE, 4-byte ASNs
    return origin + bytes([0x40, 2, len(path)]) + path


def _rec(typ: int, sub: int, body: bytes, ts: int = 1_765_000_000) -> bytes:
    return struct.pack(">IHHI", ts, typ, sub, len(body)) + body


def _nlri(net: str) -> bytes:
    n = ipaddress.ip_network(net)
    nb = (n.prefixlen + 7) // 8
    return bytes([n.prefixlen]) + n.network_address.packed[:nb]


def peer_table(peers: list[tuple[str, int]]) -> bytes:
    b = ipaddress.IPv4Address("193.0.4.28").packed + struct.pack(">H", 4) + b"test" + struct.pack(">H", len(peers))
    for ip, asn in peers:
        a = ipaddress.ip_address(ip)
        ptype = (1 if a.version == 6 else 0) | 2
        b += bytes([ptype]) + ipaddress.IPv4Address("1.1.1.1").packed + a.packed + struct.pack(">I", asn)
    return _rec(13, 1, b)


def rib(seq: int, net: str, holders: list[int], addpath: bool = False, peers=None) -> bytes:
    v6 = ipaddress.ip_network(net).version == 6
    sub = (10 if addpath else 4) if v6 else (8 if addpath else 2)
    b = struct.pack(">I", seq) + _nlri(net) + struct.pack(">H", len(holders))
    for idx in holders:
        at = _attrs(peers[idx][1] if peers else 65000 + idx)
        b += struct.pack(">HI", idx, 1_764_000_000) + (struct.pack(">I", 7) if addpath else b"") + struct.pack(">H", len(at)) + at
    return _rec(13, sub, b)


PEERS = [("192.0.2.1", 3333), ("192.0.2.2", 6939), ("2001:db8::3", 13335), ("192.0.2.4", 4200000001)]
ROUTES = [  # prefix, peer indexes that hold it
    ("0.0.0.0/0", [0]),
    ("1.0.0.0/24", [0, 1, 3]),
    ("1.0.4.0/22", [0, 1, 3]),
    ("4.0.0.0/7", [0]),                       # shorter than /8: dropped
    ("8.8.8.0/24", [0, 1]),
    ("9.9.9.0/24", [1]),
    ("10.100.5.0/24", [0, 1]),                # inside the lab subnet: dropped
    ("10.0.0.0/8", [3]),                      # contains the lab subnet: dropped
    ("100.64.0.0/10", [0, 1, 3]),
    ("185.1.70.0/24", [3]),
    ("203.0.113.0/24", [0, 1, 3]),
]


def dump(addpath: bool = False) -> bytes:
    out = peer_table(PEERS)
    for seq, (net, holders) in enumerate(ROUTES):
        out += rib(seq, net, holders, addpath, PEERS)
    out += rib(len(ROUTES), "2001:db8:100::/48", [0, 2], addpath, PEERS)
    return out


@pytest.mark.parametrize("pack", ["plain", "gz", "bz2", "addpath"])
def test_scan_counts_peers(tmp_path, pack):
    raw = dump(addpath=pack == "addpath")
    data = gzip.compress(raw) if pack == "gz" else bz2.compress(raw) if pack == "bz2" else raw
    f = tmp_path / "bview"
    f.write_bytes(data)
    seen = []
    info = mrt.scan(f, progress=seen.append)
    assert info["format"] == "TABLE_DUMP_V2" and info["view"] == "test" and info["collector"] == "193.0.4.28"
    assert info["v4_prefixes"] == len(ROUTES) and info["v6_prefixes"] == 1
    assert [p["v4"] for p in info["peers"]] == [8, 7, 0, 6]
    assert [p["v6"] for p in info["peers"]] == [1, 0, 1, 0]
    assert info["peers"][2]["ip"] == "2001:db8::3" and info["peers"][3]["asn"] == 4200000001
    assert seen[-1] == 1.0
    assert mrt.top_peers(info, 2) == [0, 1]


def test_select_dedupes_excludes_and_balances(tmp_path):
    f = tmp_path / "bview.gz"
    f.write_bytes(gzip.compress(dump()))
    mrt.scan(f)
    sel = mrt.select(Path(str(f) + ".idx"), [0, 1, 3], exclude=["10.100.0.0/16"])
    got = [set(x) for x in sel["prefixes"]]
    allp = set().union(*got)
    assert sum(len(x) for x in got) == len(allp)                      # no duplicates
    assert allp == {"1.0.0.0/24", "1.0.4.0/22", "8.8.8.0/24", "9.9.9.0/24", "100.64.0.0/10",
                    "185.1.70.0/24", "203.0.113.0/24"}
    st = sel["stats"]
    assert st["short"] == 2 and st["excluded"] == 2 and st["imported"] == 7
    assert "9.9.9.0/24" in got[1] and "185.1.70.0/24" in got[2]        # only holder gets it
    assert max(sel["counts"]) - min(sel["counts"]) <= 1                 # shared prefixes even out
    # every prefix went to a peer that really holds it
    holders = {n: h for n, h in ROUTES}
    for k, p in enumerate([0, 1, 3]):
        assert all(p in holders[x] for x in got[k])


def test_select_caps(tmp_path):
    f = tmp_path / "bview"
    f.write_bytes(dump())
    mrt.scan(f)
    idx = Path(str(f) + ".idx")
    a = mrt.select(idx, [0, 1], max_total=3, exclude=["10.100.0.0/16"], seed=5)
    b = mrt.select(idx, [0, 1], max_total=3, exclude=["10.100.0.0/16"], seed=5)
    assert a["stats"]["imported"] == 3 and a["stats"]["sampled_out"] == 3 and a["prefixes"] == b["prefixes"]
    c = mrt.select(idx, [0, 1], max_per_router=1, exclude=["10.100.0.0/16"])
    assert c["counts"] == [1, 1] and c["stats"]["over_router_cap"] == 4
    with pytest.raises(mrt.MrtError):
        mrt.select(idx, [0, 0])


def test_table_dump_v1(tmp_path):
    def v1(net, ip, asn, seq):
        n = ipaddress.ip_network(net)
        at = _attrs(asn)
        if n.version == 4:
            b = struct.pack(">HH", 0, seq) + n.network_address.packed + bytes([n.prefixlen, 1]) + struct.pack(">I", 0) \
                + ipaddress.IPv4Address(ip).packed + struct.pack(">HH", asn, len(at)) + at
            return _rec(12, 1, b)
        b = struct.pack(">HH", 0, seq) + n.network_address.packed + bytes([n.prefixlen, 1]) + struct.pack(">I", 0) \
            + ipaddress.IPv6Address(ip).packed + struct.pack(">HH", asn, len(at)) + at
        return _rec(12, 2, b)
    data = v1("1.0.0.0/24", "192.0.2.1", 3333, 0) + v1("1.0.0.0/24", "192.0.2.2", 6939, 1) \
        + v1("8.8.8.0/24", "192.0.2.2", 6939, 2) + v1("2001:db8::/32", "2001:db8::1", 64500, 3)
    f = tmp_path / "old.dump"
    f.write_bytes(data)
    info = mrt.scan(f)
    assert info["format"] == "TABLE_DUMP" and info["v4_prefixes"] == 2 and info["v6_prefixes"] == 1
    assert [(p["ip"], p["asn"], p["v4"], p["v6"]) for p in info["peers"]] == [
        ("192.0.2.1", 3333, 1, 0), ("192.0.2.2", 6939, 2, 0), ("2001:db8::1", 64500, 0, 1)]


def test_not_mrt(tmp_path):
    f = tmp_path / "x.txt"
    f.write_bytes(b"hello, this is not an MRT file at all\n" * 10)
    with pytest.raises(mrt.MrtError):
        mrt.scan(f)
    assert not (tmp_path / "x.txt.idx").exists() and not (tmp_path / "x.txt.idx.part").exists()


if __name__ == "__main__":   # writes a sample for cross-checks with other parsers
    Path(sys.argv[1]).write_bytes(gzip.compress(dump()))


def test_scenario_and_planner_take_mrt_lists():
    sys.path.insert(0, str(REPO / "controller"))
    from pydantic import ValidationError
    from tgen.planner import NodeSpec, Scenario as PlanScenario, build
    from tgen_controller.scenario import Scenario
    base = {"dut": {"ip": "10.100.0.16"}, "phases": [{"type": "establish"}, {"type": "announce"}]}
    sc = Scenario.model_validate(base | {"routers": {"total": 60, "mrt": {"id": "m-20261211-101010-abcd", "peers": [4, 1, 7]}}})
    assert sc.routers.total == 3
    with pytest.raises(ValidationError):   # real public prefixes: no data-plane traffic
        Scenario.model_validate(base | {"routers": {"mrt": {"id": "m-20261211-101010-abcd", "peers": [1]}},
                                        "dataplane": {"rate_mbps": 10}})
    with pytest.raises(ValidationError):
        Scenario.model_validate(base | {"routers": {"mrt": {"id": "m-20261211-101010-abcd", "peers": [1, 1]}}})
    with pytest.raises(ValidationError):   # per-node counts must match the peers
        Scenario.model_validate(base | {"routers": {"per_node": {"CMNODE02": 2},
                                                    "mrt": {"id": "m-20261211-101010-abcd", "peers": [1, 2, 3]}}})
    lists = [["1.0.0.0/24", "8.8.8.0/24"], ["9.9.9.0/24"], ["203.0.113.0/24"]]
    ps = PlanScenario(run_id="r", dut_ip="10.100.0.16", dut_asn=64500, routers_total=3, prefix_lists=lists,
                      sources=["AS1 a", "AS2 b", "AS3 c"])
    plans, meta = build(ps, [NodeSpec("CMNODE01", 0.7), NodeSpec("CMNODE02")])
    rs = [r for p in plans.values() for r in p["routers"]]
    assert sorted(r["name"] for r in rs) == ["R01", "R02", "R03"]
    assert {r["name"]: r["prefixes"] for r in rs} == {"R01": lists[0], "R02": lists[1], "R03": lists[2]}
    assert {r["name"]: r["expected_rx"] for r in rs} == {"R01": 2, "R02": 3, "R03": 3}
    assert [r["source"] for r in meta["routers"]] == ["AS1 a", "AS2 b", "AS3 c"]
    assert "prefix_lists" not in meta["scenario"]
