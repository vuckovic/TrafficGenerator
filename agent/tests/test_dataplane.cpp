// SPDX-License-Identifier: MIT
#include <gtest/gtest.h>

#include <map>

#include "tgen/dataplane.hpp"

using namespace tgen::dp;

namespace {

TrafficSpec spec(int tcp, int udp, int icmp) {
  TrafficSpec s;
  s.node = 3;
  s.src_mac = parse_mac("02:00:00:00:00:03");
  s.dst_mac = parse_mac("02:00:00:00:00:10");
  s.src = {parse_cidr("198.18.0.0/16")};
  s.dst = {parse_cidr("198.19.0.0/24"), parse_cidr("198.19.1.0/24")};
  s.pct_tcp = tcp;
  s.pct_udp = udp;
  s.pct_icmp = icmp;
  s.flows = 64;
  s.payload = Payload::Random;
  return s;
}

std::uint32_t get32(const std::uint8_t* p) {
  return (std::uint32_t{p[0]} << 24) | (std::uint32_t{p[1]} << 16) | (std::uint32_t{p[2]} << 8) | p[3];
}

// verifies the IPv4 header and L4 checksums of a frame we built
void check_frame(const std::uint8_t* f, int wire) {
  const int len = wire - kFcs;
  const std::uint8_t* ip = f + 14;
  ASSERT_EQ(((ip[2] << 8) | ip[3]), len - 14);
  EXPECT_EQ(csum_fold(csum_add(0, ip, 20)), 0) << "IPv4 header checksum";
  const int l4_len = len - 34;
  const std::uint8_t proto = ip[9];
  std::uint32_t s = 0;
  if (proto != 1) {
    std::uint8_t ph[12] = {ip[12], ip[13], ip[14], ip[15], ip[16], ip[17], ip[18], ip[19], 0, proto,
                           static_cast<std::uint8_t>(l4_len >> 8), static_cast<std::uint8_t>(l4_len)};
    s = csum_add(0, ph, 12);
  }
  s = csum_add(s, ip + 20, static_cast<std::size_t>(l4_len));
  EXPECT_EQ(csum_fold(s), 0) << "L4 checksum, proto " << int(proto) << ", frame " << wire;
}

// minimal cBPF interpreter for the opcodes bpf_program() uses
std::uint32_t run_bpf(const std::vector<sock_filter>& p, const std::uint8_t* d, std::size_t n) {
  std::uint32_t A = 0;
  for (std::size_t pc = 0; pc < p.size(); ++pc) {
    const auto& i = p[pc];
    switch (i.code) {
      case BPF_LD | BPF_H | BPF_ABS: if (i.k + 2 > n) return 0; A = (d[i.k] << 8) | d[i.k + 1]; break;
      case BPF_LD | BPF_B | BPF_ABS: if (i.k + 1 > n) return 0; A = d[i.k]; break;
      case BPF_LD | BPF_W | BPF_ABS: if (i.k + 4 > n) return 0; A = get32(d + i.k); break;
      case BPF_ALU | BPF_AND | BPF_K: A &= i.k; break;
      case BPF_JMP | BPF_JEQ | BPF_K: pc += (A == i.k) ? i.jt : i.jf; break;
      case BPF_RET | BPF_K: return i.k;
      default: ADD_FAILURE() << "opcode " << i.code; return 0;
    }
  }
  ADD_FAILURE() << "fell off the program";
  return 0;
}

}  // namespace

TEST(DataPlane, ParsesRatesSubnetsMacs) {
  EXPECT_DOUBLE_EQ(parse_rate_bps("190M"), 190e6);
  EXPECT_DOUBLE_EQ(parse_rate_bps("1G"), 1e9);
  EXPECT_DOUBLE_EQ(parse_rate_bps("900000k"), 9e8);
  EXPECT_THROW(parse_rate_bps("fast"), std::invalid_argument);
  const Cidr c = parse_cidr("198.19.7.9/16");
  EXPECT_EQ(c.net, 0xc6130000u);
  EXPECT_EQ(c.size(), 65536u);
  EXPECT_TRUE(c.overlaps(parse_cidr("198.19.200.0/24")));
  EXPECT_FALSE(c.overlaps(parse_cidr("10.100.0.0/24")));
  EXPECT_THROW(parse_cidr("198.19.0.0/33"), std::invalid_argument);
  EXPECT_EQ(format_mac(parse_mac("2c:cf:67:0A:0b:0c")), "2c:cf:67:0a:0b:0c");
}

