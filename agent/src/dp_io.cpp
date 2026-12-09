// SPDX-License-Identifier: MIT
// Data plane I/O: the paced sender (AF_PACKET TX ring, TPACKET_V2) and the sink
// (AF_PACKET RX ring, TPACKET_V3, fanout by flow hash). Doc 11, §2.1-2.2.
#include <arpa/inet.h>
#include <linux/if_ether.h>
#include <linux/if_packet.h>
#include <net/if.h>
#include <poll.h>
#include <pthread.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <map>
#include <stdexcept>
#include <unordered_map>

#include "tgen/dataplane.hpp"

namespace tgen::dp {

namespace {

std::int64_t mono_ns() {
  timespec ts{};
  ::clock_gettime(CLOCK_MONOTONIC, &ts);
  return std::int64_t{ts.tv_sec} * 1'000'000'000 + ts.tv_nsec;
}
std::int64_t real_ns() {
  timespec ts{};
  ::clock_gettime(CLOCK_REALTIME, &ts);
  return std::int64_t{ts.tv_sec} * 1'000'000'000 + ts.tv_nsec;
}

void pin(std::thread& t, int core) {
  if (core < 0) return;
  cpu_set_t set;
  CPU_ZERO(&set);
  CPU_SET(core, &set);
  pthread_setaffinity_np(t.native_handle(), sizeof(set), &set);
}

[[noreturn]] void fail(const std::string& what) { throw std::runtime_error(what + ": " + std::strerror(errno)); }

constexpr int kTxFrameSize = 2048;   // ring slot
constexpr int kTxFrames = 1024;
constexpr int kBatch = 32;           // frames per send(): keeps bursts below the switch's port buffer
constexpr std::int64_t kTickNs = 100'000;

}  // namespace

// ================================================================== sender
struct Sender::Worker {
  int fd = -1;
  std::uint8_t* ring = nullptr;
  std::size_t ring_len = 0;
  int slot = 0;
  int core = -1;
  double share = 1;                  // of the node's rate
  std::unique_ptr<FrameBuilder> fb;
  std::atomic<std::uint64_t> frames{0}, l2_bytes{0}, ring_full{0};
  ~Worker() {
    if (ring) ::munmap(ring, ring_len);
    if (fd >= 0) ::close(fd);
  }
};

Sender::Sender(TxConfig cfg) : cfg_(std::move(cfg)) {
  if (!(cfg_.rate_bps_l1 > 0) && !(cfg_.rate_pps > 0)) throw std::invalid_argument("rate must be > 0");
  if (cfg_.duration_s <= 0 || cfg_.duration_s > 24 * 3600) throw std::invalid_argument("duration must be 0-86400 s");
  if (cfg_.spec.dst_mac[0] & 1) throw std::invalid_argument("destination MAC must be unicast");
  const IfInfo info = iface_info(cfg_.iface);
  if (cfg_.spec.src_mac == Mac{}) cfg_.spec.src_mac = info.mac;
  const int n = std::max<int>(1, static_cast<int>(cfg_.cores.size()));
  const int flows = cfg_.spec.flows;
  if (flows < n) throw std::invalid_argument("fewer flows than TX threads");
  for (int i = 0; i < n; ++i) {
    auto w = std::make_unique<Worker>();
    w->core = cfg_.cores.empty() ? -1 : cfg_.cores[static_cast<std::size_t>(i)];
    w->share = 1.0 / n;
    const int first = flows * i / n, last = flows * (i + 1) / n;
    w->fb = std::make_unique<FrameBuilder>(cfg_.spec, first, last - first);
    w->fd = ::socket(AF_PACKET, SOCK_RAW, 0);      // protocol 0: send only, never receives
    if (w->fd < 0) fail("packet socket (needs CAP_NET_RAW)");
    int v = TPACKET_V2;
    if (::setsockopt(w->fd, SOL_PACKET, PACKET_VERSION, &v, sizeof v) < 0) fail("PACKET_VERSION");
    int one = 1;
    ::setsockopt(w->fd, SOL_PACKET, PACKET_QDISC_BYPASS, &one, sizeof one);   // best effort
    ::setsockopt(w->fd, SOL_PACKET, PACKET_LOSS, &one, sizeof one);
    tpacket_req req{};
    req.tp_block_size = kTxFrameSize * 32;
    req.tp_frame_size = kTxFrameSize;
    req.tp_block_nr = kTxFrames / 32;
    req.tp_frame_nr = kTxFrames;
    if (::setsockopt(w->fd, SOL_PACKET, PACKET_TX_RING, &req, sizeof req) < 0) fail("PACKET_TX_RING");
    w->ring_len = std::size_t{req.tp_block_size} * req.tp_block_nr;
    void* m = ::mmap(nullptr, w->ring_len, PROT_READ | PROT_WRITE, MAP_SHARED, w->fd, 0);
    if (m == MAP_FAILED) fail("mmap TX ring");
    w->ring = static_cast<std::uint8_t*>(m);
    sockaddr_ll sa{};
    sa.sll_family = AF_PACKET;
    sa.sll_protocol = 0;
    sa.sll_ifindex = info.index;
    if (::bind(w->fd, reinterpret_cast<sockaddr*>(&sa), sizeof sa) < 0) fail("bind " + cfg_.iface);
    workers_.push_back(std::move(w));
  }
}

Sender::~Sender() {
  stop();
  join();
}

void Sender::start(std::int64_t at_ns) {
  const std::int64_t now = real_ns();
  t0_ns_ = at_ns > now ? at_ns : now;
  t_end_ns_ = t0_ns_ + static_cast<std::int64_t>(cfg_.duration_s * 1e9);
  live_ = static_cast<int>(workers_.size());
  for (auto& w : workers_) {
    threads_.emplace_back([this, wp = w.get()] {
      try {
        loop(*wp);
      } catch (const std::exception& e) {   // a TX error ends this thread, not the process (serve mode)
        std::lock_guard lk(err_m_);
        if (error_.empty()) error_ = e.what();
      }
      live_--;
    });
    pin(threads_.back(), w->core);
  }
}

void Sender::stop() { stop_ = true; }
bool Sender::running() const { return live_ > 0; }
std::string Sender::error() const {
  std::lock_guard lk(err_m_);
  return error_;
}
void Sender::join() {
  for (auto& t : threads_)
    if (t.joinable()) t.join();
}

Sender::Totals Sender::totals() const {
  Totals t;
  for (const auto& w : workers_) {
    t.frames += w->frames.load(std::memory_order_relaxed);
    t.l2_bytes += w->l2_bytes.load(std::memory_order_relaxed);
    t.ring_full += w->ring_full.load(std::memory_order_relaxed);
  }
  return t;
}

void Sender::loop(Worker& w) {
  // wait for the absolute start time (CLOCK_REALTIME), then pace on CLOCK_MONOTONIC
  while (!stop_ && real_ns() < t0_ns_) {
    const std::int64_t left = t0_ns_ - real_ns();
    timespec ts{0, static_cast<long>(std::min<std::int64_t>(left, 1'000'000))};
    ::nanosleep(&ts, nullptr);
  }
  const std::int64_t mono0 = mono_ns(), real0 = real_ns();
  const std::int64_t mono_end = mono0 + (t_end_ns_ - real0);
  const bool by_pps = cfg_.rate_pps > 0;
  const double full = (by_pps ? cfg_.rate_pps : cfg_.rate_bps_l1) * w.share;   // tokens per second
  const double max_frame_tokens = by_pps ? 1.0 : (kMaxFrame + kL1Extra) * 8.0;
  const double burst = kBatch * max_frame_tokens;
  double tokens = 0;
  std::int64_t last = mono0, next_tick = mono0;
  int pending_size = 0;                                       // size of the frame waiting for tokens
  while (!stop_) {
    const std::int64_t now = mono_ns();
    if (now >= mono_end) break;
    const double t = (now - mono0) / 1e9;
    tokens = std::min(burst, tokens + full * cfg_.shape.factor(t) * (now - last) / 1e9);
    last = now;
    int batch = 0;
    while (batch < kBatch) {
      auto* hdr = reinterpret_cast<tpacket2_hdr*>(w.ring + static_cast<std::size_t>(w.slot) * kTxFrameSize);
      if (hdr->tp_status != TP_STATUS_AVAILABLE) {
        if (hdr->tp_status == TP_STATUS_WRONG_FORMAT) throw std::runtime_error("TX ring: wrong frame format");
        w.ring_full.fetch_add(1, std::memory_order_relaxed);
        break;
      }
      std::uint8_t* data = reinterpret_cast<std::uint8_t*>(hdr) + TPACKET2_HDRLEN - sizeof(sockaddr_ll);
      if (pending_size == 0) {
        // build into the slot directly; its size decides the tokens it needs
        const auto tx_us = static_cast<std::uint32_t>(real_ns() / 1000);
        pending_size = w.fb->next(data, tx_us);
      }
      const double need = by_pps ? 1.0 : (pending_size + kL1Extra) * 8.0;
      if (tokens < need) break;   // the built frame stays in its (unreleased) slot until there are tokens
      tokens -= need;
      hdr->tp_len = static_cast<unsigned>(pending_size - kFcs);
      __atomic_store_n(&hdr->tp_status, TP_STATUS_SEND_REQUEST, __ATOMIC_RELEASE);
      w.frames.fetch_add(1, std::memory_order_relaxed);
      w.l2_bytes.fetch_add(static_cast<std::uint64_t>(pending_size), std::memory_order_relaxed);
      pending_size = 0;
      w.slot = (w.slot + 1) % kTxFrames;
      ++batch;
    }
    if (batch && ::send(w.fd, nullptr, 0, MSG_DONTWAIT) < 0 && errno != EAGAIN && errno != ENOBUFS)
      throw std::runtime_error(std::string("TX send: ") + std::strerror(errno));
    next_tick += kTickNs;
    if (next_tick < now) next_tick = now + kTickNs;           // late: don't try to catch up beyond the burst
    timespec ts{static_cast<time_t>(next_tick / 1'000'000'000), static_cast<long>(next_tick % 1'000'000'000)};
    ::clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, nullptr);
  }
  // flush what is queued
  ::send(w.fd, nullptr, 0, 0);
}

