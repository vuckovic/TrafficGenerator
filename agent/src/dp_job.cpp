// SPDX-License-Identifier: MIT
// Traffic jobs for the agent service (P6c) and the helpers shared with the traffic CLI.
#include "tgen/dp_job.hpp"

#include <arpa/inet.h>
#include <unistd.h>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <sstream>
#include <stdexcept>

namespace tgen::dp {

using nlohmann::json;

namespace {

std::int64_t wall_ns() {
  timespec ts{};
  ::clock_gettime(CLOCK_REALTIME, &ts);
  return static_cast<std::int64_t>(ts.tv_sec) * 1'000'000'000 + ts.tv_nsec;
}

std::vector<std::pair<std::uint64_t, std::uint64_t>> read_stat() {
  std::vector<std::pair<std::uint64_t, std::uint64_t>> v;
  std::ifstream f("/proc/stat");
  std::string line;
  while (std::getline(f, line) && line.rfind("cpu", 0) == 0) {
    std::istringstream ss(line);
    std::string name;
    ss >> name;
    std::uint64_t x, tot = 0, idle = 0;
    for (int i = 0; ss >> x; ++i) {
      tot += x;
      if (i == 3 || i == 4) idle += x;
    }
    v.emplace_back(tot, idle);
  }
  return v;
}

const std::vector<Cidr>& forbidden() {
  static const std::vector<Cidr> f = {parse_cidr("192.168.100.0/24"), parse_cidr("10.100.0.0/24")};
  return f;
}

std::vector<Cidr> cidrs(const json& v) {
  if (v.is_string()) return parse_cidr_list(v.get<std::string>());
  std::vector<Cidr> out;
  for (const auto& x : v) out.push_back(parse_cidr(x.get<std::string>()));
  return out;
}

std::vector<int> ints(const json& v) {
  if (v.is_string()) return parse_int_list(v.get<std::string>());
  return v.get<std::vector<int>>();
}

void range(const char* what, double v, double lo, double hi) {
  if (!(v >= lo && v <= hi))
    throw std::invalid_argument(std::string(what) + " must be " + std::to_string(static_cast<long long>(lo)) + "-" +
                                std::to_string(static_cast<long long>(hi)));
}

}  // namespace

// ---- helpers
std::pair<double, double> CpuSampler::sample() {
  auto cur = read_stat();
  std::pair<double, double> r{0, 0};
  cores.clear();
  if (prev.size() == cur.size() && !cur.empty()) {
    auto pct = [&](std::size_t i) {
      const double dt = static_cast<double>(cur[i].first - prev[i].first);
      return dt > 0 ? 100.0 * (1.0 - static_cast<double>(cur[i].second - prev[i].second) / dt) : 0.0;
    };
    r.first = pct(0);
    for (std::size_t i = 1; i < cur.size(); ++i) {
      cores.push_back(pct(i));
      r.second = std::max(r.second, cores.back());
    }
  }
  prev = std::move(cur);
  return r;
}

RxPath RxPath::read(const std::string& iface) {
  RxPath r;
  for (const char* k : {"rx_packets", "rx_dropped", "rx_missed_errors", "rx_fifo_errors", "rx_over_errors", "rx_errors",
                        "rx_crc_errors", "rx_frame_errors"}) {
    std::ifstream f("/sys/class/net/" + iface + "/statistics/" + k);
    std::uint64_t v = 0;
    if (f >> v) r.nic[k] = v;
  }
  std::ifstream f("/proc/net/softnet_stat");
  std::string line;
  while (std::getline(f, line)) {
    std::istringstream ss(line);
    std::string a, b, c;
    ss >> a >> b >> c;
    try {
      r.softnet.push_back({std::stoull(a, nullptr, 16), std::stoull(b, nullptr, 16), std::stoull(c, nullptr, 16)});
    } catch (const std::exception&) {
    }
  }
  return r;
}

json RxPath::delta(const RxPath& before) const {
  json n = json::object(), sn = json::array();
  for (const auto& [k, v] : nic) {
    const auto it = before.nic.find(k);
    n[k] = it == before.nic.end() ? v : v - it->second;
  }
  for (std::size_t i = 0; i < softnet.size() && i < before.softnet.size(); ++i)
    sn.push_back({{"cpu", i}, {"processed", softnet[i][0] - before.softnet[i][0]},
                  {"dropped", softnet[i][1] - before.softnet[i][1]},
                  {"time_squeeze", softnet[i][2] - before.softnet[i][2]}});
  return {{"nic", n}, {"softnet", sn}};
}

double p95(std::vector<double> v) {
  if (v.empty()) return 0;
  std::sort(v.begin(), v.end());
  return v[std::min(v.size() - 1, static_cast<std::size_t>(0.95 * static_cast<double>(v.size())))];
}

int node_from_hostname() {
  char h[256] = {0};
  ::gethostname(h, sizeof h - 1);
  std::string s(h), digits;
  for (auto it = s.rbegin(); it != s.rend() && std::isdigit(static_cast<unsigned char>(*it)); ++it) digits.insert(0, 1, *it);
  return digits.empty() ? 1 : std::stoi(digits) % 256;
}

void check_subnets(const std::vector<Cidr>& v, const char* what) {
  for (const auto& c : v) {
    for (const auto& f : forbidden())
      if (c.overlaps(f))
        throw std::invalid_argument(std::string(what) + " subnets must not overlap the lab subnets "
                                    "192.168.100.0/24 and 10.100.0.0/24 (spec §10.1)");
    if ((c.net >> 28) >= 0xe) throw std::invalid_argument(std::string(what) + ": no multicast or reserved space");
  }
}

std::uint8_t parse_flags(const std::string& s) {
  if (s == "ack") return 0x18;
  if (s == "syn") return 0x02;
  if (s == "synack") return 0x12;
  if (s == "rst") return 0x04;
  if (s == "fin") return 0x11;
  return static_cast<std::uint8_t>(std::stoul(s, nullptr, 0));
}

void parse_size(const std::string& size, TrafficSpec& spec) {
  if (size == "imix") {
    spec.size_mode = SizeMode::Imix;
  } else if (size.find('-') != std::string::npos) {
    spec.size_mode = SizeMode::Range;
    if (std::sscanf(size.c_str(), "%d-%d", &spec.size_lo, &spec.size_hi) != 2) throw std::invalid_argument("size LO-HI");
    range("size", spec.size_lo, kMinFrame, kMaxFrame);
    range("size", spec.size_hi, spec.size_lo, kMaxFrame);
  } else {
    spec.size_mode = SizeMode::Fixed;
    spec.size_lo = std::stoi(size);
    range("size", spec.size_lo, kMinFrame, kMaxFrame);
  }
}

void parse_shape(const std::string& s, ShapeSpec& shape) {
  if (s == "constant") {
    shape.shape = Shape::Constant;
  } else if (s.rfind("onoff:", 0) == 0) {
    shape.shape = Shape::OnOff;
    if (std::sscanf(s.c_str() + 6, "%d/%d", &shape.on_ms, &shape.off_ms) != 2) throw std::invalid_argument("shape onoff:ON/OFF");
    range("on/off time", shape.on_ms, 1, 600000);
    range("on/off time", shape.off_ms, 1, 600000);
  } else if (s.rfind("ramp:", 0) == 0) {
    shape.shape = Shape::Ramp;
    double f, t, d;
    if (std::sscanf(s.c_str() + 5, "%lf%%-%lf%%/%lf", &f, &t, &d) != 3 && std::sscanf(s.c_str() + 5, "%lf-%lf/%lf", &f, &t, &d) != 3)
      throw std::invalid_argument("shape ramp:FROM%-TO%/SECONDS");
    range("ramp %", f, 0, 100);
    range("ramp %", t, 0, 100);
    range("ramp time", d, 1, 86400);
    shape.ramp_from = f / 100;
    shape.ramp_to = t / 100;
    shape.ramp_s = d;
  } else {
    throw std::invalid_argument("unknown shape " + s);
  }
}

// ---- job description
JobSpec job_from_json(const json& j, const std::string& default_iface, int node) {
  JobSpec s;
  s.run_id = j.value("run_id", "");
  s.role = j.at("role").get<std::string>();
  if (s.role != "send" && s.role != "sink") throw std::invalid_argument("role must be send or sink");
  s.iface = j.value("iface", default_iface);
  if (s.iface.empty()) throw std::invalid_argument("no traffic interface");
  s.duration_s = j.value("duration_s", 60.0);
  range("duration_s", s.duration_s, 1, 86400);
  s.controller_timeout_s = j.value("controller_timeout_s", 10.0);
  range("controller_timeout_s", s.controller_timeout_s, 2, 600);
  const int ncpu = static_cast<int>(std::max(1L, ::sysconf(_SC_NPROCESSORS_ONLN)));

  if (s.role == "send") {
    const json t = j.value("send", json::object());
    auto& c = s.tx;
    auto& p = c.spec;
    c.iface = s.iface;
    c.duration_s = s.duration_s;
    p.node = j.value("node", node);
    range("node", p.node, 0, 255);
    c.rate_bps_l1 = t.value("rate_l1_bps", 0.0);
    c.rate_pps = t.value("rate_pps", 0.0);
    if ((c.rate_bps_l1 > 0) == (c.rate_pps > 0)) throw std::invalid_argument("give exactly one of rate_l1_bps and rate_pps");
    s.reserve_mbps = t.value("reserve_mbps", 20.0);
    range("reserve_mbps", s.reserve_mbps, 0, 1000);
    if (t.contains("dst_mac")) {
      p.dst_mac = parse_mac(t["dst_mac"].get<std::string>());
      s.have_dst_mac = true;
    } else {
      s.next_hop = t.at("next_hop").get<std::string>();
      in_addr a{};
      if (::inet_pton(AF_INET, s.next_hop.c_str(), &a) != 1) throw std::invalid_argument("bad next_hop " + s.next_hop);
    }
    p.src = cidrs(t.value("src", json("198.18.0.0/16")));
    p.dst = cidrs(t.value("dst", json("198.19.0.0/16")));
    if (p.src.empty() || p.dst.empty()) throw std::invalid_argument("src and dst need at least one subnet");
    if (t.contains("dst_group")) {   // P6d: scenario prefixes, each with its group (receiving router)
      for (const auto& g : t["dst_group"]) {
        const int v = g.get<int>();
        range("dst_group", v, 0, 65535);
        p.dst_group.push_back(static_cast<std::uint16_t>(v));
      }
      if (p.dst_group.size() != p.dst.size()) throw std::invalid_argument("dst_group needs one group per dst prefix");
      if (p.dst.size() > 65535) throw std::invalid_argument("at most 65535 destination prefixes");
    } else if (p.dst.size() > 64) {
      throw std::invalid_argument("at most 64 destination subnets");
    }
    check_subnets(p.src, "source");
    check_subnets(p.dst, "destination");
    p.random_addr = t.value("addr", "random") != "seq";
    if (t.contains("mix")) {
      const auto m = t["mix"].get<std::vector<int>>();
      if (m.size() != 3 || m[0] < 0 || m[1] < 0 || m[2] < 0 || m[0] + m[1] + m[2] != 100)
        throw std::invalid_argument("mix is [TCP, UDP, ICMP] % adding up to 100");
      p.pct_tcp = m[0];
      p.pct_udp = m[1];
      p.pct_icmp = m[2];
    }
    p.tcp_flags = parse_flags(t.value("tcp_flags", "ack"));
    if (t.contains("sport")) {
      const std::string sp = t["sport"].get<std::string>();
      if (std::sscanf(sp.c_str(), "%d-%d", &p.sport_lo, &p.sport_hi) != 2) throw std::invalid_argument("sport LO-HI");
    }
    range("sport", p.sport_lo, 0, 65535);
    range("sport", p.sport_hi, p.sport_lo, 65535);
    if (t.contains("dports")) p.dports = ints(t["dports"]);
    if (p.dports.empty() || p.dports.size() > 64) throw std::invalid_argument("dports: 1-64 ports");
    for (int d : p.dports) range("dport", d, 0, 65535);
    parse_size(t.value("size", json("imix")).is_number() ? std::to_string(t["size"].get<int>()) : t.value("size", "imix"), p);
    p.flows = t.value("flows", 10000);
    range("flows", p.flows, 1, 1000000);
    p.dscp = t.value("dscp", 0);
    range("dscp", p.dscp, 0, 63);
    p.ttl = t.value("ttl", 64);
    range("ttl", p.ttl, 1, 255);
    const std::string pl = t.value("payload", "zeros");
    p.payload = pl == "random" ? Payload::Random : pl == "inc" ? Payload::Incrementing : Payload::Zeros;
    p.marker = t.value("marker", true);
    p.seed = t.value("seed", std::uint64_t{1});
    const std::string mode = t.value("mode", "ip");
    if (mode == "bgp") {                           // P6e: BGP stateless (spec §8, T16)
      const json b = t.value("bgp", json::object());
      auto& g = p.bgp;
      g.on = true;
      if (b.contains("mix")) {
        const auto m = b["mix"].get<std::vector<int>>();
        if (m.size() != 5 || *std::min_element(m.begin(), m.end()) < 0 || m[0] + m[1] + m[2] + m[3] + m[4] != 100)
          throw std::invalid_argument("bgp.mix is [announce, withdraw, keepalive, open, notification] % adding up to 100");
        g.pct_announce = m[0]; g.pct_withdraw = m[1]; g.pct_keepalive = m[2]; g.pct_open = m[3]; g.pct_notification = m[4];
      }
      g.per_update = b.value("per_update", 10);
      range("bgp.per_update", g.per_update, 1, 300);
      if (b.contains("pool")) g.pool = parse_cidr(b["pool"].get<std::string>());
      if (g.pool.len > 24) throw std::invalid_argument("bgp.pool must be /24 or larger");
    } else if (mode != "ip") {
      throw std::invalid_argument("mode is ip or bgp");
    }
    c.shape.ramp_up_s = t.value("ramp_up_s", 5.0);
    range("ramp_up_s", c.shape.ramp_up_s, 0, 600);
    parse_shape(t.value("shape", "constant"), c.shape);
    if (t.contains("cores")) {
      c.cores = t["cores"].get<std::vector<int>>();
    } else {
      const int n = std::min(t.value("threads", 1), ncpu);
      for (int i = 0; i < n; ++i) c.cores.push_back(ncpu - 1 - i);
    }
    if (c.cores.empty() || c.cores.size() > 8) throw std::invalid_argument("1-8 TX threads");
    for (int x : c.cores) range("core", x, 0, ncpu - 1);
  } else {
    const json t = j.value("sink", json::object());
    auto& c = s.rx;
    c.iface = s.iface;
    const json d = t.value("dst", json("198.19.0.0/16"));
    c.dst = d.is_string() && d.get<std::string>() == "any" ? std::vector<Cidr>{} : cidrs(d);
    c.threads = t.value("threads", 3);
    if (t.contains("cores")) c.cores = t["cores"].get<std::vector<int>>();
    for (int x : c.cores) range("core", x, 0, ncpu - 1);
    c.bin_ms = t.value("bin_ms", 100);
    range("bin_ms", c.bin_ms, 10, 10000);
  }
  return s;
}

// ---- job
TrafficJob::TrafficJob(JobSpec spec) : spec_(std::move(spec)) {
  if (spec_.role == "send") {
    auto& c = spec_.tx;
    const IfInfo info = iface_info(c.iface);
    if (!spec_.have_dst_mac) {
      in_addr a{};
      ::inet_pton(AF_INET, spec_.next_hop.c_str(), &a);
      if (!resolve_mac(c.iface, ntohl(a.s_addr), c.spec.dst_mac))
        throw std::runtime_error("next hop " + spec_.next_hop + " did not resolve on " + c.iface + " (no ARP answer)");
    }
    if (c.rate_bps_l1 > 0 && info.speed_mbps > 0 && c.rate_bps_l1 > (info.speed_mbps - spec_.reserve_mbps) * 1e6)
      throw std::invalid_argument("rate above this node's cap: link " + std::to_string(info.speed_mbps) + " Mbit/s minus the " +
                                  std::to_string(static_cast<int>(spec_.reserve_mbps)) + " Mbit/s reserve");
    tx_ = std::make_unique<Sender>(c);
  } else {
    rx_ = std::make_unique<Sink>(spec_.rx);
  }
}

TrafficJob::~TrafficJob() {
  stop();
  if (mon_.joinable()) mon_.join();
}

void TrafficJob::start(std::int64_t at_ns) {
  std::lock_guard lk(m_);
  if (started_) throw std::logic_error("already started");
  started_ = true;
  at_ns_ = at_ns > 0 ? at_ns : wall_ns();
  if (tx_) tx_->start(at_ns_);
  mon_ = std::thread([this] { monitor(); });
}

void TrafficJob::stop() {
  {
    std::lock_guard lk(m_);
    stop_ = true;
  }
  if (tx_) tx_->stop();
  cv_.notify_all();
}

std::string TrafficJob::state() const {
  std::lock_guard lk(m_);
  return finished_ ? "finished" : started_ ? "running" : "loaded";
}

json TrafficJob::stats() const {
  std::lock_guard lk(m_);
  json s = last_;
  s["state"] = finished_ ? "finished" : started_ ? "running" : "loaded";
  s["role"] = spec_.role;
  s["run_id"] = spec_.run_id;
  if (!error_.empty()) s["error"] = error_;
  return s;
}

json TrafficJob::result() const {
  std::lock_guard lk(m_);
  if (!finished_) throw std::logic_error("job not finished");
  return result_;
}

void TrafficJob::monitor() {
  const bool send = tx_ != nullptr;
  CpuSampler cpu;
  std::vector<double> cpu_avg, cpu_core;
  std::vector<std::vector<double>> per_core;
  const RxPath rx0 = send ? RxPath{} : RxPath::read(spec_.iface);
  if (!send) rx_->start();
  // sink: listens until stopped, or the run's length plus a grace period (safety bound)
  const std::int64_t sink_end = at_ns_ + static_cast<std::int64_t>((spec_.duration_s + 60) * 1e9);
  std::uint64_t pf = 0, pb = 0;
  std::int64_t next = std::max(wall_ns(), at_ns_) + 1'000'000'000;
  cpu.sample();
  for (;;) {
    bool stopping;
    {
      std::unique_lock lk(m_);
      cv_.wait_for(lk, std::chrono::nanoseconds(std::max<std::int64_t>(0, next - wall_ns())), [&] { return stop_; });
      stopping = stop_;
    }
    if (stopping && !send) break;
    if (stopping) tx_->join();   // the sender threads end at once; take a last sample
    next += 1'000'000'000;
    std::uint64_t f, b, ring_full = 0;
    if (send) {
      const auto t = tx_->totals();
      f = t.frames;
      b = t.l2_bytes;
      ring_full = t.ring_full;
    } else {
      const auto t = rx_->totals();
      f = t.frames;
      b = t.l2_bytes;
    }
    const auto [avg, core] = cpu.sample();
    const double l2 = static_cast<double>(b - pb) * 8 / 1e6;
    const double l1 = l2 + static_cast<double>(f - pf) * kL1Extra * 8 / 1e6;
    const double pps = static_cast<double>(f - pf);
    const auto t_s = static_cast<int>(std::llround(static_cast<double>(wall_ns() - at_ns_) / 1e9));
    if (f > pf) {
      cpu_avg.push_back(avg);
      cpu_core.push_back(core);
      if (per_core.size() < cpu.cores.size()) per_core.resize(cpu.cores.size());
      for (std::size_t k = 0; k < cpu.cores.size(); ++k) per_core[k].push_back(cpu.cores[k]);
    }
    json pt = {{"t", t_s}, {"l2_mbps", l2}, {"l1_mbps", l1}, {"pps", pps}, {"cpu", avg}, {"cpu_core_max", core}};
    {
      std::lock_guard lk(m_);
      if (wall_ns() >= at_ns_) series_.push_back(pt);
      last_ = pt;
      last_["frames"] = f;
      last_["l2_bytes"] = b;
      if (send) last_["ring_full"] = ring_full;
    }
    pf = f;
    pb = b;
    if (send && (stopping || !tx_->running())) break;
    if (!send && wall_ns() > sink_end) break;
  }
  json r;
  if (send) {
    tx_->join();
    r = tx_->result();
    const std::string e = tx_->error();
    if (!e.empty()) r["error"] = e;
  } else {
    rx_->stop();
    rx_->join();
    r = rx_->result();
    r["rx_path"] = RxPath::read(spec_.iface).delta(rx0);
  }
  r["role"] = spec_.role;
  r["run_id"] = spec_.run_id;
  r["at_ms"] = at_ns_ / 1'000'000;
  r["cpu_p95"] = p95(cpu_avg);
  r["cpu_core_max_p95"] = p95(cpu_core);
  r["cpu_per_core_p95"] = json::array();
  for (const auto& v : per_core) r["cpu_per_core_p95"].push_back(p95(v));
  std::lock_guard lk(m_);
  r["series"] = series_;
  if (r.contains("error")) error_ = r["error"].get<std::string>();
  result_ = std::move(r);
  finished_ = true;
}

}  // namespace tgen::dp
