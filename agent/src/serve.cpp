// SPDX-License-Identifier: MIT
// tgen-agent serve: the agent as a service, driven by the controller over HTTP
// on the management network (docs/07-agent-api.md).
#include <sys/wait.h>
#include <unistd.h>

#include <atomic>
#include <cctype>
#include <cmath>
#include <chrono>
#include <cstdio>
#include <fstream>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

// P7a: without TCP_NODELAY every reply waits ~40 ms (Nagle + delayed ACK on headers and body)
#define CPPHTTPLIB_TCP_NODELAY true
#include <httplib.h>

#include "tgen/dp_job.hpp"
#include "tgen/garp.hpp"
#include "tgen/run.hpp"

namespace tgen {

namespace {

using nlohmann::json;

// fork/exec, no shell: arguments are validated strings (IPv4, interface name)
int run_cmd(const std::vector<std::string>& args) {
  std::vector<char*> argv;
  for (const auto& a : args) argv.push_back(const_cast<char*>(a.c_str()));
  argv.push_back(nullptr);
  const pid_t pid = fork();
  if (pid < 0) return -1;
  if (pid == 0) {
    execvp(argv[0], argv.data());
    _exit(127);
  }
  int st = 0;
  waitpid(pid, &st, 0);
  return WIFEXITED(st) ? WEXITSTATUS(st) : -1;
}

std::string ip_tool() { return access("/usr/sbin/ip", X_OK) == 0 ? "/usr/sbin/ip" : "ip"; }

bool constant_time_eq(const std::string& a, const std::string& b) {
  if (a.size() != b.size()) return false;
  unsigned char d = 0;
  for (std::size_t i = 0; i < a.size(); ++i) d |= static_cast<unsigned char>(a[i] ^ b[i]);
  return d == 0;
}

struct Agent {
  std::string version, node_name, token, default_iface;
  std::mutex m;
  std::unique_ptr<Run> run;
  std::string state = "idle";          // idle | loaded | running | finished
  std::vector<std::string> addresses;  // /32s we added (removed on DELETE)
  std::string iface;
  std::atomic<std::int64_t> last_seen_ns{0};
  // P6c/P6d: traffic jobs by role ("send", "sink"), independent of the BGP run. A node can hold both
  // (router role: it sends towards other routers' prefixes and receives towards its own).
  std::map<std::string, std::unique_ptr<dp::TrafficJob>> traffic;

  bool traffic_running() const {
    for (const auto& [r, j] : traffic)
      if (j->state() == "running") return true;
    return false;
  }
  nlohmann::json traffic_status() const {
    if (traffic.empty()) return {{"state", "idle"}};
    // one job: its fields (P6c shape); several: the most active state, and each job
    nlohmann::json jobs = nlohmann::json::object();
    std::string st = "finished";
    for (const auto& [r, j] : traffic) {
      jobs[r] = {{"state", j->state()}, {"run_id", j->spec().run_id}};
      if (j->state() == "running" || (j->state() == "loaded" && st != "running")) st = j->state();
    }
    const auto& first = *traffic.begin()->second;
    return {{"state", st}, {"role", traffic.size() == 1 ? first.spec().role : "both"},
            {"run_id", first.spec().run_id}, {"jobs", jobs}};
  }

