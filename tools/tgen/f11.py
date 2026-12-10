# SPDX-License-Identifier: MIT
"""F11 data-plane convergence (P6d, doc 11 §2.4, RFC 7747 style).

Input: the sink results of a BGP run with data-plane traffic. Every router node runs a sink
that counts our frames in 100 ms bins keyed "<sender node>.<group>", where the group is the
receiving router's number (R07 -> 7). The run's phases give the events: a flap affects the
groups of its selected routers, a withdraw affects every group.

For each event and each affected group, from the pre-event baseline (the offered rate):
  - convergence time: event -> the delivered rate is back to >= 99 % of the baseline and stays
    there for 3 s (judged on a centred 1 s mean, so the resolution is about ±0.5 s; a later
    one-off dip, e.g. a sender hiccup that also shows in the other groups, does not count);
  - loss-derived convergence time: frames lost after the event / baseline rate;
  - blackhole: the longest run of bins with no frames at all.
A group that has not recovered when the window ends (next event or traffic stop) reports
convergence None and "recovered": False.
"""
from __future__ import annotations

import re

RECOVER = 0.99
SMOOTH_BINS = 10          # 1 s at 100 ms bins
HOLD_BINS = 30            # recovered = back at >= 99 % for 3 s
BASE_MAX_S = 10.0         # baseline: up to 10 s just before the event
MAX_FIG_PTS = 1500


def group_of(name: str) -> int:
    m = re.search(r"(\d+)$", name)
    return int(m.group(1)) if m else 0