nlohmann::json Sender::result() const {
  const Totals t = totals();
  const double dur = std::max(1e-9, (std::min(real_ns(), t_end_ns_) - t0_ns_) / 1e9);
  const double l1 = static_cast<double>(t.l2_bytes + t.frames * kL1Extra) * 8;
  return {{"iface", cfg_.iface},
          {"node", cfg_.spec.node},
          {"t_start_ns", t0_ns_},
          {"duration_s", dur},
          {"frames", t.frames},
          {"l2_bytes", t.l2_bytes},
          {"l2_mbps", static_cast<double>(t.l2_bytes) * 8 / dur / 1e6},
          {"l1_mbps", l1 / dur / 1e6},
          {"pps", static_cast<double>(t.frames) / dur},
          {"ring_full", t.ring_full},
          {"threads", workers_.size()},
          {"flows", cfg_.spec.flows},
          {"dst_mac", format_mac(cfg_.spec.dst_mac)}};
}

// ================================================================== sink
struct Sink::Worker {
  int fd = -1;
  std::uint8_t* ring = nullptr;
  std::size_t ring_len = 0;
  unsigned blocks = 0, block_size = 0, cur = 0;
  int core = -1;
  std::atomic<std::uint64_t> frames{0}, l2_bytes{0};
  // owned by the worker thread until join()
  SeqTracker seq;
  LatencyHist lat;
  std::uint64_t lost = 0, late = 0, foreign = 0, ring_drops = 0;
  std::map<int, std::pair<std::uint64_t, std::uint64_t>> per_node;      // node -> frames, l2 bytes
  std::unordered_map<std::uint32_t, std::vector<std::uint32_t>> bins;   // (node<<16|group) -> frames per bin
  ~Worker() {
    if (ring) ::munmap(ring, ring_len);
    if (fd >= 0) ::close(fd);
  }
};

