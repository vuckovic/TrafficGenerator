# SPDX-License-Identifier: MIT
"""Scenario model and presets (spec §5, docs/08 §4)."""
from __future__ import annotations

import copy
from typing import Literal

from pydantic import BaseModel, Field, model_validator

PhaseType = Literal["establish", "announce", "steady", "churn", "flap", "withdraw", "teardown"]


class Step(BaseModel):
    add: float = Field(gt=0)
    every_s: float = Field(gt=0)
    max: float = Field(gt=0)


class Phase(BaseModel):
    type: PhaseType
    per_s: float = Field(0, ge=0)                     # establish stagger
    rate: float = Field(0, ge=0)                      # announce/withdraw/teardown: prefixes/s, churn: ops/s
    mix: dict[str, float] | None = None               # churn
    step: Step | None = None                          # churn: stepped load
    kind: Literal["reset", "silent", "withdraw_all"] = "reset"   # flap
    routers: int | list[str] = 1                      # flap: how many (or which) routers
    down_s: float = Field(5, ge=0)
    duration_s: float = Field(0, ge=0)                # steady / churn / flap
    timeout_s: float = Field(0, ge=0)                 # establish / announce / withdraw / teardown (0 = default)

    @model_validator(mode="after")
    def _check(self):
        if self.type in ("steady", "churn", "flap") and self.duration_s <= 0:
            raise ValueError(f"{self.type}: duration_s must be > 0")
        if self.type == "churn" and not self.mix:
            self.mix = {"announce": 40, "withdraw": 40, "attr": 20}
        return self


class Dut(BaseModel):
    profile: str | None = None
    adapter: str | None = None            # mikrotik | cisco | bird-ssh | frr | quagga
    ip: str | None = None
    ssh_host: str | None = None
    user: str | None = None
    asn: int | None = None
    role: Literal["route_server", "route_reflector", "router"] | None = None
    mrai: float | None = None
    configure: bool = True                # push the neighbours before the run (needs an adapter)
    keep_config: bool = False
    password: str | None = Field(None, exclude=True)   # never stored
    enable: str | None = Field(None, exclude=True)     # Cisco enable secret, never stored
    poll_s: float = Field(10, ge=0, le=60)
    # per-run overrides of the device's inventory values (U10, U16-U18, U13)
    ssh_port: int | None = Field(None, ge=1, le=65535)
    max_routes: int | None = Field(None, ge=1)
    min_free_mem_pct: float | None = Field(None, ge=0, le=50)
    link_mbps: float | None = Field(None, gt=0)
    interface: str | None = None
    ssh_legacy: bool | None = None
    sudo: bool | None = None
    bird_include: str | None = None
    # U5: SNMP v2c polling, read-only; community from the request (never stored) or TGEN_DUT_SNMP_<PROFILE>
    snmp: bool | None = None
    snmp_host: str | None = None
    snmp_port: int | None = Field(None, ge=1, le=65535)
    snmp_community: str | None = Field(None, exclude=True, max_length=64)


class MrtSource(BaseModel):
    """P6f (D4): the routers' prefixes come from an MRT RIB dump instead of the generator. Each
    chosen peer of the dump becomes one router (in this order); prefixes only, the routers keep
    their own ASN and generated AS paths (Q3)."""
    id: str = Field(pattern=r"^m-\d{8}-\d{6}-[0-9a-f]{4}$")
    peers: list[int] = Field(min_length=1, max_length=600)
    max_total: int | None = Field(None, ge=1)
    max_per_router: int = Field(200_000, ge=1, le=200_000)

    @model_validator(mode="after")
    def _peers(self):
        if len(set(self.peers)) != len(self.peers) or min(self.peers) < 0:
            raise ValueError("MRT import: every peer once")
        return self


class Routers(BaseModel):
    total: int = Field(60, ge=1, le=600)
    # R1: routers per node by name (e.g. {"CMNODE01": 8, "CMNODE02": 13}); the total becomes their sum.
    # Absent: split by node weight (CMNODE01 0.7).
    per_node: dict[str, int] | None = None
    prefixes: int = Field(10_000, ge=1, le=200_000)
    per_update: int = Field(0, ge=0)
    seed: int = 1
    hold_time: int = Field(90, ge=3)
    mrt: MrtSource | None = None                     # P6f: prefixes from an MRT dump

    @model_validator(mode="after")
    def _per_node(self):
        if self.per_node is not None:
            if any(v < 0 for v in self.per_node.values()):
                raise ValueError("routers per node must be >= 0")
            self.per_node = {k: v for k, v in self.per_node.items() if v > 0}
            if not self.per_node:
                raise ValueError("routers per node: at least one router")
            self.total = sum(self.per_node.values())
            if self.total > 600:
                raise ValueError("at most 600 routers")
        if self.mrt:
            if self.per_node is not None and self.total != len(self.mrt.peers):
                raise ValueError(f"MRT import: {len(self.mrt.peers)} peers chosen but {self.total} routers per node")
            self.total = len(self.mrt.peers)
        return self


