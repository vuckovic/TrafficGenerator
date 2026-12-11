# SPDX-License-Identifier: MIT
"""MRT RIB import (P6f, D4, doc 11 §2.6).

Pure Python, no new package. Reads RFC 6396 TABLE_DUMP_V2 RIB dumps (RIPE RIS `bview`,
RouteViews `rib`), including the ADD-PATH subtypes of RFC 8050, and the older TABLE_DUMP
format, plain or `.gz` / `.bz2`.

Two steps, so that a large dump is read only once:

* `scan()` reads the dump and writes a compact index next to it: for every IPv4 prefix its
  length, its address and a bitmap of the peers that hold it. It returns the peer table with
  the IPv4 and IPv6 prefix counts per peer (the preview in the UI).
* `select()` reads that index and turns N chosen peers into N prefix lists, one per emulated
  router: duplicates are removed (a prefix that several chosen peers hold goes to the one with
  the fewest so far, so full tables split evenly), prefixes that overlap the lab subnets or are
  shorter than /8 are dropped, and the totals are capped.

Only prefixes are imported (decision Q3, 2026-12-08): the routers keep their own ASN and the
generated AS paths. Real AS paths need a per-prefix attribute store in the agent (P7).
"""
from __future__ import annotations

import bz2
import gzip
import ipaddress
import json
import random
import struct
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator

TABLE_DUMP = 12
TABLE_DUMP_V2 = 13
# TABLE_DUMP_V2 subtypes
PEER_INDEX_TABLE = 1
RIB_IPV4_UNICAST = 2
RIB_IPV4_MULTICAST = 3
RIB_IPV6_UNICAST = 4
RIB_IPV6_MULTICAST = 5
RIB_GENERIC = 6
RIB_IPV4_UNICAST_ADDPATH = 8
RIB_IPV4_MULTICAST_ADDPATH = 9
RIB_IPV6_UNICAST_ADDPATH = 10
RIB_IPV6_MULTICAST_ADDPATH = 11
RIB_GENERIC_ADDPATH = 12