Sink::Sink(RxConfig cfg) : cfg_(std::move(cfg)) {
  if (cfg_.threads < 1 || cfg_.threads > 8) throw std::invalid_argument("sink threads must be 1-8");
  if (cfg_.bin_ms < 10) throw std::invalid_argument("bin must be >= 10 ms");
  const IfInfo info = iface_info(cfg_.iface);
  auto prog = bpf_program(cfg_.dst);
  sock_fprog fprog{static_cast<unsigned short>(prog.size()), prog.data()};
  const int fanout_id = (::getpid() ^ static_cast<int>(real_ns() & 0xffff)) & 0xffff;
  for (int i = 0; i < cfg_.threads; ++i) {
    auto w = std::make_unique<Worker>();
    w->core = cfg_.cores.empty() ? -1 : cfg_.cores[static_cast<std::size_t>(i) % cfg_.cores.size()];
    w->fd = ::socket(AF_PACKET, SOCK_RAW, htons(ETH_P_IP));
    if (w->fd < 0) fail("packet socket (needs CAP_NET_RAW)");
    if (::setsockopt(w->fd, SOL_SOCKET, SO_ATTACH_FILTER, &fprog, sizeof fprog) < 0) fail("SO_ATTACH_FILTER");
    int v = TPACKET_V3;
    if (::setsockopt(w->fd, SOL_PACKET, PACKET_VERSION, &v, sizeof v) < 0) fail("PACKET_VERSION");
    tpacket_req3 req{};
    req.tp_block_size = 1u << 20;
    req.tp_block_nr = 32;
    req.tp_frame_size = 2048;
    req.tp_frame_nr = req.tp_block_size * req.tp_block_nr / req.tp_frame_size;
    req.tp_retire_blk_tov = 10;                    // ms: hand over partly filled blocks quickly
    if (::setsockopt(w->fd, SOL_PACKET, PACKET_RX_RING, &req, sizeof req) < 0) fail("PACKET_RX_RING");
    w->blocks = req.tp_block_nr;
    w->block_size = req.tp_block_size;
    w->ring_len = std::size_t{req.tp_block_size} * req.tp_block_nr;
    void* m = ::mmap(nullptr, w->ring_len, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_LOCKED, w->fd, 0);
    if (m == MAP_FAILED) m = ::mmap(nullptr, w->ring_len, PROT_READ | PROT_WRITE, MAP_SHARED, w->fd, 0);
    if (m == MAP_FAILED) fail("mmap RX ring");
    w->ring = static_cast<std::uint8_t*>(m);
    sockaddr_ll sa{};
    sa.sll_family = AF_PACKET;
    sa.sll_protocol = htons(ETH_P_IP);
    sa.sll_ifindex = info.index;
    if (::bind(w->fd, reinterpret_cast<sockaddr*>(&sa), sizeof sa) < 0) fail("bind " + cfg_.iface);
    if (cfg_.threads > 1) {
      int fo = fanout_id | (PACKET_FANOUT_HASH << 16);
      if (::setsockopt(w->fd, SOL_PACKET, PACKET_FANOUT, &fo, sizeof fo) < 0) fail("PACKET_FANOUT");
    }
    workers_.push_back(std::move(w));
  }
}