TEST(DataPlane, ChecksumsValidForEveryProtocolAndSize) {
  for (auto [t, u, i] : {std::tuple{100, 0, 0}, {0, 100, 0}, {0, 0, 100}}) {
    for (int size : {64, 65, 594, 1517, 1518}) {
      TrafficSpec s = spec(t, u, i);
      s.size_mode = SizeMode::Fixed;
      s.size_lo = size;
      FrameBuilder fb(s, 0, s.flows);
      std::uint8_t buf[2048];
      for (int k = 0; k < 5; ++k) {
        const int w = fb.next(buf, 123456u + static_cast<unsigned>(k));
        ASSERT_EQ(w, size);
        check_frame(buf, w);
      }
    }
  }
}

TEST(DataPlane, ImixCycleAndMean) {
  TrafficSpec s = spec(60, 35, 5);
  FrameBuilder fb(s, 0, s.flows);
  std::map<int, int> n;
  for (int k = 0; k < 1200; ++k) n[fb.next_size()]++;
  EXPECT_EQ(n[64], 700);
  EXPECT_EQ(n[594], 400);
  EXPECT_EQ(n[1518], 100);
  EXPECT_NEAR(fb.mean_frame(), 361.83, 0.01);
}

TEST(DataPlane, MarkerRoundTripAndSeqPerFlow) {
  TrafficSpec s = spec(60, 35, 5);
  FrameBuilder fb(s, 100, s.flows);
  std::uint8_t buf[2048];
  std::map<int, std::uint32_t> next_seq;
  for (int k = 0; k < 3 * s.flows; ++k) {
    const int w = fb.next(buf, 777u + static_cast<unsigned>(k));
    Marker m;
    ASSERT_TRUE(decode(buf, static_cast<std::size_t>(w - kFcs), m));
    EXPECT_EQ(m.node, 3);
    EXPECT_EQ(m.tx_us, 777u + static_cast<unsigned>(k));
    EXPECT_GE(m.flow, 100);
    EXPECT_LT(m.flow, 100 + s.flows);
    EXPECT_EQ(m.group, m.flow % 2);                    // one group per destination subnet
    EXPECT_EQ(m.seq, next_seq[m.flow]++);
    // the destination address is in the group's subnet
    EXPECT_TRUE(s.dst[static_cast<std::size_t>(m.group)].contains(get32(buf + 30)));
  }
}

TEST(DataPlane, SeqTrackerCountsGapsAndLateFrames) {
  SeqTracker t;
  std::uint64_t lost = 0, late = 0;
  for (std::uint32_t q : {0u, 1u, 2u, 5u, 6u}) t.on(1, 7, q, lost, late);   // 3, 4 missing
  EXPECT_EQ(lost, 2u);
  t.on(1, 7, 3, lost, late);                                              // 3 arrives late
  EXPECT_EQ(lost, 1u);
  EXPECT_EQ(late, 1u);
  t.on(2, 7, 4, lost, late);                                              // other node: first frame seq 4
  EXPECT_EQ(lost, 5u);
  EXPECT_EQ(t.expected(1), 7u);
  EXPECT_EQ(t.expected(2), 5u);
}

TEST(DataPlane, LatencyQuantiles) {
  LatencyHist h;
  for (int i = 1; i <= 1000; ++i) h.add(i);
  h.add(-5);
  EXPECT_EQ(h.negative(), 1u);
  EXPECT_NEAR(h.quantile(0.5), 500, 40);
  EXPECT_NEAR(h.quantile(0.99), 990, 70);
  EXPECT_EQ(h.max(), 1000);
}