INDEX_MAGIC = b"TGMRTIX1"
MIN_LEN = 8                      # shorter prefixes (and the default route) are never imported
# never imported either: routers drop them as bogus (BIRD: "Ignoring bogus route"), so they would
# count as missing. "this network", loopback, link-local, multicast and reserved.
NON_UNICAST = ["0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "240.0.0.0/4"]
BYTES_PER_PREFIX = 120           # controller + agent memory per imported prefix, rough (preview only)


class MrtError(ValueError):
    pass


# ------------------------------------------------------------------------------------- reading
class _Counting:
    """Wraps the raw file so that progress can be reported in compressed bytes."""

    def __init__(self, f: BinaryIO):
        self.f, self.pos = f, 0

    def read(self, n: int = -1) -> bytes:
        b = self.f.read(n)
        self.pos += len(b)
        return b

    def readable(self) -> bool:
        return True

    def readinto(self, buf) -> int:      # used by bz2/gzip on some Python versions
        n = self.f.readinto(buf)
        self.pos += n or 0
        return n

    def close(self) -> None:
        self.f.close()


def open_dump(path: str | Path) -> tuple[BinaryIO, _Counting]:
    """The decompressed stream (by magic bytes, not by name) and the raw counter."""
    raw = _Counting(open(path, "rb"))
    head = raw.f.peek(3)[:3] if hasattr(raw.f, "peek") else b""
    if head[:2] == b"\x1f\x8b":
        return gzip.GzipFile(fileobj=raw), raw          # type: ignore[arg-type]
    if head == b"BZh":
        return bz2.BZ2File(raw), raw                    # type: ignore[arg-type]
    return raw, raw                                      # type: ignore[return-value]


def records(stream: BinaryIO) -> Iterator[tuple[int, int, int, bytes]]:
    """(timestamp, type, subtype, body) for every MRT record."""
    hdr = struct.Struct(">IHHI")
    while True:
        h = stream.read(12)
        if not h:
            return
        if len(h) < 12:
            raise MrtError("truncated MRT header")
        ts, typ, sub, length = hdr.unpack(h)
        if length > 64 * 1024 * 1024:
            raise MrtError(f"MRT record of {length} bytes: not an MRT file?")
        body = stream.read(length)
        if len(body) < length:
            raise MrtError("truncated MRT record")
        yield ts, typ, sub, body


def _prefix(body: bytes, off: int, v6: bool) -> tuple[int, int, int]:
    """(address as int, length, new offset) of an NLRI-encoded prefix."""
    plen = body[off]
    if plen > (128 if v6 else 32):
        raise MrtError(f"bad prefix length {plen}")
    nb = (plen + 7) // 8
    raw = body[off + 1: off + 1 + nb]
    width = 16 if v6 else 4
    addr = int.from_bytes(raw + bytes(width - nb), "big")
    return addr, plen, off + 1 + nb


def parse_peer_table(body: bytes) -> dict:
    bgp_id = str(ipaddress.IPv4Address(body[0:4]))
    vlen = struct.unpack_from(">H", body, 4)[0]
    view = body[6: 6 + vlen].decode("utf-8", "replace")
    off = 6 + vlen
    count = struct.unpack_from(">H", body, off)[0]
    off += 2
    peers = []
    for i in range(count):
        ptype = body[off]
        pid = str(ipaddress.IPv4Address(body[off + 1: off + 5]))
        off += 5
        if ptype & 1:
            ip = str(ipaddress.IPv6Address(body[off: off + 16]))
            off += 16
        else:
            ip = str(ipaddress.IPv4Address(body[off: off + 4]))
            off += 4
        if ptype & 2:
            asn = struct.unpack_from(">I", body, off)[0]
            off += 4
        else:
            asn = struct.unpack_from(">H", body, off)[0]
            off += 2
        peers.append({"i": i, "ip": ip, "asn": asn, "bgp_id": pid, "v4": 0, "v6": 0})
    return {"collector": bgp_id, "view": view, "peers": peers}


def _rib_peers(body: bytes, off: int, addpath: bool) -> list[int]:
    """Peer indexes of the RIB entries that start at `off`."""
    count = struct.unpack_from(">H", body, off)[0]
    off += 2
    out = []
    skip = 10 if addpath else 6           # peer index(2) + originated(4) [+ path id(4)], then attr len
    for _ in range(count):
        idx = (body[off] << 8) | body[off + 1]
        alen = (body[off + skip] << 8) | body[off + skip + 1]
        off += skip + 2 + alen
        out.append(idx)
    if off > len(body):
        raise MrtError("truncated RIB entry")
    return out


# ----------------------------------------------------------------------------------- the scan
def scan(path: str | Path, index_path: str | Path | None = None,
         progress: Callable[[float], None] | None = None) -> dict:
    """Reads the dump once. Writes the IPv4 index to `index_path` (default: <path>.idx) and
    returns the summary: format, collector, view, time, peers with v4/v6 counts, totals."""
    path = Path(path)
    index_path = Path(index_path) if index_path else path.with_name(path.name + ".idx")
    size = path.stat().st_size or 1
    stream, raw = open_dump(path)
    info: dict = {"format": None, "collector": None, "view": "", "time": None, "peers": [],
                  "v4_prefixes": 0, "v6_prefixes": 0, "records": 0, "skipped_records": 0}
    peers: list[dict] = []
    width = 0
    v1: dict[tuple[int, int], int] = {}            # TABLE_DUMP: (addr, len) -> peer bitmap
    v1_peers: dict[tuple[str, int], int] = {}
    tmp = index_path.with_name(index_path.name + ".part")
    out = open(tmp, "wb")
    buf = bytearray()
    n4 = 0
    last = -1.0
    try:
        out.write(INDEX_MAGIC + bytes(8))           # magic, then width (4) and count (4), set at the end
        for ts, typ, sub, body in records(stream):
            info["records"] += 1
            if info["time"] is None:
                info["time"] = ts
            if typ == TABLE_DUMP_V2:
                info["format"] = "TABLE_DUMP_V2"
                if sub == PEER_INDEX_TABLE:
                    t = parse_peer_table(body)
                    info["collector"], info["view"] = t["collector"], t["view"]
                    peers = t["peers"]
                    width = max(1, (len(peers) + 7) // 8)
                elif sub in (RIB_IPV4_UNICAST, RIB_IPV4_UNICAST_ADDPATH):
                    if not peers:
                        raise MrtError("RIB record before the PEER_INDEX_TABLE")
                    addr, plen, off = _prefix(body, 4, False)
                    mask = 0
                    for idx in _rib_peers(body, off, sub == RIB_IPV4_UNICAST_ADDPATH):
                        if idx < len(peers):
                            mask |= 1 << idx
                    for idx in _bits(mask):
                        peers[idx]["v4"] += 1
                    buf += struct.pack(">BI", plen, addr) + mask.to_bytes(width, "little")
                    n4 += 1
                    if len(buf) > 1 << 20:
                        out.write(buf)
                        buf.clear()
                elif sub in (RIB_IPV6_UNICAST, RIB_IPV6_UNICAST_ADDPATH):
                    if peers:
                        _a, _l, off = _prefix(body, 4, True)
                        for idx in set(_rib_peers(body, off, sub == RIB_IPV6_UNICAST_ADDPATH)):
                            if idx < len(peers):
                                peers[idx]["v6"] += 1
                    info["v6_prefixes"] += 1
                else:
                    info["skipped_records"] += 1
            elif typ == TABLE_DUMP:
                info["format"] = "TABLE_DUMP"
                if sub == 1:                                    # AFI IPv4
                    addr = struct.unpack_from(">I", body, 4)[0]
                    plen = body[8]
                    pip = str(ipaddress.IPv4Address(body[14:18]))
                    pas = struct.unpack_from(">H", body, 18)[0]
                    idx = v1_peers.setdefault((pip, pas), len(v1_peers))
                    v1[(addr, plen)] = v1.get((addr, plen), 0) | (1 << idx)
                elif sub == 2:
                    pip = str(ipaddress.IPv6Address(body[26:42]))
                    pas = struct.unpack_from(">H", body, 42)[0]
                    idx = v1_peers.setdefault((pip, pas), len(v1_peers))
                    while len(peers) <= idx:
                        peers.append({"i": len(peers), "ip": "", "asn": 0, "bgp_id": "", "v4": 0, "v6": 0})
                    peers[idx]["v6"] += 1
                    info["v6_prefixes"] += 1
                else:
                    info["skipped_records"] += 1
            else:
                info["skipped_records"] += 1
            if progress and info["records"] % 4096 == 0:
                p = min(1.0, raw.pos / size)
                if p - last >= 0.01:
                    progress(p)
                    last = p
        if info["format"] == "TABLE_DUMP":
            for (ip, asn), idx in v1_peers.items():
                while len(peers) <= idx:
                    peers.append({"i": len(peers), "ip": "", "asn": 0, "bgp_id": "", "v4": 0, "v6": 0})
                peers[idx].update(ip=ip, asn=asn, bgp_id=ip)
            width = max(1, (len(peers) + 7) // 8)
            for (addr, plen), mask in sorted(v1.items()):
                for idx in _bits(mask):
                    peers[idx]["v4"] += 1
                buf += struct.pack(">BI", plen, addr) + mask.to_bytes(width, "little")
                n4 += 1
        if info["format"] is None:
            raise MrtError("no TABLE_DUMP or TABLE_DUMP_V2 records: is this an MRT RIB dump?")
        out.write(buf)
        out.seek(len(INDEX_MAGIC))
        out.write(struct.pack(">II", width, n4))
    except Exception:
        out.close()
        tmp.unlink(missing_ok=True)
        raise
    finally:
        stream.close()
    out.close()
    tmp.replace(index_path)
    info["v4_prefixes"] = n4
    info["peers"] = peers
    if progress:
        progress(1.0)
    return info


def _bits(mask: int) -> Iterator[int]:
    i = 0
    while mask:
        if mask & 1:
            yield i
        mask >>= 1
        i += 1


def read_index(index_path: str | Path) -> Iterator[tuple[int, int, int]]:
    """(addr, len, peer bitmap) for every IPv4 prefix in the index."""
    with open(index_path, "rb") as f:
        head = f.read(16)
        if head[:8] != INDEX_MAGIC:
            raise MrtError("not a TrafficGenerator MRT index")
        width, count = struct.unpack(">II", head[8:16])
        rec = 5 + width
        unpack = struct.Struct(">BI").unpack_from
        while True:
            chunk = f.read(rec * 65536)
            if not chunk:
                return
            for off in range(0, len(chunk) - rec + 1, rec):
                plen, addr = unpack(chunk, off)
                yield addr, plen, int.from_bytes(chunk[off + 5: off + rec], "little")


# --------------------------------------------------------------------------------- the select
class _Excluder:
    """True for a prefix that overlaps (contains or is inside) any excluded network."""

    def __init__(self, nets: Iterable[str]):
        self.nets = []
        for n in nets:
            net = ipaddress.ip_network(n, strict=False)
            if net.version == 4:
                self.nets.append((int(net.network_address), net.prefixlen))

    def __call__(self, addr: int, plen: int) -> bool:
        for naddr, nlen in self.nets:
            m = min(plen, nlen)
            mask = (0xFFFFFFFF << (32 - m)) & 0xFFFFFFFF if m else 0
            if (addr & mask) == (naddr & mask):
                return True
        return False


def select(index_path: str | Path, peers: list[int], max_total: int | None = None,
           max_per_router: int | None = None, exclude: Iterable[str] = (), seed: int = 1,
           with_prefixes: bool = True) -> dict:
    """N chosen peers (indexes in the peer table) -> N prefix lists, in the order given.

    Pass 1 counts the candidates (IPv4, /8 or longer, held by a chosen peer, no overlap with
    `exclude` or NON_UNICAST). If there are more than `max_total`, a seeded uniform sample of `max_total` of
    them is kept (not the first ones: the dump is sorted by address). Pass 2 gives each kept
    prefix to the chosen peer that holds it and has the fewest so far, skipping peers already at
    `max_per_router`."""
    if not peers:
        raise MrtError("choose at least one peer")
    if len(set(peers)) != len(peers):
        raise MrtError("a peer is chosen twice")
    chosen = 0
    for p in peers:
        chosen |= 1 << p
    excl = _Excluder([*NON_UNICAST, *exclude])
    stats = {"held": 0, "short": 0, "excluded": 0, "candidates": 0, "duplicates": 0,
             "sampled_out": 0, "over_router_cap": 0, "imported": 0}
    for addr, plen, mask in read_index(index_path):
        m = mask & chosen
        if not m:
            continue
        stats["held"] += 1
        if plen < MIN_LEN:
            stats["short"] += 1
        elif excl(addr, plen):
            stats["excluded"] += 1
        else:
            stats["candidates"] += 1
            if m & (m - 1):
                stats["duplicates"] += bin(m).count("1") - 1
    keep: set[int] | None = None
    if max_total is not None and stats["candidates"] > max_total:
        keep = set(random.Random(seed).sample(range(stats["candidates"]), max_total))
        stats["sampled_out"] = stats["candidates"] - max_total
    cap = max_per_router or 0
    pos = {p: k for k, p in enumerate(peers)}
    counts = [0] * len(peers)
    lists: list[list[str]] = [[] for _ in peers]
    cand = -1
    for addr, plen, mask in read_index(index_path):
        m = mask & chosen
        if not m or plen < MIN_LEN or excl(addr, plen):
            continue
        cand += 1
        if keep is not None and cand not in keep:
            continue
        best = -1
        for idx in _bits(m):
            k = pos[idx]
            if cap and counts[k] >= cap:
                continue
            if best < 0 or counts[k] < counts[best]:
                best = k
        if best < 0:
            stats["over_router_cap"] += 1
            continue
        counts[best] += 1
        if with_prefixes:
            lists[best].append(f"{ipaddress.IPv4Address(addr)}/{plen}")
    stats["imported"] = sum(counts)
    stats["memory_mb"] = round(stats["imported"] * BYTES_PER_PREFIX / 1e6, 1)
    out = {"peers": peers, "counts": counts, "stats": stats}
    if with_prefixes:
        out["prefixes"] = lists
    return out


def top_peers(info: dict, n: int) -> list[int]:
    """The `n` peers with the most IPv4 prefixes (full tables first)."""
    order = sorted(info["peers"], key=lambda p: (-p["v4"], p["i"]))
    return [p["i"] for p in order[:n] if p["v4"] > 0]


def main(argv: list[str] | None = None) -> int:
    """`python -m tgen.mrt FILE [--peers N]`: the scan summary and a preview, for checks."""
    import argparse
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("file")
    ap.add_argument("--peers", type=int, default=12)
    ap.add_argument("--max-total", type=int)
    ap.add_argument("--exclude", action="append", default=["10.100.0.0/16"])
    a = ap.parse_args(argv)
    info = scan(a.file)
    sel = select(Path(a.file + ".idx"), top_peers(info, a.peers), a.max_total, exclude=a.exclude,
                 with_prefixes=False)
    print(json.dumps({k: v for k, v in info.items() if k != "peers"} | {"peer_count": len(info["peers"])}, indent=1))
    print(json.dumps(sel, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