Sink::~Sink() {
  stop();
  join();
}

void Sink::start() {
  t0_ns_ = real_ns();
  for (auto& w : workers_) {
    threads_.emplace_back([this, wp = w.get()] { loop(*wp); });
    pin(threads_.back(), w->core);
  }
}

void Sink::stop() { stop_ = true; }
void Sink::join() {
  for (auto& t : threads_)
    if (t.joinable()) t.join();
  if (!t1_ns_ && !threads_.empty()) t1_ns_ = real_ns();
}

Sink::Totals Sink::totals() const {
  Totals t;
  for (const auto& w : workers_) {
    t.frames += w->frames.load(std::memory_order_relaxed);
    t.l2_bytes += w->l2_bytes.load(std::memory_order_relaxed);
  }
  return t;
}

void Sink::loop(Worker& w) {
  const std::int64_t bin_ns = std::int64_t{cfg_.bin_ms} * 1'000'000;
  pollfd pfd{w.fd, POLLIN | POLLERR, 0};
  while (!stop_) {
    auto* bd = reinterpret_cast<tpacket_block_desc*>(w.ring + std::size_t{w.cur} * w.block_size);
    if (!(__atomic_load_n(&bd->hdr.bh1.block_status, __ATOMIC_ACQUIRE) & TP_STATUS_USER)) {
      ::poll(&pfd, 1, 100);
      continue;
    }
    const unsigned n = bd->hdr.bh1.num_pkts;
    auto* h = reinterpret_cast<tpacket3_hdr*>(reinterpret_cast<std::uint8_t*>(bd) + bd->hdr.bh1.offset_to_first_pkt);
    std::uint64_t f_add = 0, b_add = 0;
    for (unsigned i = 0; i < n; ++i) {
      const auto* sll = reinterpret_cast<const sockaddr_ll*>(reinterpret_cast<std::uint8_t*>(h) +
                                                            TPACKET_ALIGN(sizeof(tpacket3_hdr)));
      const std::uint8_t* data = reinterpret_cast<std::uint8_t*>(h) + h->tp_mac;
      if (sll->sll_pkttype != PACKET_OUTGOING) {
        Marker m;
        if (decode(data, h->tp_snaplen, m)) {
          const std::uint64_t wire = std::uint64_t{h->tp_len} + kFcs;
          ++f_add;
          b_add += wire;
          auto& pn = w.per_node[m.node];
          pn.first++;
          pn.second += wire;
          w.seq.on(m.node, m.flow, m.seq, w.lost, w.late);
          const std::int64_t rx_ns = std::int64_t{h->tp_sec} * 1'000'000'000 + h->tp_nsec;
          // tx_us holds the low 32 bits of the sender's µs clock
          const auto rx_us32 = static_cast<std::uint32_t>(rx_ns / 1000);
          w.lat.add(static_cast<std::int32_t>(rx_us32 - m.tx_us));
          const std::int64_t bi = (rx_ns - t0_ns_) / bin_ns;
          if (bi >= 0 && bi < 10'000'000) {
            auto& v = w.bins[(static_cast<std::uint32_t>(m.node) << 16) | static_cast<std::uint32_t>(m.group)];
            if (v.size() <= static_cast<std::size_t>(bi)) v.resize(static_cast<std::size_t>(bi) + 1, 0);
            ++v[static_cast<std::size_t>(bi)];
          }
        } else {
          ++w.foreign;
        }
      }
      h = reinterpret_cast<tpacket3_hdr*>(reinterpret_cast<std::uint8_t*>(h) + h->tp_next_offset);
    }
    w.frames.fetch_add(f_add, std::memory_order_relaxed);
    w.l2_bytes.fetch_add(b_add, std::memory_order_relaxed);
    __atomic_store_n(&bd->hdr.bh1.block_status, TP_STATUS_KERNEL, __ATOMIC_RELEASE);
    w.cur = (w.cur + 1) % w.blocks;
  }
  tpacket_stats_v3 st{};
  socklen_t sl = sizeof st;
  if (::getsockopt(w.fd, SOL_PACKET, PACKET_STATISTICS, &st, &sl) == 0) w.ring_drops += st.tp_drops;
}