TEST(DataPlane, ShapeFactors) {
  ShapeSpec s;
  s.ramp_up_s = 5;
  EXPECT_DOUBLE_EQ(s.factor(2.5), 0.5);
  EXPECT_DOUBLE_EQ(s.factor(10), 1.0);
  s.ramp_up_s = 0;
  s.shape = Shape::OnOff;
  s.on_ms = 100;
  s.off_ms = 300;
  EXPECT_DOUBLE_EQ(s.factor(0.05), 1.0);
  EXPECT_DOUBLE_EQ(s.factor(0.2), 0.0);
  s.shape = Shape::Ramp;
  s.ramp_from = 0.2;
  s.ramp_to = 1.0;
  s.ramp_s = 10;
  EXPECT_NEAR(s.factor(5), 0.6, 1e-9);
}

TEST(DataPlane, BpfAcceptsOnlyOurFramesToTheSubnets) {
  TrafficSpec s = spec(60, 35, 5);
  FrameBuilder fb(s, 0, s.flows);
  std::uint8_t buf[2048];
  const int w = fb.next(buf, 1);
  const auto len = static_cast<std::size_t>(w - kFcs);
  EXPECT_NE(run_bpf(bpf_program({}), buf, len), 0u);
  EXPECT_NE(run_bpf(bpf_program(s.dst), buf, len), 0u);
  EXPECT_NE(run_bpf(bpf_program({parse_cidr("203.0.113.0/24"), parse_cidr("198.19.0.0/16")}), buf, len), 0u);
  EXPECT_EQ(run_bpf(bpf_program({parse_cidr("203.0.113.0/24")}), buf, len), 0u);
  buf[18] = 0x12;                                    // not our IPv4 ID tag
  EXPECT_EQ(run_bpf(bpf_program({}), buf, len), 0u);
  buf[18] = kIdTag;
  buf[13] = 0xdd;                                    // not IPv4
  EXPECT_EQ(run_bpf(bpf_program({}), buf, len), 0u);
}

TEST(DataPlane, RejectsBadSpecs) {
  TrafficSpec s = spec(50, 30, 10);                  // 90 %
  EXPECT_THROW(FrameBuilder(s, 0, 10), std::invalid_argument);
  s = spec(60, 35, 5);
  s.size_mode = SizeMode::Fixed;
  s.size_lo = 40;
  EXPECT_THROW(FrameBuilder(s, 0, 10), std::invalid_argument);
}

// ---- P6c: traffic job JSON (PUT /v1/traffic)
#include "tgen/dp_job.hpp"

TEST(TrafficJob, SenderSpecFromJson) {
  const auto j = nlohmann::json::parse(R"({"run_id":"r-1","role":"send","duration_s":600,
    "send":{"rate_l1_bps":190e6,"next_hop":"10.100.0.16","size":"64-1518","mix":[0,100,0],
            "dst":["198.19.0.0/17","198.19.128.0/17"],"flows":500,"dscp":46,"ttl":32,
            "shape":"onoff:200/50","ramp_up_s":0,"threads":1,"sport":"2000-3000","dports":[53]}})");
  const auto s = tgen::dp::job_from_json(j, "eth0", 3);
  EXPECT_EQ(s.role, "send");
  EXPECT_EQ(s.iface, "eth0");
  EXPECT_EQ(s.tx.spec.node, 3);
  EXPECT_DOUBLE_EQ(s.tx.rate_bps_l1, 190e6);
  EXPECT_EQ(s.next_hop, "10.100.0.16");
  EXPECT_EQ(s.tx.spec.size_mode, tgen::dp::SizeMode::Range);
  EXPECT_EQ(s.tx.spec.pct_udp, 100);
  EXPECT_EQ(s.tx.spec.dst.size(), 2u);
  EXPECT_EQ(s.tx.spec.dscp, 46);
  EXPECT_EQ(s.tx.spec.ttl, 32);
  EXPECT_EQ(s.tx.shape.shape, tgen::dp::Shape::OnOff);
  EXPECT_EQ(s.tx.shape.on_ms, 200);
  EXPECT_EQ(s.tx.spec.sport_lo, 2000);
  EXPECT_EQ(s.tx.cores.size(), 1u);
}