def series_by_group(sinks: dict[str, dict], home: dict[int, str] | None = None
                    ) -> tuple[dict[int, list[int]], int, int, dict]:
    """Frames per bin for each group, summed over the senders, on one time base.
    With `home` (group -> node of its router), only frames that reached that node count; frames of a
    group seen on another node (the DUT sent them elsewhere, e.g. to a covering prefix of another
    router, or the switch flooded them) and groups that are no router are counted apart.
    Returns (series, t0_ms of bin 0, bin_ms, {"elsewhere": {group: frames}, "unknown": {group: frames}})."""
    bin_ms = next((s.get("bin_ms") for s in sinks.values() if s.get("bin_ms")), 100)
    t0 = min((s["t_start_ns"] // 1_000_000 for s in sinks.values() if s.get("t_start_ns")), default=0)
    out: dict[int, list[int]] = {}
    other = {"elsewhere": {}, "unknown": {}}
    for node, s in sinks.items():
        off = (s.get("t_start_ns", t0 * 1_000_000) // 1_000_000 - t0) // bin_ms
        for key, v in (s.get("bins") or {}).items():
            g = int(key.split(".")[1])
            if home is not None and g not in home:
                other["unknown"][g] = other["unknown"].get(g, 0) + sum(v)
                continue
            if home is not None and home[g] != node:
                other["elsewhere"][g] = other["elsewhere"].get(g, 0) + sum(v)
                continue
            d = out.setdefault(g, [])
            need = off + len(v)
            if len(d) < need:
                d.extend([0] * (need - len(d)))
            for i, x in enumerate(v):
                d[off + i] += x
    for g in (home or {}):
        out.setdefault(g, [])
    n = max((len(v) for v in out.values()), default=0)
    for v in out.values():
        v.extend([0] * (n - len(v)))
    return out, t0, bin_ms, other


def events_from_phases(phases: list[dict], groups: list[int], start_ms: int, stop_ms: int) -> list[dict]:
    """Flap and withdraw phases while traffic ran -> [{kind, at_ms, groups, routers, idx}]."""
    ev = []
    for p in phases:
        at = p.get("at_ms")
        if at is None or at < start_ms or at >= stop_ms:
            continue
        if p["type"] == "flap":
            sel = (p.get("params") or {}).get("selected") or []
            ev.append({"idx": p["idx"], "kind": "flap", "at_ms": at, "routers": sel,
                       "groups": sorted({group_of(r) for r in sel} & set(groups)),
                       "detail": (p.get("params") or {}).get("kind")})
        elif p["type"] == "withdraw":
            ev.append({"idx": p["idx"], "kind": "withdraw", "at_ms": at, "routers": [], "groups": sorted(groups)})
    return ev


def _smooth(v: list[int], lo: int, hi: int) -> list[float]:
    """Centred moving mean over SMOOTH_BINS for bins lo..hi-1 (window clipped to lo..hi)."""
    half = SMOOTH_BINS // 2
    pre = [0]
    for x in v[lo:hi]:
        pre.append(pre[-1] + x)
    out = []
    n = hi - lo
    for i in range(n):
        a, b = max(0, i - half + 1), min(n, i + half + 1)
        out.append((pre[b] - pre[a]) / (b - a))
    return out


def group_event(v: list[int], e0: int, end: int, base_lo: int, bin_s: float) -> dict:
    """One group around one event: v = frames per bin, event at bin e0, window to bin end (excl.)."""
    base = v[base_lo:e0]
    b = sum(base) / len(base) if base else 0.0
    if b <= 0 or end <= e0:
        return {"baseline_pps": 0.0, "convergence_s": None, "loss_convergence_s": None, "blackhole_s": None,
                "lost": None, "recovered": None}
    sm = _smooth(v, e0, end)
    bad = [i for i, x in enumerate(sm) if x < RECOVER * b]
    lost = max(0.0, sum(b - x for x in v[e0:end]))
    # longest run of empty bins
    run = best = 0
    for x in v[e0:end]:
        run = run + 1 if x == 0 else 0
        best = max(best, run)
    # recovery: from the first bad bin, the first point where the 1 s mean is back at >= 99 % and
    # stays there for HOLD_BINS (or to the window's end); a later one-off dip does not count
    conv, recovered = 0.0, True
    if bad:
        recovered = False
        thr = RECOVER * b
        i = bad[0]
        while i < len(sm):
            j = i
            while j < len(sm) and j - i < HOLD_BINS and sm[j] >= thr:
                j += 1
            if j - i >= HOLD_BINS or (j == len(sm) and j - i >= SMOOTH_BINS):
                conv, recovered = i * bin_s, True
                break
            i = j + 1
    return {"baseline_pps": round(b / bin_s, 1), "convergence_s": round(conv, 2) if recovered else None,
            "loss_convergence_s": round(lost / b * bin_s, 2), "blackhole_s": round(best * bin_s, 2),
            "lost": int(round(lost)), "recovered": recovered, "window_s": round((end - e0) * bin_s, 2)}


def evaluate(sinks: dict[str, dict], phases: list[dict], routers: list[dict], start_ms: int, stop_ms: int,
             settle_s: float = 1.0, fig_t0_ms: int | None = None) -> dict:
    """sinks: node -> sink result; routers: meta["routers"] (name, node). Returns the report block."""
    names = {group_of(r["name"]): r for r in routers}
    home = {g: r["node"] for g, r in names.items()} if all(r.get("node") in sinks for r in routers) else None
    ser, t0, bin_ms, other = series_by_group(sinks, home)
    bin_s = bin_ms / 1000
    groups = sorted(ser)
    ev = events_from_phases(phases, groups, start_ms, stop_ms)
    # a series ends with the last frame that arrived: after a withdraw nothing does, so pad to the stop
    nbins = max(max((len(v) for v in ser.values()), default=0), int((stop_ms - t0) // bin_ms) + 1)
    for v in ser.values():
        v.extend([0] * (nbins - len(v)))
    to_bin = lambda ms: max(0, min(nbins, int((ms - t0) // bin_ms)))  # noqa: E731
    first_ok = to_bin(start_ms + settle_s * 1000)
    stop_bin = max(0, to_bin(stop_ms) - 2)     # the last bins are partial (senders stopping)
    out_ev = []
    for k, e in enumerate(ev):
        e0 = to_bin(e["at_ms"])
        end = to_bin(ev[k + 1]["at_ms"]) if k + 1 < len(ev) else stop_bin
        base_lo = max(first_ok, e0 - int(BASE_MAX_S / bin_s))
        if k > 0:   # the baseline must not reach into the previous event's window
            base_lo = max(base_lo, e0 - max(1, int(2 / bin_s)))
        rows = []
        for g in e["groups"]:
            r = group_event(ser[g], e0, end, base_lo, bin_s)
            r.update(group=g, router=names.get(g, {}).get("name", f"G{g}"), node=names.get(g, {}).get("node"))
            rows.append(r)
        # collateral: frames lost by the groups the event did not touch
        others = [g for g in groups if g not in e["groups"]]
        coll = sum(group_event(ser[g], e0, end, base_lo, bin_s)["lost"] or 0 for g in others)

        def mx(key):
            vals = [r[key] for r in rows if r.get(key) is not None]
            return max(vals) if vals else None
        out_ev.append({"idx": e["idx"], "kind": e["kind"], "detail": e.get("detail"),
                       "t_s": round((e["at_ms"] - (fig_t0_ms or t0)) / 1000, 2),
                       "routers": e["routers"], "groups": rows,
                       "blackhole_max_s": mx("blackhole_s"), "convergence_max_s": mx("convergence_s"),
                       "loss_convergence_max_s": mx("loss_convergence_s"),
                       "not_recovered": [r["router"] for r in rows if r["recovered"] is False],
                       "collateral_lost": int(coll)})
    other = {k: {(names.get(g, {}).get("name") or f"G{g}"): n for g, n in v.items()} for k, v in other.items()}
    return {"bin_ms": bin_ms, "groups": len(groups), "events": out_ev,
            "delivered_elsewhere": other["elsewhere"], "unknown_groups": other["unknown"],
            "figure": figure(ser, t0, bin_ms, ev, names, fig_t0_ms if fig_t0_ms is not None else t0, first_ok, stop_bin)}


def figure(ser: dict[int, list[int]], t0: int, bin_ms: int, ev: list[dict], names: dict, fig_t0: int,
           lo: int, hi: int) -> dict:
    """Delivered packets/s for the affected groups, and the mean of the others, as [t_s, pps] lines."""
    affected = sorted({g for e in ev for g in e["groups"]})
    if len(affected) > 12:   # a withdraw touches every group: draw the flapped ones and the rest as a mean
        flapped = sorted({g for e in ev if e["kind"] == "flap" for g in e["groups"]})
        affected = flapped[:12]
    others = [g for g in ser if g not in affected]
    n = max(0, hi - lo)
    step = max(1, -(-n // MAX_FIG_PTS))      # merge bins so a line has at most MAX_FIG_PTS points
    w_s = step * bin_ms / 1000

    def line(v: list[float]) -> list[list[float]]:
        pts = []
        for i in range(lo, hi, step):
            seg = v[i:min(hi, i + step)]
            pts.append([round((t0 + i * bin_ms - fig_t0) / 1000, 2), round(sum(seg) / len(seg) / (bin_ms / 1000), 1)])
        return pts
    lines = [{"name": names.get(g, {}).get("name", f"G{g}"), "group": g, "pts": line(ser[g])} for g in affected]
    if others:
        mean = [sum(ser[g][i] for g in others) / len(others) for i in range(len(next(iter(ser.values()))))]
        lines.append({"name": "others", "group": None, "mean_of": len(others), "pts": line(mean)})
    return {"lines": lines, "resolution_s": w_s,
            "events": [[round((e["at_ms"] - fig_t0) / 1000, 2), e["kind"], e["routers"]] for e in ev]}
