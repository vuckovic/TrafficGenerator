// SPDX-License-Identifier: MIT
// Data plane (P6, spec §9, doc 11): crafted TCP/UDP/ICMP frames sent through an
// AF_PACKET TX ring at a paced rate, and a sink that counts them through an
// AF_PACKET RX ring with fanout.
//
// Every frame carries a marker:
//   - IPv4 ID = 0x74NN, NN = sending node (the sink's BPF filter accepts only these)
//   - UDP / ICMP: the first 12 payload bytes = flow(2) group(2) seq(4) tx_us(4)
//   - TCP (a 64 B frame has only 6 payload bytes): window = flow, urgent pointer = group
//     (URG not set), sequence number = seq, acknowledgement number = tx_us
//   - BGP stateless (P6e, spec §8): TCP/179 segments, each carrying one whole BGP message, with
//     consistent sequence numbers per pseudo-session (flow); the marker moves to a TCP timestamp
//     option (NOP NOP TS, data offset 8): TSval = tx_us, TSecr = seq; window = flow + 1, urgent = group
// seq counts per flow from 0; tx_us is CLOCK_REALTIME in µs, low 32 bits.
#pragma once

#include <array>
#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include <linux/filter.h>

#include <nlohmann/json.hpp>

namespace tgen::dp {

inline constexpr std::uint8_t kIdTag = 0x74;      // high byte of the IPv4 ID
inline constexpr int kMarkerLen = 12;
inline constexpr int kFcs = 4;                     // frame sizes below include the FCS
inline constexpr int kL1Extra = 20;                // preamble + SFD + IFG
inline constexpr int kMinFrame = 64, kMaxFrame = 1518;

using Mac = std::array<std::uint8_t, 6>;

struct Cidr {
  std::uint32_t net = 0;   // host order, masked
  int len = 0;
  std::uint64_t size() const { return std::uint64_t{1} << (32 - len); }
  bool contains(std::uint32_t ip) const { return len == 0 || (ip >> (32 - len)) == (net >> (32 - len)); }
  bool overlaps(const Cidr& o) const;
};

// ---- parsing helpers (throw std::invalid_argument)
Cidr parse_cidr(const std::string& s);
std::vector<Cidr> parse_cidr_list(const std::string& s);       // "a/b,c/d"
Mac parse_mac(const std::string& s);
std::string format_mac(const Mac& m);
double parse_rate_bps(const std::string& s);                   // "190M", "1G", "900000k", "5e8"
std::vector<int> parse_int_list(const std::string& s);         // "80,443,53"

// ---- Internet checksum
std::uint32_t csum_add(std::uint32_t sum, const std::uint8_t* p, std::size_t n);   // even-aligned start
std::uint16_t csum_fold(std::uint32_t sum);

// ---- traffic description (T5-T15)
enum class SizeMode { Fixed, Range, Imix };
enum class Payload { Zeros, Random, Incrementing };
enum class Shape { Constant, OnOff, Ramp };

struct BgpStateless {                              // P6e, T16
  bool on = false;
  int pct_announce = 70, pct_withdraw = 20, pct_keepalive = 8, pct_open = 1, pct_notification = 1;
  int per_update = 10;                             // prefixes per UPDATE (announce and withdraw)
  Cidr pool{0x0A000000u, 8};                       // NLRI are random /24s from here (payload only)
};

struct TrafficSpec {
  int node = 1;                                    // 0-255, into the IPv4 ID
  Mac src_mac{}, dst_mac{};
  std::vector<Cidr> src{}, dst{};                  // one group per dst subnet, unless dst_group is given
  std::vector<std::uint16_t> dst_group{};          // P6d: group of each dst prefix (e.g. the receiving router)
  bool random_addr = true;                         // T7
  int pct_tcp = 60, pct_udp = 35, pct_icmp = 5;    // T8
  std::uint8_t tcp_flags = 0x18;                   // T9: PSH|ACK
  int sport_lo = 1024, sport_hi = 65535;           // T10
  std::vector<int> dports{80, 443, 53};
  SizeMode size_mode = SizeMode::Imix;             // T11
  int size_lo = 64, size_hi = 1518;                // fixed: size_lo
  int flows = 10000;                               // T12
  int dscp = 0, ttl = 64;                          // T13
  Payload payload = Payload::Zeros;                // T14
  bool marker = true;
  std::uint64_t seed = 1;
  BgpStateless bgp{};                              // P6e: frames carry BGP messages instead
};

struct ShapeSpec {                                 // T2, T15
  Shape shape = Shape::Constant;
  double ramp_up_s = 5;                            // 0 -> 100 % at the start
  int on_ms = 100, off_ms = 100;                   // on/off
  double ramp_from = 0.1, ramp_to = 1.0, ramp_s = 60;
  double factor(double t_s) const;                 // 0..1 at t seconds after the start
};

struct Flow {
  std::uint32_t src = 0, dst = 0;                  // host order
  std::uint16_t sport = 0, dport = 0;
  std::uint8_t proto = 17;
  std::uint16_t group = 0;
  std::uint32_t seq = 0;
  std::uint32_t tcp_seq = 0, tcp_ack = 0;          // BGP stateless: the pseudo-session's byte stream
};

// Builds the frames of one sender. Not thread-safe: one builder per TX thread.
class FrameBuilder {
 public:
  FrameBuilder(const TrafficSpec& spec, int first_flow, int n_flows);
  // writes the next frame (without FCS) into out; returns its length on the wire incl. FCS
  int next(std::uint8_t* out, std::uint32_t tx_us);
  double mean_frame() const;                       // mean wire size incl. FCS
  const std::vector<Flow>& flows() const { return flows_; }
  int next_size();                                 // exposed for tests (advances the size cycle)
  static constexpr int kBgpTcpHdr = 32;            // TCP header with NOP NOP TS

