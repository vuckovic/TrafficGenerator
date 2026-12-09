// SPDX-License-Identifier: MIT
// A traffic job (P6c, doc 11 §8): one sender or one sink on this node, loaded from the
// controller's JSON (PUT /v1/traffic, docs/07-agent-api.md), started at an absolute time,
// sampled once a second (rates, CPU) and reported when it ends.
// Also the helpers the CLI shares with it: CPU and receive-path sampling, safety checks.
#pragma once

#include <array>
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include <nlohmann/json.hpp>

#include "tgen/dataplane.hpp"

namespace tgen::dp {

// ---- shared helpers
struct CpuSampler {                                // node CPU from /proc/stat
  std::vector<std::pair<std::uint64_t, std::uint64_t>> prev;   // [0] = all, then per core: total, idle
  std::vector<double> cores;                                    // per core % of the last sample
  std::pair<double, double> sample();                           // {node average %, busiest core %}
};

struct RxPath {                                    // NIC statistics and per-CPU softnet counters
  std::map<std::string, std::uint64_t> nic;
  std::vector<std::array<std::uint64_t, 3>> softnet;            // processed, dropped, time_squeeze
  static RxPath read(const std::string& iface);
  nlohmann::json delta(const RxPath& before) const;
};

double p95(std::vector<double> v);
int node_from_hostname();
// spec §10.1: crafted traffic never uses the lab subnets, multicast or reserved space
void check_subnets(const std::vector<Cidr>& v, const char* what);
std::uint8_t parse_flags(const std::string& s);                 // ack|syn|synack|rst|fin|0xNN
// "imix" | "N" | "LO-HI"
void parse_size(const std::string& s, TrafficSpec& spec);
// "constant" | "onoff:ON/OFF" | "ramp:FROM%-TO%/SECONDS"
void parse_shape(const std::string& s, ShapeSpec& shape);

// ---- job description (pure parsing, unit-tested)
struct JobSpec {
  std::string run_id;
  std::string role;                                // "send" | "sink"
  std::string iface;
  double duration_s = 60;                          // sender: traffic time; sink: upper bound (+ grace)
  double controller_timeout_s = 10;                // watchdog (spec §10)
  // sender
  TxConfig tx;
  std::string next_hop;                            // resolved through ARP when dst_mac is not given
  bool have_dst_mac = false;
  double reserve_mbps = 20;                        // spec §10.2: link - reserve is the node's cap
  // sink
  RxConfig rx;
};
JobSpec job_from_json(const nlohmann::json& j, const std::string& default_iface, int node);

// ---- the running job
class TrafficJob {
 public:
  explicit TrafficJob(JobSpec spec);               // resolves the next hop, checks the cap, opens the rings
  ~TrafficJob();
  void start(std::int64_t at_ns);                  // sender: at that time; sink: now (series counts from at)
  void stop();
  std::string state() const;                       // loaded | running | finished
  nlohmann::json stats() const;                    // last second and totals
  nlohmann::json result() const;                   // finished only
  const JobSpec& spec() const { return spec_; }

 private:
  void monitor();
  JobSpec spec_;
  std::unique_ptr<Sender> tx_;
  std::unique_ptr<Sink> rx_;
  std::thread mon_;
  mutable std::mutex m_;
  std::condition_variable cv_;
  bool stop_ = false, started_ = false, finished_ = false;
  std::int64_t at_ns_ = 0;
  nlohmann::json last_ = nlohmann::json::object();
  nlohmann::json series_ = nlohmann::json::array();
  nlohmann::json result_;
  std::string error_;
};

}  // namespace tgen::dp
