// SPDX-License-Identifier: MIT
// Data plane: parsing, frame builder, marker decoding and receive accounting (doc 11, §2).
#include "tgen/dataplane.hpp"
#include "tgen/bgp.hpp"

#include <arpa/inet.h>
#include <net/if.h>
#include <netinet/in.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstring>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <thread>

namespace tgen::dp {

namespace {

std::uint64_t splitmix(std::uint64_t& x) {
  std::uint64_t z = (x += 0x9e3779b97f4a7c15ULL);
  z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
  z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
  return z ^ (z >> 31);
}

void put16(std::uint8_t* p, std::uint32_t v) { p[0] = std::uint8_t(v >> 8); p[1] = std::uint8_t(v); }
void put32(std::uint8_t* p, std::uint32_t v) {
  p[0] = std::uint8_t(v >> 24); p[1] = std::uint8_t(v >> 16); p[2] = std::uint8_t(v >> 8); p[3] = std::uint8_t(v);
}
std::uint32_t get16(const std::uint8_t* p) { return (std::uint32_t{p[0]} << 8) | p[1]; }
std::uint32_t get32(const std::uint8_t* p) {
  return (std::uint32_t{p[0]} << 24) | (std::uint32_t{p[1]} << 16) | (std::uint32_t{p[2]} << 8) | p[3];
}

std::string trim(std::string s) {
  while (!s.empty() && std::isspace(static_cast<unsigned char>(s.back()))) s.pop_back();
  std::size_t i = 0;
  while (i < s.size() && std::isspace(static_cast<unsigned char>(s[i]))) ++i;
  return s.substr(i);
}

std::vector<std::string> split(const std::string& s, char c) {
  std::vector<std::string> out;
  std::stringstream ss(s);
  std::string x;
  while (std::getline(ss, x, c)) {
    x = trim(x);
    if (!x.empty()) out.push_back(x);
  }
  return out;
}

}  // namespace

// ------------------------------------------------------------------ parsing
bool Cidr::overlaps(const Cidr& o) const {
  const int l = std::min(len, o.len);
  return l == 0 || (net >> (32 - l)) == (o.net >> (32 - l));
}

Cidr parse_cidr(const std::string& s0) {
  const std::string s = trim(s0);
  const auto slash = s.find('/');
  const std::string ip = s.substr(0, slash);
  in_addr a{};
  if (::inet_pton(AF_INET, ip.c_str(), &a) != 1) throw std::invalid_argument("not an IPv4 subnet: " + s);
  int len = 32;
  if (slash != std::string::npos) {
    try {
      std::size_t used = 0;
      len = std::stoi(s.substr(slash + 1), &used);
      if (used != s.size() - slash - 1) throw std::invalid_argument("");
    } catch (const std::exception&) {
      throw std::invalid_argument("bad prefix length: " + s);
    }
  }
  if (len < 0 || len > 32) throw std::invalid_argument("bad prefix length: " + s);
  Cidr c;
  c.len = len;
  const std::uint32_t h = ntohl(a.s_addr);
  c.net = len == 0 ? 0 : (h & (~std::uint32_t{0} << (32 - len)));
  return c;
}

std::vector<Cidr> parse_cidr_list(const std::string& s) {
  std::vector<Cidr> out;
  for (const auto& x : split(s, ',')) out.push_back(parse_cidr(x));
  if (out.empty()) throw std::invalid_argument("empty subnet list");
  return out;
}

Mac parse_mac(const std::string& s) {
  Mac m{};
  unsigned v[6];
  if (std::sscanf(s.c_str(), "%x:%x:%x:%x:%x:%x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) != 6)
    throw std::invalid_argument("not a MAC address: " + s);
  for (int i = 0; i < 6; ++i) {
    if (v[i] > 255) throw std::invalid_argument("not a MAC address: " + s);
    m[i] = static_cast<std::uint8_t>(v[i]);
  }
  return m;
}

std::string format_mac(const Mac& m) {
  char b[18];
  std::snprintf(b, sizeof b, "%02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5]);
  return b;
}

double parse_rate_bps(const std::string& s0) {
  std::string s = trim(s0);
  if (s.empty()) throw std::invalid_argument("empty rate");
  double mul = 1;
  const char u = static_cast<char>(std::toupper(static_cast<unsigned char>(s.back())));
  if (u == 'K') mul = 1e3; else if (u == 'M') mul = 1e6; else if (u == 'G') mul = 1e9;
  if (mul != 1) s.pop_back();
  std::size_t used = 0;
  double v = 0;
  try {
    v = std::stod(s, &used);
  } catch (const std::exception&) {
    throw std::invalid_argument("bad rate: " + s0);
  }
  if (used != s.size() || !(v > 0) || !std::isfinite(v)) throw std::invalid_argument("bad rate: " + s0);
  return v * mul;
}

std::vector<int> parse_int_list(const std::string& s) {
  std::vector<int> out;
  for (const auto& x : split(s, ',')) {
    try {
      out.push_back(std::stoi(x));
    } catch (const std::exception&) {
      throw std::invalid_argument("not a number: " + x);
    }
  }
  return out;
}

// ------------------------------------------------------------------ checksum
std::uint32_t csum_add(std::uint32_t sum, const std::uint8_t* p, std::size_t n) {
  std::uint64_t s = sum;
  std::size_t i = 0;
  for (; i + 1 < n; i += 2) s += (std::uint32_t{p[i]} << 8) | p[i + 1];
  if (i < n) s += std::uint32_t{p[i]} << 8;
  while (s >> 32) s = (s & 0xffffffff) + (s >> 32);
  return static_cast<std::uint32_t>(s);
}

std::uint16_t csum_fold(std::uint32_t sum) {
  std::uint64_t s = sum;
  while (s >> 16) s = (s & 0xffff) + (s >> 16);
  return static_cast<std::uint16_t>(~s & 0xffff);
}

// ------------------------------------------------------------------ shape
double ShapeSpec::factor(double t) const {
  if (t < 0) return 0;
  double f = 1;
  switch (shape) {
    case Shape::Constant: break;
    case Shape::OnOff: {
      const double period = (on_ms + off_ms) / 1000.0;
      if (period > 0 && std::fmod(t, period) >= on_ms / 1000.0) f = 0;
      break;
    }
    case Shape::Ramp:
      f = ramp_s <= 0 ? ramp_to : ramp_from + (ramp_to - ramp_from) * std::min(1.0, t / ramp_s);
      break;
  }
  if (ramp_up_s > 0 && t < ramp_up_s) f *= t / ramp_up_s;
  return std::clamp(f, 0.0, 1.0);
}

// ------------------------------------------------------------------ frame builder
FrameBuilder::FrameBuilder(const TrafficSpec& spec, int first_flow, int n_flows)
    : spec_(spec), first_flow_(first_flow), rng_(spec.seed * 0x100000001b3ULL + std::uint64_t(spec.node) * 7919 +
                                                  std::uint64_t(first_flow)) {
  if (spec_.src.empty() || spec_.dst.empty()) throw std::invalid_argument("source and destination subnets needed");
  if (spec_.dst.size() > 65535) throw std::invalid_argument("too many destination subnets");
  if (spec_.dports.empty()) throw std::invalid_argument("no destination ports");
  if (!spec_.dst_group.empty() && spec_.dst_group.size() != spec_.dst.size())
    throw std::invalid_argument("dst_group must give one group per destination prefix");
  if (spec_.pct_tcp + spec_.pct_udp + spec_.pct_icmp != 100) throw std::invalid_argument("protocol mix must add up to 100");
  if (n_flows < 1 || first_flow + n_flows > 65536) throw std::invalid_argument("flows must be 1-65536 per node");
  auto pick_host = [&](const Cidr& c, std::uint64_t k) -> std::uint32_t {
    const std::uint64_t n = c.size();
    if (n <= 2) return c.net + static_cast<std::uint32_t>(k % n);
    const std::uint64_t off = spec_.random_addr ? 1 + splitmix(rng_) % (n - 2) : 1 + k % (n - 2);
    return c.net + static_cast<std::uint32_t>(off);
  };
  flows_.resize(static_cast<std::size_t>(n_flows));
  for (int i = 0; i < n_flows; ++i) {
    const int id = first_flow + i;
    Flow& f = flows_[static_cast<std::size_t>(i)];
    const std::size_t di = static_cast<std::size_t>(id) % spec_.dst.size();
    const std::size_t si = static_cast<std::size_t>(id) % spec_.src.size();
    f.group = spec_.dst_group.empty() ? static_cast<std::uint16_t>(di) : spec_.dst_group[di];
    f.dst = pick_host(spec_.dst[di], static_cast<std::uint64_t>(id) / spec_.dst.size());
    f.src = pick_host(spec_.src[si], static_cast<std::uint64_t>(id) / spec_.src.size() + 7);
    const int p = static_cast<int>(splitmix(rng_) % 100);
    f.proto = p < spec_.pct_tcp ? 6 : p < spec_.pct_tcp + spec_.pct_udp ? 17 : 1;
    const int span = std::max(1, spec_.sport_hi - spec_.sport_lo + 1);
    f.sport = static_cast<std::uint16_t>(spec_.sport_lo + static_cast<int>(splitmix(rng_) % span));
    f.dport = static_cast<std::uint16_t>(spec_.dports[splitmix(rng_) % spec_.dports.size()]);
    if (spec_.bgp.on) {                            // a pseudo-session: client port -> 179
      f.proto = 6;
      f.dport = 179;
      if (f.sport < 1024) f.sport = static_cast<std::uint16_t>(1024 + f.sport);
      f.tcp_seq = static_cast<std::uint32_t>(splitmix(rng_));
      f.tcp_ack = static_cast<std::uint32_t>(splitmix(rng_));
    }
  }
  if (spec_.bgp.on) {
    if (first_flow + n_flows > 65535) throw std::invalid_argument("BGP stateless: at most 65535 flows per node");
    make_bgp_templates();
  }
  // payload after the marker (or from the start without a marker), with prefix sums for the L4 checksum
  payload_.assign(kMaxFrame, 0);
  for (std::size_t i = 0; i < payload_.size(); ++i) {
    if (spec_.payload == Payload::Random) payload_[i] = static_cast<std::uint8_t>(splitmix(rng_));
    else if (spec_.payload == Payload::Incrementing) payload_[i] = static_cast<std::uint8_t>(i);
  }
  payload_sum_.assign(payload_.size() + 1, 0);
  for (std::size_t n = 0; n < payload_.size(); ++n) {
    std::uint64_t s = std::uint64_t{payload_sum_[n]} + (n % 2 == 0 ? std::uint32_t{payload_[n]} << 8 : payload_[n]);
    while (s >> 32) s = (s & 0xffffffff) + (s >> 32);
    payload_sum_[n + 1] = static_cast<std::uint32_t>(s);
  }
  // sizes
  if (spec_.size_mode == SizeMode::Imix) {
    cycle_ = {64, 64, 64, 64, 64, 64, 64, 594, 594, 594, 594, 1518};
    for (std::size_t i = cycle_.size() - 1; i > 0; --i) std::swap(cycle_[i], cycle_[splitmix(rng_) % (i + 1)]);
  } else {
    if (spec_.size_lo < kMinFrame || spec_.size_lo > kMaxFrame ||
        (spec_.size_mode == SizeMode::Range && (spec_.size_hi < spec_.size_lo || spec_.size_hi > kMaxFrame)))
      throw std::invalid_argument("frame sizes must be 64-1518 B");
  }
}

int FrameBuilder::next_size() {
  switch (spec_.size_mode) {
    case SizeMode::Imix: {
      const int s = cycle_[cycle_pos_];
      cycle_pos_ = (cycle_pos_ + 1) % cycle_.size();
      return s;
    }
    case SizeMode::Range:
      return spec_.size_lo + static_cast<int>(splitmix(rng_) % static_cast<std::uint64_t>(spec_.size_hi - spec_.size_lo + 1));
    case SizeMode::Fixed:
    default:
      return spec_.size_lo;
  }
}

double FrameBuilder::mean_frame() const {
  if (spec_.bgp.on) {
    const int pct[5] = {spec_.bgp.pct_announce, spec_.bgp.pct_withdraw, spec_.bgp.pct_keepalive, spec_.bgp.pct_open,
                        spec_.bgp.pct_notification};
    double m = 0;
    for (int t = 0; t < 5; ++t) {
      if (bgp_msgs_[t].empty()) continue;
      double a = 0;
      for (const auto& x : bgp_msgs_[t]) a += static_cast<double>(x.bytes.size());
      m += pct[t] / 100.0 * (a / static_cast<double>(bgp_msgs_[t].size()) + 14 + 20 + kBgpTcpHdr + kFcs);
    }
    return m;
  }
  switch (spec_.size_mode) {
    case SizeMode::Imix: return (7 * 64 + 4 * 594 + 1518) / 12.0;
    case SizeMode::Range: return (spec_.size_lo + spec_.size_hi) / 2.0;
    case SizeMode::Fixed:
    default: return spec_.size_lo;
  }
}

int FrameBuilder::next(std::uint8_t* out, std::uint32_t tx_us) {
  Flow& f = flows_[flow_pos_];
  const int id = first_flow_ + static_cast<int>(flow_pos_);
  flow_pos_ = (flow_pos_ + 1) % flows_.size();
  if (spec_.bgp.on) return build_bgp(out, f, id, tx_us);
  return build(out, f, id, next_size(), tx_us);
}

// ---- BGP stateless (P6e): pre-encoded messages, one whole message per TCP segment
void FrameBuilder::make_bgp_templates() {
  namespace b = tgen::bgp;
  const auto& g = spec_.bgp;
  const int pct[5] = {g.pct_announce, g.pct_withdraw, g.pct_keepalive, g.pct_open, g.pct_notification};
  if (pct[0] + pct[1] + pct[2] + pct[3] + pct[4] != 100 || *std::min_element(pct, pct + 5) < 0)
    throw std::invalid_argument("BGP message mix must add up to 100");
  if (g.per_update < 1 || g.per_update > 300) throw std::invalid_argument("prefixes per UPDATE: 1-300");
  if (g.pool.len > 24) throw std::invalid_argument("BGP prefix pool must be /24 or larger");
  const std::uint64_t n24 = std::uint64_t{1} << (24 - g.pool.len);
  auto rand_prefixes = [&](int n) {
    std::vector<b::Prefix> v;
    for (int i = 0; i < n; ++i)
      v.push_back(b::Prefix::make(g.pool.net + static_cast<std::uint32_t>((splitmix(rng_) % n24) << 8), 24));
    return v;
  };
  auto add = [&](int t, std::vector<std::uint8_t> bytes) {
    if (bytes.size() + 14 + 20 + kBgpTcpHdr + kFcs > static_cast<std::size_t>(kMaxFrame))
      throw std::invalid_argument("BGP message too large for one frame; fewer prefixes per UPDATE");
    BgpMsg m;
    m.sum = csum_add(0, bytes.data(), bytes.size());
    m.bytes = std::move(bytes);
    bgp_msgs_[static_cast<std::size_t>(t)].push_back(std::move(m));
  };
  constexpr int kVariants = 64;
  for (int i = 0; i < kVariants; ++i) {
    const std::uint32_t asn = 4200000000u + static_cast<std::uint32_t>(spec_.node) * 1000u + static_cast<std::uint32_t>(i);
    const std::uint32_t nh = spec_.src.front().net + 1 + static_cast<std::uint32_t>(i % 200);
    if (pct[0]) {
      b::PathAttributes a;
      a.as_path = {asn, 4200000000u + static_cast<std::uint32_t>(splitmix(rng_) % 1000000)};
      a.next_hop = nh;
      const auto nlri = rand_prefixes(g.per_update);
      add(0, b::encode_update({}, &a, nlri, true));
    }
    if (pct[1]) {
      const auto wd = rand_prefixes(g.per_update);
      add(1, b::encode_update(wd, nullptr, {}, true));
    }
    if (pct[3] && i < 8) {
      b::Capabilities caps;
      caps.asn = asn;
      add(3, b::encode_open(asn, 90, nh, caps));
    }
    if (pct[4] && i < 4) add(4, b::encode_notification(6, static_cast<std::uint8_t>(i % 2 ? 4 : 2)));   // Cease
  }
  if (pct[2]) add(2, b::encode_keepalive());
  for (int t = 0; t < 5; ++t)
    for (int k = 0; k < pct[t]; ++k) bgp_cycle_.push_back(static_cast<std::uint8_t>(t));
  for (std::size_t i = bgp_cycle_.size() - 1; i > 0; --i) std::swap(bgp_cycle_[i], bgp_cycle_[splitmix(rng_) % (i + 1)]);
}

int FrameBuilder::build_bgp(std::uint8_t* o, Flow& f, int flow_id, std::uint32_t tx_us) {
  const std::size_t t = bgp_cycle_[cycle_pos_];
  cycle_pos_ = (cycle_pos_ + 1) % bgp_cycle_.size();
  auto& pool = bgp_msgs_[t];
  const BgpMsg& msg = pool[bgp_pos_[t]];
  bgp_pos_[t] = (bgp_pos_[t] + 1) % pool.size();
  const int seg = kBgpTcpHdr + static_cast<int>(msg.bytes.size());
  const int len = 14 + 20 + seg;
  std::memcpy(o, spec_.dst_mac.data(), 6);
  std::memcpy(o + 6, spec_.src_mac.data(), 6);
  o[12] = 0x08; o[13] = 0x00;
  std::uint8_t* ip = o + 14;
  ip[0] = 0x45;
  ip[1] = static_cast<std::uint8_t>((spec_.dscp & 0x3f) << 2);
  put16(ip + 2, static_cast<std::uint32_t>(20 + seg));
  put16(ip + 4, (std::uint32_t{kIdTag} << 8) | static_cast<std::uint8_t>(spec_.node));
  put16(ip + 6, 0x4000);
  ip[8] = static_cast<std::uint8_t>(spec_.ttl);
  ip[9] = 6;
  put16(ip + 10, 0);
  put32(ip + 12, f.src);
  put32(ip + 16, f.dst);
  put16(ip + 10, csum_fold(csum_add(0, ip, 20)));
  std::uint8_t* l4 = ip + 20;
  const std::uint32_t seq = f.seq++;
  put16(l4, f.sport);
  put16(l4 + 2, f.dport);
  put32(l4 + 4, f.tcp_seq);
  put32(l4 + 8, f.tcp_ack);
  l4[12] = (kBgpTcpHdr / 4) << 4;
  l4[13] = 0x18;                                   // PSH, ACK
  // window = flow + 1: a zero window would make the capture show "TCP Zero Window" warnings
  put16(l4 + 14, spec_.marker ? static_cast<std::uint32_t>(flow_id + 1) : 64240);
  put16(l4 + 16, 0);
  put16(l4 + 18, spec_.marker ? f.group : 0);
  l4[20] = 1; l4[21] = 1; l4[22] = 8; l4[23] = 10;  // NOP NOP TS
  put32(l4 + 24, tx_us);
  put32(l4 + 28, seq);
  std::memcpy(l4 + kBgpTcpHdr, msg.bytes.data(), msg.bytes.size());
  f.tcp_seq += static_cast<std::uint32_t>(msg.bytes.size());
  std::uint8_t ph[12];
  put32(ph, f.src);
  put32(ph + 4, f.dst);
  ph[8] = 0;
  ph[9] = 6;
  put16(ph + 10, static_cast<std::uint32_t>(seg));
  std::uint64_t sum = std::uint64_t{csum_add(csum_add(0, ph, 12), l4, kBgpTcpHdr)} + msg.sum;
  while (sum >> 32) sum = (sum & 0xffffffff) + (sum >> 32);
  put16(l4 + 16, csum_fold(static_cast<std::uint32_t>(sum)));
  return std::max(len + kFcs, kMinFrame);
}

int FrameBuilder::build(std::uint8_t* o, Flow& f, int flow_id, int frame, std::uint32_t tx_us) {
  const int len = frame - kFcs;                    // bytes we write
  // Ethernet
  std::memcpy(o, spec_.dst_mac.data(), 6);
  std::memcpy(o + 6, spec_.src_mac.data(), 6);
  o[12] = 0x08; o[13] = 0x00;
  // IPv4
  std::uint8_t* ip = o + 14;
  const int ip_len = len - 14;
  ip[0] = 0x45;
  ip[1] = static_cast<std::uint8_t>((spec_.dscp & 0x3f) << 2);
  put16(ip + 2, static_cast<std::uint32_t>(ip_len));
  put16(ip + 4, (std::uint32_t{kIdTag} << 8) | static_cast<std::uint8_t>(spec_.node));
  put16(ip + 6, 0x4000);                           // DF
  ip[8] = static_cast<std::uint8_t>(spec_.ttl);
  ip[9] = f.proto;
  put16(ip + 10, 0);
  put32(ip + 12, f.src);
  put32(ip + 16, f.dst);
  put16(ip + 10, csum_fold(csum_add(0, ip, 20)));
  std::uint8_t* l4 = ip + 20;
  const int l4_len = ip_len - 20;
  const std::uint32_t seq = f.seq++;
  // pseudo-header sum (TCP, UDP)
  std::uint32_t pseudo = 0;
  {
    std::uint8_t ph[12];
    put32(ph, f.src);
    put32(ph + 4, f.dst);
    ph[8] = 0;
    ph[9] = f.proto;
    put16(ph + 10, static_cast<std::uint32_t>(l4_len));
    pseudo = csum_add(0, ph, 12);
  }
  auto fill_payload = [&](std::uint8_t* p, int n) -> std::uint32_t {    // returns the payload's sum
    if (n <= 0) return 0;
    std::memcpy(p, payload_.data(), static_cast<std::size_t>(n));
    return payload_sum_[static_cast<std::size_t>(n)];
  };
  if (f.proto == 6) {                              // TCP: marker in the header
    put16(l4, f.sport);
    put16(l4 + 2, f.dport);
    put32(l4 + 4, spec_.marker ? seq : seq * 1460u);
    put32(l4 + 8, spec_.marker ? tx_us : 1);
    l4[12] = 5 << 4;
    l4[13] = spec_.tcp_flags & static_cast<std::uint8_t>(~0x20);   // never URG
    put16(l4 + 14, spec_.marker ? static_cast<std::uint32_t>(flow_id) : 64240);
    put16(l4 + 16, 0);
    put16(l4 + 18, spec_.marker ? f.group : 0);
    const std::uint32_t ps = fill_payload(l4 + 20, l4_len - 20);
    std::uint64_t s = std::uint64_t{csum_add(pseudo, l4, 20)} + ps;
    while (s >> 32) s = (s & 0xffffffff) + (s >> 32);
    put16(l4 + 16, csum_fold(static_cast<std::uint32_t>(s)));
  } else {                                         // UDP / ICMP echo: marker = first 12 payload bytes
    const bool udp = f.proto == 17;
    if (udp) {
      put16(l4, f.sport);
      put16(l4 + 2, f.dport);
      put16(l4 + 4, static_cast<std::uint32_t>(l4_len));
      put16(l4 + 6, 0);
    } else {
      l4[0] = 8; l4[1] = 0;
      put16(l4 + 2, 0);
      put16(l4 + 4, static_cast<std::uint32_t>(flow_id));
      put16(l4 + 6, seq & 0xffff);
    }
    std::uint8_t* pl = l4 + 8;
    int rest = l4_len - 8;
    std::uint32_t msum = 0;
    if (spec_.marker) {
      put16(pl, static_cast<std::uint32_t>(flow_id));
      put16(pl + 2, f.group);
      put32(pl + 4, seq);
      put32(pl + 8, tx_us);
      msum = csum_add(0, pl, kMarkerLen);
      pl += kMarkerLen;
      rest -= kMarkerLen;
    }
    const std::uint32_t ps = fill_payload(pl, rest);
    std::uint64_t s = std::uint64_t{csum_add(udp ? pseudo : 0, l4, 8)} + msum + ps;
    while (s >> 32) s = (s & 0xffffffff) + (s >> 32);
    std::uint16_t c = csum_fold(static_cast<std::uint32_t>(s));
    if (udp && c == 0) c = 0xffff;
    put16(l4 + (udp ? 6 : 2), c);
  }
  return frame;
}

// ------------------------------------------------------------------ decoding
bool decode(const std::uint8_t* f, std::size_t len, Marker& m) {
  if (len < 14 + 20 || f[12] != 0x08 || f[13] != 0x00) return false;
  const std::uint8_t* ip = f + 14;
  if ((ip[0] >> 4) != 4 || ip[4] != kIdTag) return false;
  const std::size_t ihl = (ip[0] & 0x0f) * 4u;
  if (ihl < 20 || len < 14 + ihl + 20) return false;
  m.node = ip[5];
  m.proto = ip[9];
  const std::uint8_t* l4 = ip + ihl;
  if (m.proto == 6 && (l4[12] >> 4) == 8 && len >= 14 + ihl + 32 && l4[20] == 1 && l4[21] == 1 && l4[22] == 8 &&
      l4[23] == 10) {                              // BGP stateless: marker in the timestamp option
    m.tx_us = get32(l4 + 24);
    m.seq = get32(l4 + 28);
    m.flow = static_cast<int>(get16(l4 + 14)) - 1;
    m.group = static_cast<int>(get16(l4 + 18));
    return true;
  }
  if (m.proto == 6) {
    m.seq = get32(l4 + 4);
    m.tx_us = get32(l4 + 8);
    m.flow = static_cast<int>(get16(l4 + 14));
    m.group = static_cast<int>(get16(l4 + 18));
    return true;
  }
  if (m.proto == 17 || m.proto == 1) {
    const std::uint8_t* p = l4 + 8;
    if (len < static_cast<std::size_t>(p - f) + kMarkerLen) return false;
    m.flow = static_cast<int>(get16(p));
    m.group = static_cast<int>(get16(p + 2));
    m.seq = get32(p + 4);
    m.tx_us = get32(p + 8);
    return true;
  }
  return false;
}

void SeqTracker::on(int node, int flow, std::uint32_t seq, std::uint64_t& lost, std::uint64_t& late) {
  if (node < 0 || node > 255 || flow < 0 || flow > 65535) return;
  if (next_.size() <= static_cast<std::size_t>(node)) next_.resize(static_cast<std::size_t>(node) + 1);
  auto& v = next_[static_cast<std::size_t>(node)];
  if (v.empty()) v.assign(65536, 0);
  std::uint32_t& nx = v[static_cast<std::size_t>(flow)];       // highest seq seen + 1 (0 = none yet)
  if (seq >= nx) {
    lost += seq - nx;                                          // a gap (from 0 for the first frame)
    nx = seq + 1;
  } else {
    ++late;                                                    // arrived after a later one: was counted lost
    if (lost) --lost;
  }
}

std::uint64_t SeqTracker::expected(int node) const {
  if (node < 0 || static_cast<std::size_t>(node) >= next_.size()) return 0;
  std::uint64_t s = 0;
  for (auto x : next_[static_cast<std::size_t>(node)]) s += x;
  return s;
}

int LatencyHist::index(std::uint64_t v) {
  if (v < 8) return static_cast<int>(v);
  const int e = 63 - __builtin_clzll(v);                       // >= 3
  const int i = 8 + (e - 3) * 8 + static_cast<int>((v >> (e - 3)) & 7);
  return std::min(i, 8 + 41 * 8 - 1);
}

std::uint64_t LatencyHist::lower(int i) {
  if (i < 8) return static_cast<std::uint64_t>(i);
  const int e = (i - 8) / 8 + 3, m = (i - 8) % 8;
  return (std::uint64_t{8} + static_cast<std::uint64_t>(m)) << (e - 3);
}

void LatencyHist::add(std::int64_t us) {
  if (us < 0) {
    ++neg_;
    us = 0;
  }
  ++b_[static_cast<std::size_t>(index(static_cast<std::uint64_t>(us)))];
  ++n_;
  max_ = std::max(max_, us);
}

void LatencyHist::merge(const LatencyHist& o) {
  for (std::size_t i = 0; i < b_.size(); ++i) b_[i] += o.b_[i];
  n_ += o.n_;
  neg_ += o.neg_;
  max_ = std::max(max_, o.max_);
}

double LatencyHist::quantile(double q) const {
  if (n_ == 0) return 0;
  const auto target = static_cast<std::uint64_t>(std::ceil(q * static_cast<double>(n_)));
  std::uint64_t c = 0;
  for (std::size_t i = 0; i < b_.size(); ++i) {
    c += b_[i];
    if (c >= std::max<std::uint64_t>(1, target)) {
      const double lo = static_cast<double>(lower(static_cast<int>(i)));
      const double hi = i + 1 < b_.size() ? static_cast<double>(lower(static_cast<int>(i) + 1)) : lo;
      return std::min(static_cast<double>(max_), (lo + hi) / 2);
    }
  }
  return static_cast<double>(max_);
}

// ------------------------------------------------------------------ interfaces
IfInfo iface_info(const std::string& iface) {
  if (iface.empty() || iface.size() >= IFNAMSIZ) throw std::runtime_error("invalid interface name");
  const int fd = ::socket(AF_INET, SOCK_DGRAM, 0);
  if (fd < 0) throw std::runtime_error("socket failed");
  ifreq ifr{};
  std::strncpy(ifr.ifr_name, iface.c_str(), IFNAMSIZ - 1);
  IfInfo info;
  if (::ioctl(fd, SIOCGIFINDEX, &ifr) < 0) {
    ::close(fd);
    throw std::runtime_error("no interface " + iface);
  }
  info.index = ifr.ifr_ifindex;
  if (::ioctl(fd, SIOCGIFHWADDR, &ifr) < 0) {
    ::close(fd);
    throw std::runtime_error("interface " + iface + " has no Ethernet address");
  }
  std::memcpy(info.mac.data(), ifr.ifr_hwaddr.sa_data, 6);
  ::close(fd);
  std::ifstream sp("/sys/class/net/" + iface + "/speed");
  int sp_v = 0;
  if (sp >> sp_v && sp_v > 0) info.speed_mbps = sp_v;
  return info;
}

namespace {
bool arp_lookup(const std::string& iface, std::uint32_t ip, Mac& out) {
  std::ifstream f("/proc/net/arp");
  std::string line;
  std::getline(f, line);                           // header
  in_addr a{};
  a.s_addr = htonl(ip);
  char want[INET_ADDRSTRLEN];
  ::inet_ntop(AF_INET, &a, want, sizeof want);
  while (std::getline(f, line)) {
    std::istringstream ss(line);
    std::string addr, hw, flags, mac, mask, dev;
    ss >> addr >> hw >> flags >> mac >> mask >> dev;
    if (addr == want && dev == iface && (std::stoul(flags, nullptr, 16) & 0x2)) {
      out = parse_mac(mac);
      return true;
    }
  }
  return false;
}
}  // namespace

bool resolve_mac(const std::string& iface, std::uint32_t ip, Mac& out, int timeout_ms) {
  if (arp_lookup(iface, ip, out)) return true;
  // trigger ARP: one UDP datagram to the discard port, bound to the interface
  const int fd = ::socket(AF_INET, SOCK_DGRAM, 0);
  if (fd >= 0) {
    ::setsockopt(fd, SOL_SOCKET, SO_BINDTODEVICE, iface.c_str(), static_cast<socklen_t>(iface.size()));
    sockaddr_in to{};
    to.sin_family = AF_INET;
    to.sin_port = htons(9);
    to.sin_addr.s_addr = htonl(ip);
    const char b = 0;
    ::sendto(fd, &b, 1, MSG_DONTWAIT, reinterpret_cast<sockaddr*>(&to), sizeof to);
    ::close(fd);
  }
  for (int t = 0; t < timeout_ms; t += 50) {
    std::this_thread::sleep_for(std::chrono::milliseconds(50));
    if (arp_lookup(iface, ip, out)) return true;
  }
  return false;
}

// cBPF: IPv4, ID high byte = our tag, and (if given) destination in one of the subnets (at most 32)
std::vector<sock_filter> bpf_program(const std::vector<Cidr>& dst) {
  const std::size_t n = std::min<std::size_t>(dst.size(), 32);
  // layout: 0-3 checks, then 3 statements per subnet, then DROP, ACCEPT (no subnets: ACCEPT, DROP)
  const std::size_t drop = n ? 4 + 3 * n : 5, accept = n ? drop + 1 : 4;
  std::vector<sock_filter> p;
  auto jump = [&](std::uint32_t k, std::size_t jt, std::size_t jf) {
    const std::size_t at = p.size() + 1;
    p.push_back(sock_filter{BPF_JMP | BPF_JEQ | BPF_K, static_cast<std::uint8_t>(jt - at),
                            static_cast<std::uint8_t>(jf - at), k});
  };
  p.push_back(sock_filter{BPF_LD | BPF_H | BPF_ABS, 0, 0, 12});
  jump(0x0800, 2, drop);
  p.push_back(sock_filter{BPF_LD | BPF_B | BPF_ABS, 0, 0, 18});
  jump(kIdTag, 4, drop);
  for (std::size_t i = 0; i < n; ++i) {
    const std::uint32_t mask = dst[i].len == 0 ? 0 : ~std::uint32_t{0} << (32 - dst[i].len);
    p.push_back(sock_filter{BPF_LD | BPF_W | BPF_ABS, 0, 0, 30});
    p.push_back(sock_filter{BPF_ALU | BPF_AND | BPF_K, 0, 0, mask});
    jump(dst[i].net, accept, p.size() + 1);
  }
  const sock_filter ret_accept{BPF_RET | BPF_K, 0, 0, 0xffff}, ret_drop{BPF_RET | BPF_K, 0, 0, 0};
  if (n) { p.push_back(ret_drop); p.push_back(ret_accept); }
  else { p.push_back(ret_accept); p.push_back(ret_drop); }
  return p;
}

}  // namespace tgen::dp