 private:
  int build(std::uint8_t* out, Flow& f, int flow_id, int frame, std::uint32_t tx_us);
  int build_bgp(std::uint8_t* out, Flow& f, int flow_id, std::uint32_t tx_us);
  void make_bgp_templates();
  struct BgpMsg { std::vector<std::uint8_t> bytes; std::uint32_t sum = 0; };
  std::array<std::vector<BgpMsg>, 5> bgp_msgs_{};  // announce, withdraw, keepalive, open, notification
  std::array<std::size_t, 5> bgp_pos_{};
  std::vector<std::uint8_t> bgp_cycle_;            // message type order (100 entries, shuffled)
  TrafficSpec spec_;
  int first_flow_;
  std::vector<Flow> flows_;
  std::vector<std::uint8_t> payload_;              // payload after the marker
  std::vector<std::uint32_t> payload_sum_;         // ones'-complement prefix sums of payload_
  std::vector<int> cycle_;                         // IMIX order
  std::size_t cycle_pos_ = 0, flow_pos_ = 0;
  std::uint64_t rng_;
};

// ---- receive-side accounting (unit-tested without sockets)
struct Marker {
  int node = -1, flow = 0, group = 0;
  std::uint32_t seq = 0, tx_us = 0;
  int proto = 0;
};
// decodes our marker from an Ethernet frame; false when it is not one of ours
bool decode(const std::uint8_t* frame, std::size_t len, Marker& m);

class SeqTracker {                                 // per (node, flow): gaps = loss, late = reorder
 public:
  void on(int node, int flow, std::uint32_t seq, std::uint64_t& lost, std::uint64_t& late);
  std::uint64_t expected(int node) const;          // sum over flows of (highest seq + 1)
 private:
  std::vector<std::vector<std::uint32_t>> next_;   // [node][flow] next expected seq + 1 (0 = unseen)
};

class LatencyHist {                                // µs, 8 sub-buckets per power of two
 public:
  void add(std::int64_t us);
  void merge(const LatencyHist& o);
  double quantile(double q) const;
  std::uint64_t count() const { return n_; }
  std::uint64_t negative() const { return neg_; }
  std::int64_t max() const { return max_; }
 private:
  static int index(std::uint64_t v);
  static std::uint64_t lower(int i);
  std::array<std::uint64_t, 8 + 41 * 8> b_{};
  std::uint64_t n_ = 0, neg_ = 0;
  std::int64_t max_ = 0;
};

// ---- sender
struct TxConfig {
  std::string iface;
  TrafficSpec spec;
  ShapeSpec shape;
  double rate_bps_l1 = 0;                          // L1 bits/s for the whole node
  double rate_pps = 0;                             // alternative: frames/s (T1 kpps)
  double duration_s = 60;
  std::vector<int> cores;                          // one TX thread per core (at least one thread)
};

class Sender {
 public:
  explicit Sender(TxConfig cfg);                   // opens the rings; throws std::runtime_error
  ~Sender();
  void start(std::int64_t at_ns = 0);              // CLOCK_REALTIME; 0 = now
  void stop();
  bool running() const;
  void join();
  struct Totals { std::uint64_t frames = 0, l2_bytes = 0, ring_full = 0; };
  Totals totals() const;
  nlohmann::json result() const;
  std::string error() const;                       // first TX error, empty if none
 private:
  struct Worker;
  void loop(Worker& w);
  mutable std::mutex err_m_;
  std::string error_;
  TxConfig cfg_;
  std::vector<std::unique_ptr<Worker>> workers_;
  std::vector<std::thread> threads_;
  std::atomic<bool> stop_{false};
  std::atomic<int> live_{0};
  std::int64_t t0_ns_ = 0, t_end_ns_ = 0;
};

// ---- sink
struct RxConfig {
  std::string iface;
  std::vector<Cidr> dst;                           // BPF: only these destinations (empty = any)
  int threads = 3;
  std::vector<int> cores;
  int bin_ms = 100;
};

class Sink {
 public:
  explicit Sink(RxConfig cfg);                     // throws std::runtime_error
  ~Sink();
  void start();
  void stop();
  void join();
  struct Totals { std::uint64_t frames = 0, l2_bytes = 0; };
  Totals totals() const;
  nlohmann::json result() const;                   // after join()
 private:
  struct Worker;
  void loop(Worker& w);
  RxConfig cfg_;
  std::vector<std::unique_ptr<Worker>> workers_;
  std::vector<std::thread> threads_;
  std::atomic<bool> stop_{false};
  std::int64_t t0_ns_ = 0, t1_ns_ = 0;
};

// ---- interface helpers
struct IfInfo { int index = 0; Mac mac{}; int speed_mbps = 0; };
IfInfo iface_info(const std::string& iface);       // throws std::runtime_error
// resolves an IPv4 neighbour's MAC through the kernel's ARP table (triggers ARP if needed)
bool resolve_mac(const std::string& iface, std::uint32_t ip, Mac& out, int timeout_ms = 2000);

std::vector<sock_filter> bpf_program(const std::vector<Cidr>& dst);   // the sink's filter

int traffic_main(int argc, char** argv, const std::string& version);  // "tgen-agent traffic ..."

}  // namespace tgen::dp