class Traffic(BaseModel):
    """Crafted TCP/UDP/ICMP traffic (P6c, spec §9, doc 04 T1-T15 and S2)."""
    senders: list[str] = ["CMNODE01", "CMNODE02", "CMNODE03", "CMNODE04", "CMNODE05"]
    sink: str | None = "CMNODE06"                      # S2; None = no sink (e.g. the DUT discards)
    next_hop: str | None = None                        # T4: an IPv4 on the test network; None = the sink
    dut: str | None = Field(None, max_length=120)      # label of the device the traffic goes through (UI, reports only)
    rate_mbps: float | None = Field(190, gt=0)         # T1: total L1 Mbit/s, split by node weight
    rate_kpps: float | None = Field(None, gt=0)        # T1 alternative: total kpps
    split: Literal["weighted", "equal"] = "weighted"   # T3: weighted keeps CMNODE01 at 0.7 (spec §10.2)
    duration_s: float = Field(60, ge=5, le=86400)      # T2
    ramp_up_s: float = Field(5, ge=0, le=600)
    shape: str = "constant"                            # T15: constant | onoff:ON/OFF | ramp:FROM%-TO%/S
    size: str = "imix"                                 # T11: imix | 64 | 64-1518
    mix: list[int] = [60, 35, 5]                       # T8: TCP / UDP / ICMP %
    src: str = "198.18.0.0/16"                         # T6
    dst: str = "198.19.0.0/16"                         # T5/T6: one group per subnet (comma separated)
    flows: int = Field(10_000, ge=1, le=1_000_000)     # T12, per node
    addr: Literal["random", "seq"] = "random"          # T7
    tcp_flags: str = "ack"                             # T9
    sport: str = "1024-65535"                          # T10
    dports: list[int] = [80, 443, 53]
    dscp: int = Field(0, ge=0, le=63)                  # T13
    ttl: int = Field(64, ge=1, le=255)
    payload: Literal["zeros", "random", "inc"] = "zeros"   # T14
    marker: bool = True                                # T14: loss and latency at the sink need it
    threads: int = Field(1, ge=1, le=4)                # TX threads per sender
    sink_threads: int = Field(3, ge=1, le=4)
    seed: int = 1
    # P6e: BGP stateless (spec §8, T16): TCP/179 segments carrying whole BGP messages; size, mix,
    # ports, flags and payload above then do not apply
    mode: Literal["ip", "bgp"] = "ip"
    bgp_mix: list[int] = [70, 20, 8, 1, 1]             # announce / withdraw / KEEPALIVE / OPEN / NOTIFICATION %
    bgp_per_update: int = Field(10, ge=1, le=300)      # prefixes per UPDATE

    @model_validator(mode="after")
    def _check(self):
        if len(self.bgp_mix) != 5 or min(self.bgp_mix) < 0 or sum(self.bgp_mix) != 100:
            raise ValueError("traffic: the BGP message mix must add up to 100 %")
        if self.mode == "bgp" and self.flows > 65535:
            raise ValueError("traffic: BGP stateless takes at most 65 535 flows per node")
        if (self.rate_mbps is None) == (self.rate_kpps is None):
            raise ValueError("traffic: give a rate in Mbit/s or in kpps, not both")
        if len(self.mix) != 3 or min(self.mix) < 0 or sum(self.mix) != 100:
            raise ValueError("traffic: the TCP/UDP/ICMP mix must add up to 100 %")
        if not self.senders:
            raise ValueError("traffic: at least one sender")
        if self.sink and self.sink in self.senders:
            raise ValueError(f"traffic: {self.sink} cannot be both a sender and the sink")
        if self.sink is None and not self.next_hop:
            raise ValueError("traffic: without a sink, give the next hop (the DUT)")
        if not self.dports or len(self.dports) > 64 or not all(0 <= p <= 65535 for p in self.dports):
            raise ValueError("traffic: 1-64 destination ports, 0-65535")
        return self


class DataPlane(BaseModel):
    """P6d: data-plane traffic through the DUT during a BGP run (Router role, doc 11 §2.3-2.4).
    Every router node sends towards the other routers' prefixes via the DUT and counts what
    arrives for its own routers; F11 measures the blackhole around flaps and withdrawals."""
    rate_mbps: float = Field(100, gt=0)                # total L1, split by node weight
    split: Literal["weighted", "equal"] = "weighted"
    senders: list[str] | None = None                   # None = every router node
    size: str = "imix"
    mix: list[int] = [0, 100, 0]                       # TCP / UDP / ICMP %
    dst_per_router: int = Field(8, ge=1, le=256)       # sampled destination prefixes per receiving router
    flows: int = Field(10_000, ge=1, le=1_000_000)
    dscp: int = Field(0, ge=0, le=63)
    ttl: int = Field(64, ge=2, le=255)
    threads: int = Field(1, ge=1, le=4)
    sink_threads: int = Field(2, ge=1, le=4)
    settle_s: float = Field(5, ge=1, le=120)           # baseline before the next phase starts
    seed: int = 1

    @model_validator(mode="after")
    def _check(self):
        if len(self.mix) != 3 or min(self.mix) < 0 or sum(self.mix) != 100:
            raise ValueError("data plane: the TCP/UDP/ICMP mix must add up to 100 %")
        return self