  void remove_addresses() {
    for (const auto& a : addresses) run_cmd({ip_tool(), "addr", "del", a + "/32", "dev", iface});
    addresses.clear();
  }
};

// node facts for Nodes & settings (S1): memory, load, CPU, temperature, link of the traffic interface
std::string read_line(const std::string& path) {
  std::ifstream f(path);
  std::string s;
  std::getline(f, s);
  return s;
}
json host_info(const std::string& iface) {
  json h = json::object();
  {
    std::ifstream f("/proc/meminfo");
    std::string k;
    long v = 0;
    std::string unit;
    long total = -1, avail = -1;
    while (f >> k >> v >> unit) {
      if (k == "MemTotal:") total = v;
      else if (k == "MemAvailable:") avail = v;
    }
    if (total > 0) h["mem_total_mb"] = total / 1024;
    if (avail >= 0) h["mem_avail_mb"] = avail / 1024;
  }
  {
    std::ifstream f("/proc/loadavg");
    double l1 = 0;
    if (f >> l1) h["load1"] = l1;
  }
  {
    std::ifstream f("/proc/uptime");
    double up = 0;
    if (f >> up) h["uptime_s"] = static_cast<std::int64_t>(up);
  }
  {
    // CPU % since the previous status call (first call: since boot)
    static std::uint64_t prev_total = 0, prev_idle = 0;
    std::ifstream f("/proc/stat");
    std::string cpu;
    std::uint64_t v[8] = {}, total = 0;
    f >> cpu;
    for (auto& x : v) { f >> x; total += x; }
    const std::uint64_t idle = v[3] + v[4];
    if (total > prev_total) h["cpu_pct"] = std::round(1000.0 * (1.0 - double(idle - prev_idle) / double(total - prev_total))) / 10.0;
    prev_total = total; prev_idle = idle;
  }
  {
    std::ifstream f("/sys/class/thermal/thermal_zone0/temp");
    long milli = 0;
    h["temp_c"] = (f >> milli) ? json(std::round(milli / 100.0) / 10.0) : json(nullptr);
  }
  json link = {{"iface", iface}};
  bool safe = !iface.empty() && iface.size() < 16;
  for (char c : iface) safe = safe && (std::isalnum(static_cast<unsigned char>(c)) || c == '.' || c == '-' || c == '_');
  if (safe) {
    const std::string base = "/sys/class/net/" + iface + "/";
    const std::string sp = read_line(base + "speed");
    try { if (!sp.empty() && std::stol(sp) > 0) link["speed_mbps"] = std::stol(sp); } catch (...) {}
    const std::string du = read_line(base + "duplex"), op = read_line(base + "operstate");
    if (!du.empty()) link["duplex"] = du;
    if (!op.empty()) link["state"] = op;
    // Energy-Efficient Ethernet (spec §10: must be off); needs ethtool, null otherwise
    link["eee"] = nullptr;
    const std::string cmd = "ethtool --show-eee " + iface + " 2>/dev/null";
    if (FILE* p = popen(cmd.c_str(), "r")) {
      char buf[256];
      while (fgets(buf, sizeof buf, p)) {
        std::string l = buf;
        const auto at = l.find("EEE status:");
        if (at != std::string::npos) link["eee"] = l.find("enabled", at) != std::string::npos && l.find("disabled", at) == std::string::npos;
      }
      pclose(p);
    }
  }
  h["link"] = link;
  return h;
}

// P7a (AC5): chrony's view of this node's clock, from `chronyc -c tracking` (CSV: ref id, ref
// name, stratum, ref time, system time offset, last offset, RMS offset, frequency, residual
// frequency, skew, root delay, root dispersion, update interval, leap status). null without chrony.
json chrony_tracking() {
  FILE* p = popen("timeout 2 chronyc -c tracking 2>/dev/null", "r");
  if (!p) return nullptr;
  char buf[512];
  std::string line;
  if (fgets(buf, sizeof buf, p)) line = buf;
  pclose(p);
  std::vector<std::string> f;
  std::string cur;
  for (char c : line) {
    if (c == ',') { f.push_back(cur); cur.clear(); }
    else if (c != '\n' && c != '\r') cur += c;
  }
  f.push_back(cur);
  if (f.size() < 14) return nullptr;
  auto num = [](const std::string& s) -> json {
    try { size_t n = 0; double v = std::stod(s, &n); return n ? json(v) : json(nullptr); } catch (...) { return nullptr; }
  };
  return {{"ref", f[1]}, {"stratum", num(f[2])}, {"system_offset_s", num(f[4])}, {"last_offset_s", num(f[5])},
          {"rms_offset_s", num(f[6])}, {"root_delay_s", num(f[10])}, {"root_dispersion_s", num(f[11])},
          {"leap", f[13]}};
}

void reply(httplib::Response& res, int status, const json& body) {
  res.status = status;
  res.set_content(body.dump(), "application/json");
}

}  // namespace

int serve_main(const std::string& listen, const std::string& token_file, const std::string& default_iface,
               const std::string& version) {
  Agent ag;
  ag.version = version;
  ag.default_iface = default_iface;
  {
    std::ifstream f(token_file);
    std::getline(f, ag.token);
    while (!ag.token.empty() && (ag.token.back() == '\n' || ag.token.back() == '\r' || ag.token.back() == ' '))
      ag.token.pop_back();
    if (ag.token.size() < 16) {
      std::fprintf(stderr, "token file %s missing or too short (need >= 16 characters)\n", token_file.c_str());
      return 2;
    }
  }
  char hn[256] = {};
  gethostname(hn, sizeof(hn) - 1);
  ag.node_name = hn;
  const auto colon = listen.rfind(':');
  if (colon == std::string::npos) {
    std::fprintf(stderr, "--listen needs ADDRESS:PORT\n");
    return 2;
  }
  const std::string host = listen.substr(0, colon);
  const int port = std::stoi(listen.substr(colon + 1));

  httplib::Server svr;
  svr.set_payload_max_length(512ull << 20);  // plans with ~1 M prefixes
  svr.set_pre_routing_handler([&](const httplib::Request& req, httplib::Response& res) {
    const auto auth = req.get_header_value("Authorization");
    if (!constant_time_eq(auth, "Bearer " + ag.token)) {
      reply(res, 401, {{"error", "missing or wrong token"}});
      return httplib::Server::HandlerResponse::Handled;
    }
    ag.last_seen_ns = now_ns();
    return httplib::Server::HandlerResponse::Unhandled;
  });

  svr.Get("/v1/status", [&](const httplib::Request&, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    json by_state = json::object();
    if (ag.run && ag.state != "idle") {
      try { by_state = ag.run->stats()["by_state"]; } catch (const std::exception&) {}
    }
    reply(res, 200, {{"version", ag.version}, {"node", ag.node_name}, {"state", ag.state},
                     {"run_id", ag.run ? ag.run->plan().run_id : ""}, {"now_ms", now_ns() / 1'000'000},
                     {"routers", ag.run ? ag.run->routers() : 0}, {"sessions", by_state},
                     {"cores", std::thread::hardware_concurrency()},
                     {"traffic", ag.traffic_status()},
                     {"host", host_info(ag.default_iface)}});
  });

  // P7a (AC5): the clock in µs for the controller's offset estimate (it times the request), and chrony
  svr.Get("/v1/clock", [&](const httplib::Request& req, httplib::Response& res) {
    const auto t = now_ns();
    json body = {{"now_us", t / 1000}, {"node", ag.node_name}};
    if (req.get_param_value("chrony") != "0") body["chrony"] = chrony_tracking();
    reply(res, 200, body);
  });

  // S1 restart agent: exits with 75 so systemd (Restart=on-failure) starts it again; refused during a run
  std::atomic<bool> restart{false};
  svr.Post("/v1/restart", [&](const httplib::Request&, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (ag.state == "running" || ag.state == "loaded")
      return reply(res, 409, {{"error", "a run is " + ag.state}});
    if (ag.traffic_running()) return reply(res, 409, {{"error", "traffic is running"}});
    restart = true;
    reply(res, 202, {{"restarting", true}});
    std::thread([&svr] { std::this_thread::sleep_for(std::chrono::milliseconds(300)); svr.stop(); }).detach();
  });

  svr.Put("/v1/run", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (ag.run) return reply(res, 409, {{"error", "a run is loaded (" + ag.state + "); DELETE /v1/run first"}});
    Plan plan;
    try {
      plan = plan_from_json(json::parse(req.body));
    } catch (const std::exception& e) {
      return reply(res, 400, {{"error", std::string("plan: ") + e.what()}});
    }
    if (plan.timing.present) return reply(res, 400, {{"error", "plan: serve mode takes phases over the API, not \"timing\""}});
    ag.iface = plan.iface.empty() ? ag.default_iface : plan.iface;
    if (!ag.iface.empty()) {
      for (const auto& r : plan.routers) {
        const auto ip = bgp::format_ipv4(r.ip);
        if (run_cmd({ip_tool(), "addr", "replace", ip + "/32", "dev", ag.iface}) != 0) {
          ag.remove_addresses();
          return reply(res, 400, {{"error", "cannot add " + ip + "/32 on " + ag.iface + " (CAP_NET_ADMIN?)"}});
        }
        ag.addresses.push_back(ip);
      }
    }
    if (!ag.iface.empty() && !plan.routers.empty()) {
      // the DUT may still map these addresses to the node that had them in an earlier run
      std::vector<std::uint32_t> ips;
      for (const auto& r : plan.routers) ips.push_back(r.ip);
      std::string err;
      if (send_garp(ag.iface, ips, err) < 0) std::fprintf(stderr, "warning: gratuitous ARP: %s\n", err.c_str());
    }
    const auto n = plan.routers.size();
    ag.run = std::make_unique<Run>(std::move(plan), ag.version);
    ag.state = "loaded";
    std::fprintf(stderr, "run %s loaded: %zu routers\n", ag.run->plan().run_id.c_str(), n);
    reply(res, 200, {{"routers", n}, {"addresses", ag.addresses.size()}});
  });