TEST(TrafficJob, SinkSpecFromJson) {
  const auto j = nlohmann::json::parse(R"({"role":"sink","iface":"eth1","sink":{"dst":"any","threads":2,"bin_ms":50}})");
  const auto s = tgen::dp::job_from_json(j, "eth0", 6);
  EXPECT_EQ(s.iface, "eth1");
  EXPECT_TRUE(s.rx.dst.empty());
  EXPECT_EQ(s.rx.threads, 2);
  EXPECT_EQ(s.rx.bin_ms, 50);
}

TEST(TrafficJob, RejectsUnsafeOrBadSpecs) {
  using tgen::dp::job_from_json;
  auto bad = [](const char* txt) { return nlohmann::json::parse(txt); };
  // lab subnet as destination (spec §10.1)
  EXPECT_THROW(job_from_json(bad(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16","dst":"10.100.0.0/25"}})"), "eth0", 1),
               std::invalid_argument);
  // both rates
  EXPECT_THROW(job_from_json(bad(R"({"role":"send","send":{"rate_l1_bps":1e8,"rate_pps":1000,"next_hop":"10.100.0.16"}})"), "eth0", 1),
               std::invalid_argument);
  // mix not 100
  EXPECT_THROW(job_from_json(bad(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16","mix":[50,40,5]}})"), "eth0", 1),
               std::invalid_argument);
  // dscp, ttl, size out of range
  EXPECT_THROW(job_from_json(bad(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16","dscp":64}})"), "eth0", 1),
               std::invalid_argument);
  EXPECT_THROW(job_from_json(bad(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16","ttl":0}})"), "eth0", 1),
               std::invalid_argument);
  EXPECT_THROW(job_from_json(bad(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16","size":40}})"), "eth0", 1),
               std::invalid_argument);
  EXPECT_THROW(job_from_json(bad(R"({"role":"router"})"), "eth0", 1), std::invalid_argument);
}

// ---- P6d: destination groups = receiving router
TEST(DataPlane, DstGroupTagsEachPrefixWithItsRouter) {
  TrafficSpec s = spec(0, 100, 0);
  s.dst = {parse_cidr("10.1.0.0/24"), parse_cidr("10.2.0.0/24"), parse_cidr("10.1.1.0/24"), parse_cidr("10.2.1.0/24")};
  s.dst_group = {1, 2, 1, 2};
  FrameBuilder fb(s, 0, s.flows);
  std::uint8_t buf[2048];
  std::map<int, int> per_group;
  for (int k = 0; k < 4 * s.flows; ++k) {
    const int w = fb.next(buf, 1u);
    Marker m;
    ASSERT_TRUE(decode(buf, static_cast<std::size_t>(w - kFcs), m));
    const std::uint32_t d = get32(buf + 30);
    EXPECT_EQ(m.group, (d >> 16) & 0xff) << "group must be the router of the prefix";
    per_group[m.group]++;
  }
  EXPECT_EQ(per_group.size(), 2u);
  EXPECT_EQ(per_group[1], per_group[2]);
  s.dst_group = {1, 2};
  EXPECT_THROW(FrameBuilder(s, 0, 10), std::invalid_argument);
}

TEST(TrafficJob, DstGroupFromJson) {
  using tgen::dp::job_from_json;
  const auto j = nlohmann::json::parse(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.200",
    "dst":["10.1.0.0/24","10.2.0.0/24"],"dst_group":[1,2]}})");
  const auto s = job_from_json(j, "eth0", 2);
  ASSERT_EQ(s.tx.spec.dst_group.size(), 2u);
  EXPECT_EQ(s.tx.spec.dst_group[1], 2);
  EXPECT_THROW(job_from_json(nlohmann::json::parse(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.200",
    "dst":["10.1.0.0/24","10.2.0.0/24"],"dst_group":[1]}})"), "eth0", 2), std::invalid_argument);
  EXPECT_THROW(job_from_json(nlohmann::json::parse(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.200",
    "dst":["10.1.0.0/24"],"dst_group":[70000]}})"), "eth0", 2), std::invalid_argument);
}