class Limits(BaseModel):
    max_duration_s: float = Field(3600, gt=0)


class Scenario(BaseModel):
    name: str = "run"
    run_type: Literal["bgp", "traffic"] = "bgp"        # G1
    dut: Dut = Dut()
    routers: Routers = Routers()
    phases: list[Phase] = []
    traffic: Traffic | None = None
    dataplane: DataPlane | None = None                 # P6d: BGP run with traffic through the DUT
    # P7a (AC6 full load): traffic from the senders into a sink beside a BGP run, from the moment
    # all sessions are up until teardown; duration_s is ignored (the phases decide)
    load: Traffic | None = None
    limits: Limits = Limits()

    @model_validator(mode="after")
    def _check(self):
        if self.run_type == "traffic":
            if self.traffic is None:
                raise ValueError("a traffic run needs the traffic settings")
            return self
        if self.load and self.dataplane:
            raise ValueError("full-load traffic and data-plane traffic use the same agent slots: choose one")
        if self.routers.mrt and self.dataplane:
            raise ValueError("data-plane traffic needs generated prefixes: MRT prefixes are real public "
                             "addresses (the DUT would forward test traffic towards them)")
        types = [p.type for p in self.phases]
        if not types or types[0] != "establish":
            raise ValueError("the first phase must be establish")
        if "announce" not in types:
            raise ValueError("an announce phase (initial load) is required")
        if types.count("establish") > 1:
            raise ValueError("only one establish phase")
        return self


DEFAULT_TIMEOUT = {"establish": 60.0, "announce": 300.0, "withdraw": 120.0, "teardown": 120.0}

_P = {
    "establish": {"type": "establish", "per_s": 0},
    "announce": {"type": "announce", "rate": 0},
    "steady": {"type": "steady", "duration_s": 60},
    "teardown": {"type": "teardown", "rate": 0},
}
PRESETS = {
    "quick_check": {"label": "Quick check", "phases": [_P["establish"], _P["announce"], _P["steady"], _P["teardown"]]},
    "initial_convergence": {"label": "Initial convergence", "phases": [_P["establish"], _P["announce"], _P["teardown"]]},
    "throughput_knee": {"label": "Throughput knee", "phases": [
        _P["establish"], _P["announce"],
        {"type": "churn", "rate": 100, "mix": {"announce": 40, "withdraw": 40, "attr": 20},
         "step": {"add": 100, "every_s": 30, "max": 2000}, "duration_s": 600},
        _P["teardown"]]},
    "resilience": {"label": "Resilience", "phases": [
        _P["establish"], _P["announce"], _P["steady"],
        {"type": "flap", "kind": "reset", "routers": 3, "down_s": 10, "duration_s": 60},
        _P["steady"], _P["teardown"]]},
    # P7a (doc 12): AC1-AC6 in one report: 60 x 10k with a paced announce (so the send lag is
    # measured), then 10 minutes steady; the UI also turns on full-load traffic at the AC2 rate
    "acceptance": {"label": "Acceptance (AC1-AC6)", "phases": [
        _P["establish"], {"type": "announce", "rate": 1000, "timeout_s": 300},
        {"type": "steady", "duration_s": 620}, _P["teardown"]]},
    "full_ixp_day": {"label": "Full IXP day", "phases": [
        _P["establish"], _P["announce"], {"type": "steady", "duration_s": 120},
        {"type": "churn", "rate": 100, "mix": {"announce": 40, "withdraw": 40, "attr": 20},
         "step": {"add": 100, "every_s": 60, "max": 1000}, "duration_s": 900},
        {"type": "flap", "kind": "reset", "routers": 3, "down_s": 10, "duration_s": 120},
        {"type": "flap", "kind": "silent", "routers": 2, "down_s": 1, "duration_s": 300},
        {"type": "steady", "duration_s": 120}, _P["teardown"]]},
}


def presets() -> dict:
    return copy.deepcopy(PRESETS)


def expand_churn(p: Phase) -> list[tuple[float, float]]:
    """Stepped churn -> [(offset_s, rate), ...] within the phase's duration."""
    if not p.step:
        return [(0.0, p.rate)]
    out, t, r = [], 0.0, p.rate
    while t < p.duration_s:
        out.append((t, min(r, p.step.max)))
        t += p.step.every_s
        r += p.step.add
    return out