  svr.Post("/v1/run/phase", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (!ag.run || ag.state == "finished") return reply(res, 409, {{"error", "no run loaded or run finished"}});
    try {
      const json j = json::parse(req.body);
      const PhaseCmd c = phase_from_json(j);
      if (c.type == PhaseType::Flap) {
        const auto names = j.value("params", json::object()).value("routers", std::vector<std::string>{});
        if (names.empty()) return reply(res, 400, {{"error", "flap: params.routers is empty"}});
        ag.run->schedule_for(c, names);
      } else {
        ag.run->schedule(c);
      }
      ag.state = "running";
      reply(res, 202, {{"type", j.value("type", "")}, {"at_ms", j.value("at_ms", 0LL)}});
    } catch (const std::exception& e) {
      reply(res, 400, {{"error", e.what()}});
    }
  });

  svr.Get("/v1/run/stats", [&](const httplib::Request&, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (!ag.run) return reply(res, 409, {{"error", "no run loaded"}});
    try {
      json s = ag.run->stats();
      if (ag.state == "running" && ag.run->all_stopped()) ag.state = "finished";
      s["state"] = ag.state;
      reply(res, 200, s);
    } catch (const std::exception& e) {
      reply(res, 500, {{"error", e.what()}});
    }
  });

  svr.Post("/v1/run/stop", [&](const httplib::Request&, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (!ag.run) return reply(res, 409, {{"error", "no run loaded"}});
    ag.run->stop();
    ag.state = "finished";
    std::fprintf(stderr, "run stopped by the controller\n");
    reply(res, 200, {{"state", ag.state}});
  });

  svr.Get("/v1/run/result", [&](const httplib::Request&, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (!ag.run) return reply(res, 409, {{"error", "no run loaded"}});
    if (ag.state != "finished" && !ag.run->all_stopped())
      return reply(res, 409, {{"error", "run not finished (state " + ag.state + ")"}});
    ag.state = "finished";
    reply(res, 200, ag.run->result());
  });

  svr.Delete("/v1/run", [&](const httplib::Request&, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (ag.run) {
      ag.run.reset();  // stops routers, joins threads
      std::fprintf(stderr, "run deleted\n");
    }
    ag.remove_addresses();
    ag.state = "idle";
    reply(res, 200, {{"state", ag.state}});
  });

  // ---- traffic (P6c/P6d, docs/07-agent-api.md §traffic): a sender and/or a sink job.
  // Every call but PUT takes ?role=send|sink; without it, it applies to the only job (or to all jobs for
  // start, stop and DELETE). stats and result answer one job, or {"send": …, "sink": …} when both are loaded
  // and no role is given.
  auto pick = [&](const httplib::Request& req, std::vector<dp::TrafficJob*>& out, std::string& err) {
    const std::string role = req.has_param("role") ? req.get_param_value("role") : "";
    if (!role.empty()) {
      const auto it = ag.traffic.find(role);
      if (it == ag.traffic.end()) { err = "no " + role + " traffic job loaded"; return false; }
      out.push_back(it->second.get());
      return true;
    }
    if (ag.traffic.empty()) { err = "no traffic job loaded"; return false; }
    for (auto& [r, j] : ag.traffic) out.push_back(j.get());
    return true;
  };
  auto per_role = [&](const std::vector<dp::TrafficJob*>& jobs, auto fn) {
    if (jobs.size() == 1) return fn(*jobs[0]);
    json r = json::object();
    for (auto* j : jobs) r[j->spec().role] = fn(*j);
    return r;
  };

  svr.Put("/v1/traffic", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    try {
      auto spec = dp::job_from_json(json::parse(req.body), ag.default_iface, dp::node_from_hostname());
      const std::string role = spec.role;
      if (ag.traffic.count(role))
        return reply(res, 409, {{"error", "a " + role + " traffic job is loaded (" + ag.traffic[role]->state() +
                                              "); DELETE /v1/traffic first"}});
      auto job = std::make_unique<dp::TrafficJob>(std::move(spec));
      json r = {{"state", "loaded"}, {"role", role}};
      if (role == "send") {
        r["node"] = job->spec().tx.spec.node;
        r["dst_mac"] = dp::format_mac(job->spec().tx.spec.dst_mac);
        r["threads"] = job->spec().tx.cores.size();
        r["destinations"] = job->spec().tx.spec.dst.size();
      }
      std::fprintf(stderr, "traffic %s loaded (%s)\n", job->spec().run_id.c_str(), role.c_str());
      ag.traffic[role] = std::move(job);
      reply(res, 200, r);
    } catch (const std::invalid_argument& e) {
      reply(res, 400, {{"error", std::string("traffic: ") + e.what()}});
    } catch (const std::exception& e) {
      reply(res, 500, {{"error", std::string("traffic: ") + e.what()}});
    }
  });

  svr.Post("/v1/traffic/start", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    std::vector<dp::TrafficJob*> jobs;
    std::string err;
    if (!pick(req, jobs, err)) return reply(res, 409, {{"error", err}});
    try {
      const json j = req.body.empty() ? json::object() : json::parse(req.body);
      const std::int64_t at_ms = j.value("at_ms", std::int64_t{0});
      int n = 0;
      for (auto* job : jobs)
        if (job->state() == "loaded") { job->start(at_ms * 1'000'000); ++n; }
      if (!n) return reply(res, 409, {{"error", "no loaded traffic job to start"}});
      reply(res, 202, {{"state", "running"}, {"at_ms", at_ms}, {"started", n}});
    } catch (const std::exception& e) {
      reply(res, 400, {{"error", e.what()}});
    }
  });

  svr.Get("/v1/traffic/stats", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    std::vector<dp::TrafficJob*> jobs;
    std::string err;
    if (!pick(req, jobs, err)) return reply(res, 409, {{"error", err}});
    reply(res, 200, per_role(jobs, [](dp::TrafficJob& j) { return j.stats(); }));
  });

  svr.Post("/v1/traffic/stop", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    std::vector<dp::TrafficJob*> jobs;
    std::string err;
    if (!pick(req, jobs, err)) return reply(res, 409, {{"error", err}});
    for (auto* j : jobs) j->stop();
    reply(res, 200, per_role(jobs, [](dp::TrafficJob& j) { return json{{"state", j.state()}}; }));
  });

  svr.Get("/v1/traffic/result", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    std::vector<dp::TrafficJob*> jobs;
    std::string err;
    if (!pick(req, jobs, err)) return reply(res, 409, {{"error", err}});
    for (auto* j : jobs)
      if (j->state() != "finished") return reply(res, 409, {{"error", j->spec().role + " traffic job " + j->state()}});
    reply(res, 200, per_role(jobs, [](dp::TrafficJob& j) { return j.result(); }));
  });

  svr.Delete("/v1/traffic", [&](const httplib::Request& req, httplib::Response& res) {
    std::lock_guard lk(ag.m);
    if (req.has_param("role")) ag.traffic.erase(req.get_param_value("role"));   // stops and joins
    else ag.traffic.clear();
    reply(res, 200, ag.traffic_status());
  });

  // watchdog: a running run without controller contact stops by itself (spec §10)
  std::atomic<bool> quit{false};
  std::thread watchdog([&] {
    while (!quit) {
      std::this_thread::sleep_for(std::chrono::milliseconds(250));
      std::lock_guard lk(ag.m);
      const double idle_s = static_cast<double>(now_ns() - ag.last_seen_ns) / 1e9;
      for (auto& [role, j] : ag.traffic)
        if (j->state() == "running" && idle_s > j->spec().controller_timeout_s) {
          std::fprintf(stderr, "watchdog: no contact with the controller for %.1f s - stopping the %s traffic\n", idle_s,
                       role.c_str());
          j->stop();
        }
      if (!ag.run || ag.state != "running") continue;
      if (idle_s > ag.run->plan().controller_timeout_s) {
        std::fprintf(stderr, "watchdog: no contact with the controller for %.1f s - stopping the run\n", idle_s);
        try { ag.run->stop(); } catch (...) {}
        ag.state = "finished";
      }
    }
  });

  std::fprintf(stderr, "tgen-agent %s serving on %s (node %s)\n", version.c_str(), listen.c_str(), ag.node_name.c_str());
  const bool ok = svr.listen(host, port);
  quit = true;
  {
    std::lock_guard lk(ag.m);
    ag.traffic.clear();
  }
  if (restart) {
    std::lock_guard lk(ag.m);
    ag.run.reset();
    ag.remove_addresses();
  }
  watchdog.join();
  if (!ok) {
    std::fprintf(stderr, "cannot listen on %s\n", listen.c_str());
    return 1;
  }
  if (restart) {
    std::fprintf(stderr, "restart requested by the controller\n");
    return 75;   // EX_TEMPFAIL: systemd restarts the agent
  }
  return 0;
}

}  // namespace tgen