nlohmann::json Sink::result() const {
  const double dur = std::max(1e-9, ((t1_ns_ ? t1_ns_ : real_ns()) - t0_ns_) / 1e9);
  std::uint64_t frames = 0, bytes = 0, lost = 0, late = 0, foreign = 0, drops = 0;
  LatencyHist lat;
  std::map<int, std::pair<std::uint64_t, std::uint64_t>> per_node;
  std::map<std::uint32_t, std::vector<std::uint32_t>> bins;
  std::map<int, std::uint64_t> expected;
  for (const auto& w : workers_) {
    frames += w->frames;
    bytes += w->l2_bytes;
    lost += w->lost;
    late += w->late;
    foreign += w->foreign;
    drops += w->ring_drops;
    lat.merge(w->lat);
    for (const auto& [n, v] : w->per_node) {
      per_node[n].first += v.first;
      per_node[n].second += v.second;
      expected[n] += w->seq.expected(n);   // flows hash to one worker, so per-worker sums add up
    }
    for (const auto& [k, v] : w->bins) {
      auto& d = bins[k];
      if (d.size() < v.size()) d.resize(v.size(), 0);
      for (std::size_t i = 0; i < v.size(); ++i) d[i] += v[i];
    }
  }
  nlohmann::json nodes = nlohmann::json::object();
  for (const auto& [n, v] : per_node)
    nodes[std::to_string(n)] = {{"frames", v.first}, {"l2_bytes", v.second}, {"expected", expected[n]},
                                {"lost", expected[n] > v.first ? expected[n] - v.first : 0}};
  nlohmann::json jb = nlohmann::json::object();
  for (const auto& [k, v] : bins) jb[std::to_string(k >> 16) + "." + std::to_string(k & 0xffff)] = v;
  const double l1 = static_cast<double>(bytes + frames * kL1Extra) * 8;
  return {{"iface", cfg_.iface},
          {"t_start_ns", t0_ns_},
          {"duration_s", dur},
          {"frames", frames},
          {"l2_bytes", bytes},
          {"l2_mbps", static_cast<double>(bytes) * 8 / dur / 1e6},
          {"l1_mbps", l1 / dur / 1e6},
          {"gap_lost", lost},
          {"reordered", late},
          {"foreign", foreign},
          {"ring_drops", drops},
          {"per_node", nodes},
          {"latency_us", {{"p50", lat.quantile(0.5)}, {"p90", lat.quantile(0.9)}, {"p99", lat.quantile(0.99)},
                          {"max", lat.max()}, {"negative", lat.negative()}, {"n", lat.count()}}},
          {"bin_ms", cfg_.bin_ms},
          {"bins", jb}};
}

}  // namespace tgen::dp
