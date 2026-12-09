// SPDX-License-Identifier: MIT
// "tgen-agent traffic ..." : test CLI for the data plane (P6a/P6b, doc 11).
//   traffic send    paced crafted traffic to a next hop
//   traffic sink    count marked traffic (loss, reordering, latency, 100 ms bins)
//   traffic compare join a sink result with the senders' results: loss per node
#include <arpa/inet.h>
#include <unistd.h>

#include <algorithm>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <array>
#include <map>
#include <sstream>
#include <thread>

#include "tgen/dataplane.hpp"

namespace tgen::dp {

namespace {

volatile std::sig_atomic_t g_stop = 0;
extern "C" void on_stop(int) { g_stop = 1; }

// node CPU from /proc/stat: average over all cores and the busiest core
struct CpuSampler {
  std::vector<std::pair<std::uint64_t, std::uint64_t>> prev;   // [0] = all, then per core: total, idle
  static std::vector<std::pair<std::uint64_t, std::uint64_t>> read() {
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
  std::vector<double> cores;                                    // per core % of the last sample
  // returns {node average %, busiest core %}
  std::pair<double, double> sample() {
    auto cur = read();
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
};

// receive-path counters: the NIC's statistics and the kernel's per-CPU softnet counters,
// so a loss can be placed (NIC ring, backlog queue, or our RX ring)
struct RxPath {
  std::map<std::string, std::uint64_t> nic;
  std::vector<std::array<std::uint64_t, 3>> softnet;            // per CPU: processed, dropped, time_squeeze
  static RxPath read(const std::string& iface) {
    RxPath r;
    for (const char* k : {"rx_packets", "rx_dropped", "rx_missed_errors", "rx_fifo_errors", "rx_over_errors",
                          "rx_errors", "rx_crc_errors", "rx_frame_errors"}) {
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
      r.softnet.push_back({std::stoull(a, nullptr, 16), std::stoull(b, nullptr, 16), std::stoull(c, nullptr, 16)});
    }
    return r;
  }
  nlohmann::json delta(const RxPath& before) const {
    nlohmann::json n = nlohmann::json::object(), sn = nlohmann::json::array();
    for (const auto& [k, v] : nic) {
      const auto it = before.nic.find(k);
      n[k] = it == before.nic.end() ? v : v - it->second;
    }
    for (std::size_t i = 0; i < softnet.size() && i < before.softnet.size(); ++i)
      sn.push_back({{"cpu", i}, {"processed", softnet[i][0] - before.softnet[i][0]},
                    {"dropped", softnet[i][1] - before.softnet[i][1]}, {"time_squeeze", softnet[i][2] - before.softnet[i][2]}});
    return {{"nic", n}, {"softnet", sn}};
  }
};

double p95(std::vector<double> v) {
  if (v.empty()) return 0;
  std::sort(v.begin(), v.end());
  return v[std::min(v.size() - 1, static_cast<std::size_t>(0.95 * static_cast<double>(v.size())))];
}

int node_from_hostname() {
  char h[256] = {0};
  ::gethostname(h, sizeof h - 1);
  std::string s(h);
  std::string digits;
  for (auto it = s.rbegin(); it != s.rend() && std::isdigit(static_cast<unsigned char>(*it)); ++it) digits.insert(0, 1, *it);
  return digits.empty() ? 1 : std::stoi(digits) % 256;
}

void usage() {
  std::fprintf(stderr,
      "usage:\n"
      "  tgen-agent traffic send --iface IF (--next-hop IP | --dst-mac MAC) (--rate 190M | --kpps N)\n"
      "        [--duration 60] [--ramp-up 5] [--size imix|N|LO-HI] [--mix TCP/UDP/ICMP=60/35/5]\n"
      "        [--src 198.18.0.0/16] [--dst 198.19.0.0/16] [--flows 10000] [--addr random|seq]\n"
      "        [--flags ack|syn|synack|rst|fin|0xNN] [--sport 1024-65535] [--dports 80,443,53]\n"
      "        [--dscp 0] [--ttl 64] [--payload zeros|random|inc] [--no-marker]\n"
      "        [--shape constant|onoff:ON_MS/OFF_MS|ramp:FROM%%-TO%%/SECONDS] [--node N] [--cores 3]\n"
      "        [--at EPOCH_MS] [--reserve 20] [--seed 1] [--json OUT] [--quiet]\n"
      "  tgen-agent traffic sink --iface IF [--dst 198.19.0.0/16|any] [--threads 3] [--cores 1,2,3]\n"
      "        [--duration 0 (= until Ctrl-C)] [--bin-ms 100] [--json OUT] [--quiet]\n"
      "  tgen-agent traffic compare SINK.json SENDER.json...\n");
}

const std::vector<Cidr> kForbidden = {parse_cidr("192.168.100.0/24"), parse_cidr("10.100.0.0/24")};

void check_subnets(const std::vector<Cidr>& v, const char* what) {
  for (const auto& c : v) {
    for (const auto& f : kForbidden)
      if (c.overlaps(f)) throw std::invalid_argument(std::string(what) + " subnets must not overlap the lab subnets "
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

void write_json(const std::string& path, const nlohmann::json& j) {
  if (path.empty()) return;
  std::ofstream o(path);
  o << j.dump() << "\n";
  if (!o) throw std::runtime_error("cannot write " + path);
}

int cmd_send(int argc, char** argv) {
  TxConfig c;
  c.spec.node = node_from_hostname();
  std::string next_hop, dst_mac, json_out, size = "imix";
  double rate = 0, kpps = 0, reserve_mbps = 20;
  std::int64_t at_ms = 0;
  int ncores = 1;
  std::string cores_list;
  bool quiet = false;
  c.spec.src = {parse_cidr("198.18.0.0/16")};
  c.spec.dst = {parse_cidr("198.19.0.0/16")};
  for (int i = 0; i < argc; ++i) {
    const std::string a = argv[i];
    auto val = [&]() -> std::string {
      if (i + 1 >= argc) throw std::invalid_argument(a + " needs a value");
      return argv[++i];
    };
    if (a == "--iface") c.iface = val();
    else if (a == "--next-hop") next_hop = val();
    else if (a == "--dst-mac") dst_mac = val();
    else if (a == "--rate") rate = parse_rate_bps(val());
    else if (a == "--kpps") kpps = std::stod(val());
    else if (a == "--duration") c.duration_s = std::stod(val());
    else if (a == "--ramp-up") c.shape.ramp_up_s = std::stod(val());
    else if (a == "--size") size = val();
    else if (a == "--mix") {
      int t, u, m;
      if (std::sscanf(val().c_str(), "%d/%d/%d", &t, &u, &m) != 3) throw std::invalid_argument("--mix TCP/UDP/ICMP");
      c.spec.pct_tcp = t; c.spec.pct_udp = u; c.spec.pct_icmp = m;
    }
    else if (a == "--src") c.spec.src = parse_cidr_list(val());
    else if (a == "--dst") c.spec.dst = parse_cidr_list(val());
    else if (a == "--flows") c.spec.flows = std::stoi(val());
    else if (a == "--addr") c.spec.random_addr = val() != "seq";
    else if (a == "--flags") c.spec.tcp_flags = parse_flags(val());
    else if (a == "--sport") {
      if (std::sscanf(val().c_str(), "%d-%d", &c.spec.sport_lo, &c.spec.sport_hi) != 2) throw std::invalid_argument("--sport LO-HI");
    }
    else if (a == "--dports") c.spec.dports = parse_int_list(val());
    else if (a == "--dscp") c.spec.dscp = std::stoi(val());
    else if (a == "--ttl") c.spec.ttl = std::stoi(val());
    else if (a == "--payload") {
      const std::string p = val();
      c.spec.payload = p == "random" ? Payload::Random : p == "inc" ? Payload::Incrementing : Payload::Zeros;
    }
    else if (a == "--no-marker") c.spec.marker = false;
    else if (a == "--shape") {
      const std::string s = val();
      if (s == "constant") c.shape.shape = Shape::Constant;
      else if (s.rfind("onoff:", 0) == 0) {
        c.shape.shape = Shape::OnOff;
        if (std::sscanf(s.c_str() + 6, "%d/%d", &c.shape.on_ms, &c.shape.off_ms) != 2) throw std::invalid_argument("--shape onoff:ON/OFF");
      } else if (s.rfind("ramp:", 0) == 0) {
        c.shape.shape = Shape::Ramp;
        double f, t, d;
        if (std::sscanf(s.c_str() + 5, "%lf%%-%lf%%/%lf", &f, &t, &d) != 3 && std::sscanf(s.c_str() + 5, "%lf-%lf/%lf", &f, &t, &d) != 3)
          throw std::invalid_argument("--shape ramp:FROM%-TO%/SECONDS");
        c.shape.ramp_from = f / 100; c.shape.ramp_to = t / 100; c.shape.ramp_s = d;
      } else throw std::invalid_argument("unknown --shape " + s);
    }
    else if (a == "--node") c.spec.node = std::stoi(val());
    else if (a == "--cores") cores_list = val();
    else if (a == "--at") at_ms = std::stoll(val());
    else if (a == "--reserve") reserve_mbps = std::stod(val());
    else if (a == "--seed") c.spec.seed = std::stoull(val());
    else if (a == "--json") json_out = val();
    else if (a == "--quiet") quiet = true;
    else throw std::invalid_argument("unknown option " + a);
  }
  if (c.iface.empty()) throw std::invalid_argument("--iface is required");
  if ((rate > 0) == (kpps > 0)) throw std::invalid_argument("give exactly one of --rate and --kpps");
  if (c.spec.node < 0 || c.spec.node > 255) throw std::invalid_argument("--node must be 0-255");
  check_subnets(c.spec.src, "source");
  check_subnets(c.spec.dst, "destination");
  // sizes
  if (size == "imix") c.spec.size_mode = SizeMode::Imix;
  else if (size.find('-') != std::string::npos) {
    c.spec.size_mode = SizeMode::Range;
    if (std::sscanf(size.c_str(), "%d-%d", &c.spec.size_lo, &c.spec.size_hi) != 2) throw std::invalid_argument("--size LO-HI");
  } else {
    c.spec.size_mode = SizeMode::Fixed;
    c.spec.size_lo = std::stoi(size);
  }
  // cores: a list, or a count taken from the highest cores
  const int ncpu = static_cast<int>(std::max(1L, ::sysconf(_SC_NPROCESSORS_ONLN)));
  if (!cores_list.empty() && cores_list.find(',') == std::string::npos && cores_list.size() <= 2) ncores = std::stoi(cores_list);
  else if (!cores_list.empty()) c.cores = parse_int_list(cores_list);
  if (c.cores.empty())
    for (int i = 0; i < std::min(ncores, ncpu); ++i) c.cores.push_back(ncpu - 1 - i);
  // next hop
  const IfInfo info = iface_info(c.iface);
  if (!dst_mac.empty()) c.spec.dst_mac = parse_mac(dst_mac);
  else if (!next_hop.empty()) {
    in_addr a{};
    if (::inet_pton(AF_INET, next_hop.c_str(), &a) != 1) throw std::invalid_argument("bad --next-hop");
    if (!resolve_mac(c.iface, ntohl(a.s_addr), c.spec.dst_mac))
      throw std::runtime_error("next hop " + next_hop + " did not resolve on " + c.iface + " (no ARP answer)");
  } else throw std::invalid_argument("give --next-hop or --dst-mac");
  // rate and the node's cap: link speed - reserve (spec §10.2)
  if (rate > 0) {
    c.rate_bps_l1 = rate;
    if (info.speed_mbps > 0 && rate > (info.speed_mbps - reserve_mbps) * 1e6)
      throw std::invalid_argument("rate above this node's cap: link " + std::to_string(info.speed_mbps) +
                                  " Mbit/s minus the " + std::to_string(static_cast<int>(reserve_mbps)) + " Mbit/s reserve");
  } else {
    c.rate_pps = kpps * 1000;
  }
  Sender s(c);
  std::signal(SIGINT, on_stop);
  std::signal(SIGTERM, on_stop);
  if (!quiet)
    std::fprintf(stderr, "send: node %d on %s -> %s, %s, %d flows, %zu thread(s) on core(s)", c.spec.node, c.iface.c_str(),
                 format_mac(c.spec.dst_mac).c_str(), rate > 0 ? (std::to_string(rate / 1e6) + " Mbit/s L1").c_str()
                                                             : (std::to_string(kpps) + " kpps").c_str(),
                 c.spec.flows, c.cores.size());
  if (!quiet) {
    for (int x : c.cores) std::fprintf(stderr, " %d", x);
    std::fprintf(stderr, "\n");
  }
  s.start(at_ms * 1'000'000);
  CpuSampler cpu;
  cpu.sample();
  std::vector<double> cpu_avg, cpu_core;
  nlohmann::json series = nlohmann::json::array();
  Sender::Totals prev{};
  int t = 0;
  while (s.running()) {
    std::this_thread::sleep_for(std::chrono::seconds(1));
    if (g_stop) s.stop();
    const auto now = s.totals();
    const auto [avg, core] = cpu.sample();
    ++t;
    const double l2 = static_cast<double>(now.l2_bytes - prev.l2_bytes) * 8 / 1e6;
    const double l1 = l2 + static_cast<double>(now.frames - prev.frames) * kL1Extra * 8 / 1e6;
    const double pps = static_cast<double>(now.frames - prev.frames);
    if (now.frames > prev.frames) {
      cpu_avg.push_back(avg);
      cpu_core.push_back(core);
    }
    series.push_back({{"t", t}, {"l2_mbps", l2}, {"l1_mbps", l1}, {"pps", pps}, {"cpu", avg}, {"cpu_core_max", core}});
    if (!quiet)
      std::fprintf(stderr, "t=%4ds tx %8.1f Mbit/s L2 (%8.1f L1) %8.1f kpps  cpu %5.1f%% (busiest core %5.1f%%)%s\n", t, l2,
                   l1, pps / 1000, avg, core, now.ring_full > prev.ring_full ? "  ring full" : "");
    prev = now;
  }
  s.join();
  auto r = s.result();
  r["cpu_p95"] = p95(cpu_avg);
  r["cpu_core_max_p95"] = p95(cpu_core);
  r["series"] = series;
  std::fprintf(stderr, "sent %llu frames, %.1f Mbit/s L2 (%.1f L1) average, node CPU p95 %.1f%%\n",
               static_cast<unsigned long long>(r["frames"].get<std::uint64_t>()), r["l2_mbps"].get<double>(),
               r["l1_mbps"].get<double>(), r["cpu_p95"].get<double>());
  write_json(json_out, r);
  return 0;
}

int cmd_sink(int argc, char** argv) {
  RxConfig c;
  std::string json_out, cores_list;
  double duration = 0;
  bool quiet = false;
  c.dst = {parse_cidr("198.19.0.0/16")};
  for (int i = 0; i < argc; ++i) {
    const std::string a = argv[i];
    auto val = [&]() -> std::string {
      if (i + 1 >= argc) throw std::invalid_argument(a + " needs a value");
      return argv[++i];
    };
    if (a == "--iface") c.iface = val();
    else if (a == "--dst") {
      const std::string v = val();
      c.dst = v == "any" ? std::vector<Cidr>{} : parse_cidr_list(v);
    }
    else if (a == "--threads") c.threads = std::stoi(val());
    else if (a == "--cores") cores_list = val();
    else if (a == "--duration") duration = std::stod(val());
    else if (a == "--bin-ms") c.bin_ms = std::stoi(val());
    else if (a == "--json") json_out = val();
    else if (a == "--quiet") quiet = true;
    else throw std::invalid_argument("unknown option " + a);
  }
  if (c.iface.empty()) throw std::invalid_argument("--iface is required");
  if (!cores_list.empty()) c.cores = parse_int_list(cores_list);
  Sink s(c);
  std::signal(SIGINT, on_stop);
  std::signal(SIGTERM, on_stop);
  const RxPath rx0 = RxPath::read(c.iface);
  std::vector<std::vector<double>> per_core;
  s.start();
  if (!quiet)
    std::fprintf(stderr, "sink: %s, %d thread(s), %s; Ctrl-C to stop\n", c.iface.c_str(), c.threads,
                 duration > 0 ? ("for " + std::to_string(static_cast<int>(duration)) + " s").c_str() : "until stopped");
  CpuSampler cpu;
  cpu.sample();
  std::vector<double> cpu_avg, cpu_core;
  nlohmann::json series = nlohmann::json::array();
  Sink::Totals prev{};
  int t = 0;
  while (!g_stop && (duration <= 0 || t < duration)) {
    std::this_thread::sleep_for(std::chrono::seconds(1));
    const auto now = s.totals();
    const auto [avg, core] = cpu.sample();
    ++t;
    const double l2 = static_cast<double>(now.l2_bytes - prev.l2_bytes) * 8 / 1e6;
    const double l1 = l2 + static_cast<double>(now.frames - prev.frames) * kL1Extra * 8 / 1e6;
    const double pps = static_cast<double>(now.frames - prev.frames);
    if (now.frames > prev.frames) {
      cpu_avg.push_back(avg);
      cpu_core.push_back(core);
      if (per_core.size() < cpu.cores.size()) per_core.resize(cpu.cores.size());
      for (std::size_t k = 0; k < cpu.cores.size(); ++k) per_core[k].push_back(cpu.cores[k]);
    }
    series.push_back({{"t", t}, {"l2_mbps", l2}, {"l1_mbps", l1}, {"pps", pps}, {"cpu", avg}, {"cpu_core_max", core}});
    if (!quiet && (now.frames > prev.frames || t % 10 == 0))
      std::fprintf(stderr, "t=%4ds rx %8.1f Mbit/s L2 (%8.1f L1) %8.1f kpps  cpu %5.1f%% (busiest core %5.1f%%)\n", t, l2, l1,
                   pps / 1000, avg, core);
    prev = now;
  }
  s.stop();
  s.join();
  auto r = s.result();
  r["cpu_p95"] = p95(cpu_avg);
  r["cpu_core_max_p95"] = p95(cpu_core);
  r["cpu_per_core_p95"] = nlohmann::json::array();
  for (const auto& v : per_core) r["cpu_per_core_p95"].push_back(p95(v));
  r["rx_path"] = RxPath::read(c.iface).delta(rx0);
  r["series"] = series;
  const auto& L = r["latency_us"];
  std::fprintf(stderr,
               "received %llu frames, %.1f Mbit/s L2 average; gap loss %llu, reordered %llu, ring drops %llu; "
               "latency p50 %.0f us p99 %.0f us; node CPU p95 %.1f%%\n",
               static_cast<unsigned long long>(r["frames"].get<std::uint64_t>()), r["l2_mbps"].get<double>(),
               static_cast<unsigned long long>(r["gap_lost"].get<std::uint64_t>()),
               static_cast<unsigned long long>(r["reordered"].get<std::uint64_t>()),
               static_cast<unsigned long long>(r["ring_drops"].get<std::uint64_t>()), L["p50"].get<double>(),
               L["p99"].get<double>(), r["cpu_p95"].get<double>());
  write_json(json_out, r);
  return 0;
}

// loss per node: frames each sender sent against what the sink got from that node
int cmd_compare(int argc, char** argv) {
  if (argc < 2) throw std::invalid_argument("compare SINK.json SENDER.json...");
  auto load = [](const char* p) {
    std::ifstream f(p);
    if (!f) throw std::runtime_error(std::string("cannot open ") + p);
    return nlohmann::json::parse(f);
  };
  const auto sink = load(argv[0]);
  std::uint64_t sent_all = 0, got_all = 0;
  double l2_all = 0, l1_all = 0, cpu_max = sink.value("cpu_p95", 0.0);
  std::printf("%-6s %14s %14s %12s %9s %10s %8s %9s\n", "node", "sent", "received", "lost", "loss %", "Mbit/s L2", "CPU p95",
              "core p95");
  for (int i = 1; i < argc; ++i) {
    const auto s = load(argv[i]);
    const int node = s.value("node", -1);
    const std::uint64_t sent = s.value("frames", std::uint64_t{0});
    const auto& pn = sink["per_node"];
    const std::uint64_t got = pn.contains(std::to_string(node)) ? pn[std::to_string(node)].value("frames", std::uint64_t{0}) : 0;
    const std::uint64_t lost = sent > got ? sent - got : 0;
    sent_all += sent;
    got_all += got;
    l2_all += s.value("l2_mbps", 0.0);
    l1_all += s.value("l1_mbps", 0.0);
    cpu_max = std::max(cpu_max, s.value("cpu_p95", 0.0));
    std::printf("%-6d %14llu %14llu %12llu %8.4f%% %10.1f %7.1f%% %8.1f%%\n", node, static_cast<unsigned long long>(sent),
                static_cast<unsigned long long>(got), static_cast<unsigned long long>(lost),
                sent ? 100.0 * static_cast<double>(lost) / static_cast<double>(sent) : 0.0, s.value("l2_mbps", 0.0),
                s.value("cpu_p95", 0.0), s.value("cpu_core_max_p95", 0.0));
  }
  const std::uint64_t lost = sent_all > got_all ? sent_all - got_all : 0;
  const double loss = sent_all ? 100.0 * static_cast<double>(lost) / static_cast<double>(sent_all) : 0;
  const double sink_l2 = sink.value("l2_mbps", 0.0), dur = sink.value("duration_s", 0.0);
  std::printf("%-6s %14llu %14llu %12llu %8.4f%% %10.1f\n", "all", static_cast<unsigned long long>(sent_all),
              static_cast<unsigned long long>(got_all), static_cast<unsigned long long>(lost), loss, l2_all);
  std::printf("\nsenders: %.1f Mbit/s L2, %.1f Mbit/s L1 (sum of averages)\n", l2_all, l1_all);
  std::printf("sink:    %.1f Mbit/s L2 over its %.0f s window, ring drops %llu, latency p99 %.0f us\n", sink_l2, dur,
              static_cast<unsigned long long>(sink.value("ring_drops", std::uint64_t{0})),
              sink["latency_us"].value("p99", 0.0));
  // where the sink lost frames: NIC counters, softnet backlog drops and squeezes, per-core CPU
  if (sink.contains("rx_path")) {
    const auto& rp = sink["rx_path"];
    std::printf("sink NIC:");
    for (const auto& [k, v] : rp["nic"].items()) std::printf(" %s %llu", k.c_str(), static_cast<unsigned long long>(v.get<std::uint64_t>()));
    std::printf("\nsink softnet per CPU (processed / dropped / squeezed):");
    for (const auto& c : rp["softnet"])
      std::printf("  cpu%d %llu/%llu/%llu", c.value("cpu", 0), static_cast<unsigned long long>(c.value("processed", std::uint64_t{0})),
                  static_cast<unsigned long long>(c.value("dropped", std::uint64_t{0})),
                  static_cast<unsigned long long>(c.value("time_squeeze", std::uint64_t{0})));
    std::printf("\nsink CPU p95 per core:");
    int k = 0;
    for (const auto& v : sink.value("cpu_per_core_p95", nlohmann::json::array())) std::printf(" cpu%d %.0f%%", k++, v.get<double>());
    std::printf("\n");
  }
  // peak 10-minute window of the sink's own series (AC2 asks for 10 min at >= 940 Mbit/s L2)
  double best10 = 0;
  if (sink.contains("series") && sink["series"].size() >= 600) {
    const auto& se = sink["series"];
    double acc = 0;
    for (std::size_t i = 0; i < se.size(); ++i) {
      acc += se[i].value("l2_mbps", 0.0);
      if (i >= 600) acc -= se[i - 600].value("l2_mbps", 0.0);
      if (i + 1 >= 600) best10 = std::max(best10, acc / 600);
    }
  }
  std::printf("AC2: best 10-min window at the sink %.1f Mbit/s L2 %s, loss %.4f%% %s; CPU p95 max %.1f%% %s\n", best10,
              best10 >= 940 ? "(>= 940 PASS)" : "(< 940, or run shorter than 10 min)", loss,
              loss < 0.1 ? "(< 0.1 PASS)" : "(FAIL)", cpu_max, cpu_max <= 70 ? "(AC3 PASS)" : "(AC3 FAIL)");
  return 0;
}

}  // namespace

int traffic_main(int argc, char** argv, const std::string& version) {
  // argv[0] = "send" | "sink" | "compare"
  if (argc < 1) {
    usage();
    return 2;
  }
  const std::string cmd = argv[0];
  try {
    if (cmd == "send") return cmd_send(argc - 1, argv + 1);
    if (cmd == "sink") return cmd_sink(argc - 1, argv + 1);
    if (cmd == "compare") return cmd_compare(argc - 1, argv + 1);
  } catch (const std::invalid_argument& e) {
    std::fprintf(stderr, "traffic %s: %s\n", cmd.c_str(), e.what());
    usage();
    return 2;
  } catch (const std::exception& e) {
    std::fprintf(stderr, "traffic %s (agent %s): %s\n", cmd.c_str(), version.c_str(), e.what());
    return 1;
  }
  usage();
  return 2;
}

}  // namespace tgen::dp
