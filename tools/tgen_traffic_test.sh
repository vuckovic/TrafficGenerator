#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# P6a/P6b data-plane test from CMNODE01 (doc 11): senders on some nodes, a sink on another,
# a synchronised start, then the results are collected and compared (loss, AC2, AC3).
#
#   tools/tgen_traffic_test.sh --senders 2 --rate 190M --duration 60            # P6a: one node
#   tools/tgen_traffic_test.sh --rate 992M --duration 660                       # P6b: AC2 (5 senders, IMIX)
#   tools/tgen_traffic_test.sh --rate 955M --size 1518 --duration 660           # P6b: 1518 B frames
#
# --rps MASK spreads the sink's receive processing over these cores (RPS, hex mask; default e = cores 1-3,
# leaving core 0 to the NIC interrupt); --rps off leaves the kernel setting alone. Restored afterwards.
# --rate is the TOTAL L1 rate; it is split by node weight (CMNODE01 at 0.7, spec §10.2).
# Needs: SSH keys from CMNODE01 to the nodes (controller-bootstrap.sh), passwordless sudo on the
# nodes (the CLI needs CAP_NET_RAW), and the agent 0.5.0 binary deployed to /opt/tgen/bin by the playbook.
set -euo pipefail

RATE="190M"; SIZE="imix"; DURATION=60; RAMP=5; SENDERS="1,2,3,4,5"; SINK=6; FLOWS=10000
RPS="e"; IFACE="eth0"; MGMT_PREFIX="192.168.100"; TEST_PREFIX="10.100.0"; BASE=10; USER_="${USER}"
BIN=/opt/tgen/bin/tgen-agent
while [ $# -gt 0 ]; do
  case "$1" in
    --rate) RATE="$2"; shift 2 ;;
    --size) SIZE="$2"; shift 2 ;;
    --duration) DURATION="$2"; shift 2 ;;
    --ramp-up) RAMP="$2"; shift 2 ;;
    --senders) SENDERS="$2"; shift 2 ;;
    --sink) SINK="$2"; shift 2 ;;
    --flows) FLOWS="$2"; shift 2 ;;
    --iface) IFACE="$2"; shift 2 ;;
    --rps) RPS="$2"; shift 2 ;;
    --user) USER_="$2"; shift 2 ;;
    -h|--help) sed -n '3,14p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[ "$SINK" = 1 ] && { echo "CMNODE01 is never the sink (spec §10.2)" >&2; exit 2; }

SSH=(ssh -n -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new)
mgmt() { echo "${MGMT_PREFIX}.$((BASE + $1))"; }
OUT=~/tgen-test-results/p6-$(date +%Y%m%d-%H%M%S)
mkdir -p "$OUT"
LOCAL_BIN="$(dirname "$0")/../agent/build/tgen-agent"
[ -x "$LOCAL_BIN" ] || LOCAL_BIN=$BIN

# split the total rate by weight
total_bps=$(python3 -c "
s='$RATE'.strip(); m={'K':1e3,'M':1e6,'G':1e9}.get(s[-1].upper(),1); print(float(s[:-1] if m!=1 else s)*m)")
IFS=',' read -r -a NODES <<< "$SENDERS"
wsum=$(python3 -c "print(sum(0.7 if int(n)==1 else 1.0 for n in '$SENDERS'.split(',')))")

echo "== sink CMNODE0${SINK}, senders ${SENDERS}, total ${RATE} L1, ${SIZE}, ${DURATION} s (+${RAMP} s ramp) -> $OUT"
for n in "${NODES[@]}" "$SINK"; do
  v=$("${SSH[@]}" "${USER_}@$(mgmt "$n")" "$BIN --version" 2>/dev/null || echo "unreachable")
  echo "   CMNODE0$n agent $v"
  case "$v" in 0.5.*|0.6.*|0.7.*) ;; *) echo "CMNODE0$n needs agent >= 0.5.0 (build, then run the playbook)" >&2; exit 1 ;; esac
done

# receive packet steering on the sink: the NIC has one RX queue, so without it one core does all the
# per-packet work and drops frames at small sizes (P6b run 2026-12-08: 14 % loss at IMIX, none at 1518 B)
SINK_HOST="${USER_}@$(mgmt "$SINK")"
if [ "$RPS" != "off" ]; then
  OLD_RPS=$("${SSH[@]}" "$SINK_HOST" "cat /sys/class/net/$IFACE/queues/rx-0/rps_cpus")
  "${SSH[@]}" "$SINK_HOST" "for q in /sys/class/net/$IFACE/queues/rx-*/rps_cpus; do echo $RPS | sudo -n tee \$q >/dev/null; done"
  echo "   CMNODE0$SINK RPS on $IFACE: $OLD_RPS -> $RPS"
  trap '"${SSH[@]}" "$SINK_HOST" "for q in /sys/class/net/$IFACE/queues/rx-*/rps_cpus; do echo $OLD_RPS | sudo -n tee \$q >/dev/null; done" || true' EXIT
fi

# sink first, then the senders at one absolute start time
SINK_S=$((DURATION + RAMP + 12))
"${SSH[@]}" "${USER_}@$(mgmt "$SINK")" "sudo -n $BIN traffic sink --iface $IFACE --threads 3 --cores 1,2,3 \
  --duration $SINK_S --json /tmp/tgen-sink.json --quiet" > "$OUT/sink.log" 2>&1 &
SINK_PID=$!
sleep 2
AT=$(( $(date +%s%3N) + 4000 ))
PIDS=()
for n in "${NODES[@]}"; do
  r=$(python3 -c "w=0.7 if $n==1 else 1.0; print(int($total_bps*w/$wsum))")
  echo "   CMNODE0$n sends $(python3 -c "print(round($r/1e6,1))") Mbit/s L1"
  "${SSH[@]}" "${USER_}@$(mgmt "$n")" "sudo -n $BIN traffic send --iface $IFACE --next-hop ${TEST_PREFIX}.$((BASE + SINK)) \
    --rate $r --size $SIZE --duration $DURATION --ramp-up $RAMP --flows $FLOWS --node $n --at $AT \
    --json /tmp/tgen-send-$n.json --quiet" > "$OUT/send-$n.log" 2>&1 &
  PIDS+=($!)
done
fail=0
for p in "${PIDS[@]}"; do wait "$p" || fail=1; done
wait "$SINK_PID" || fail=1
[ $fail = 0 ] || { echo "a node failed; see the logs in $OUT" >&2; tail -n 3 "$OUT"/*.log >&2; exit 1; }

scp -q -o BatchMode=yes "${USER_}@$(mgmt "$SINK"):/tmp/tgen-sink.json" "$OUT/sink.json"
FILES=()
for n in "${NODES[@]}"; do
  scp -q -o BatchMode=yes "${USER_}@$(mgmt "$n"):/tmp/tgen-send-$n.json" "$OUT/send-$n.json"
  FILES+=("$OUT/send-$n.json")
done
echo
"$LOCAL_BIN" traffic compare "$OUT/sink.json" "${FILES[@]}" | tee "$OUT/summary.txt"
echo
echo "results: $OUT"