// ---- P6e: BGP stateless
#include "tgen/bgp.hpp"

TEST(DataPlane, BgpStatelessSegmentsCarryWholeMessagesInOrder) {
  TrafficSpec s = spec(60, 35, 5);
  s.bgp.on = true;
  s.flows = 8;
  FrameBuilder fb(s, 0, s.flows);
  std::uint8_t buf[2048];
  std::map<int, std::uint32_t> next_tcp, next_seq;
  std::map<int, tgen::bgp::StreamParser> streams;
  std::map<int, int> types;
  for (int k = 0; k < 2000; ++k) {
    const int w = fb.next(buf, 1000u + static_cast<unsigned>(k));
    ASSERT_GE(w, kMinFrame);
    ASSERT_LE(w, kMaxFrame);
    check_frame(buf, w);
    const std::uint8_t* ip = buf + 14;
    const std::uint8_t* tcp = ip + 20;
    EXPECT_EQ(ip[9], 6);
    EXPECT_EQ(((tcp[2] << 8) | tcp[3]), 179);
    EXPECT_EQ(tcp[12] >> 4, 8);
    Marker m;
    ASSERT_TRUE(decode(buf, static_cast<std::size_t>(w - kFcs), m));
    EXPECT_EQ(m.tx_us, 1000u + static_cast<unsigned>(k));
    EXPECT_EQ(m.seq, next_seq[m.flow]++);
    const std::uint32_t tseq = get32(tcp + 4);
    const int plen = ((ip[2] << 8) | ip[3]) - 20 - 32;
    if (next_tcp.count(m.flow)) {
      EXPECT_EQ(tseq, next_tcp[m.flow]) << "stream continues where it left off";
    }
    next_tcp[m.flow] = tseq + static_cast<std::uint32_t>(plen);
    auto& sp = streams[m.flow];
    sp.feed(std::span<const std::uint8_t>(tcp + 32, static_cast<std::size_t>(plen)));
    auto msg = sp.next();
    ASSERT_TRUE(msg.has_value()) << "one whole message per segment";
    EXPECT_EQ(sp.buffered(), 0u);
    types[static_cast<int>(msg->type)]++;
    if (msg->type == tgen::bgp::MsgType::Update) {
      const auto u = tgen::bgp::decode_update(msg->body, true);
      EXPECT_TRUE(u.nlri.size() == 10 || u.withdrawn.size() == 10);
    }
  }
  // 70/20/8/1/1 of 2000 frames: announce and withdraw are both UPDATE
  EXPECT_EQ(types[2], 1800);
  EXPECT_EQ(types[4], 160);
  EXPECT_EQ(types[1], 20);
  EXPECT_EQ(types[3], 20);
  EXPECT_GT(fb.mean_frame(), 80);
}

TEST(TrafficJob, BgpStatelessFromJson) {
  using tgen::dp::job_from_json;
  const auto j = nlohmann::json::parse(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16","mode":"bgp",
    "bgp":{"mix":[50,30,10,5,5],"per_update":100}}})");
  const auto s = job_from_json(j, "eth0", 2);
  EXPECT_TRUE(s.tx.spec.bgp.on);
  EXPECT_EQ(s.tx.spec.bgp.per_update, 100);
  EXPECT_EQ(s.tx.spec.bgp.pct_open, 5);
  EXPECT_THROW(job_from_json(nlohmann::json::parse(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16",
    "mode":"bgp","bgp":{"per_update":400}}})"), "eth0", 2), std::invalid_argument);
  EXPECT_THROW(job_from_json(nlohmann::json::parse(R"({"role":"send","send":{"rate_l1_bps":1e8,"next_hop":"10.100.0.16",
    "mode":"bgp","bgp":{"mix":[50,50,10,0,0]}}})"), "eth0", 2), std::invalid_argument);
}
