// Fast driver for system_top (Verilator, no cocotb): streams Ethernet frames from a file into the
// design, compares every output frame with an expected-frame file, and reads the 29 counters
// through the register bus. Used by scripts/sys_replay.py (make fast-driver).
//
//   sys_driver --cfg cfg.bin --frames frames.bin --expect expected.bin [--stall PCT] [--seed N]
//              [--idle CYCLES] [--max-cycles N] [--gap CYCLES] [--trace FILE]
//   --total-frames N: number of input frames in the file; the progress lines then show percent and ETA
//   --gap N:     N idle cycles after every input frame (the pipeline drains between frames)
//   --trace F:   writes one line per input frame ("in K first last": cycles of its first and last
//                accepted beat) and per output frame ("out K first": cycle of its first beat)
//
// cfg.bin:      records of 8 bytes, little endian: u32 word address, u32 data (register writes, in order)
// frames.bin:   records of u32 length, then that many bytes of one Ethernet frame (no FCS)
// expected.bin: the expected output frames, 66 bytes each, back to back
//
// Prints one line "key=value ..." with out_frames, expect_frames, mismatches, first_mismatch,
// cycles and c0 .. c28 (the counters, in the order of config/counters.txt). Exit code 0 only if
// the output frames equal the expected ones.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <chrono>
#include <vector>

#include "Vsystem_top.h"
#include "verilated.h"

static const int OUT_FRAME = 66;
static const int N_COUNTERS = 29;

static uint64_t rng_state = 1;
static inline uint32_t rnd() {            // xorshift64*, enough for back-pressure
  rng_state ^= rng_state >> 12;
  rng_state ^= rng_state << 25;
  rng_state ^= rng_state >> 27;
  return (uint32_t)((rng_state * 0x2545F4914F6CDD1DULL) >> 32);
}

struct Sim {
  Vsystem_top* t;
  uint64_t cycles = 0;
  uint32_t stall_pct = 0;                 // percent of cycles with m_axis_tready low

  // Output frame checking
  FILE* expect = nullptr;
  std::vector<uint8_t> cur;
  uint64_t out_frames = 0, mismatches = 0, first_mismatch = UINT64_MAX;
  uint64_t expect_bytes = 0;
  bool short_expect = false;
  std::vector<uint64_t> out_first;        // cycle of the first beat of every output frame

  void check_frame() {
    uint8_t want[OUT_FRAME];
    size_t n = fread(want, 1, OUT_FRAME, expect);
    bool ok = (n == OUT_FRAME) && cur.size() == OUT_FRAME && memcmp(want, cur.data(), OUT_FRAME) == 0;
    if (n != OUT_FRAME) short_expect = true;
    if (!ok) {
      if (mismatches == 0) first_mismatch = out_frames;
      if (mismatches < 3) {
        fprintf(stderr, "mismatch at output frame %llu (got %zu bytes)\n got:",
                (unsigned long long)out_frames, cur.size());
        for (uint8_t b : cur) fprintf(stderr, " %02x", b);
        fprintf(stderr, "\n want:");
        for (size_t i = 0; i < n; i++) fprintf(stderr, " %02x", want[i]);
        fprintf(stderr, "\n");
      }
      mismatches++;
    }
    out_frames++;
    cur.clear();
  }

  // One clock cycle. Inputs are already set. Samples the handshakes before the rising edge.
  // Returns true if the input beat (if any) was accepted this cycle.
  bool cycle() {
    t->m_axis_tready = (stall_pct == 0) || ((rnd() % 100) >= stall_pct);
    t->clk = 0;
    t->eval();
    bool in_acc = t->s_axis_tvalid && t->s_axis_tready;
    if (t->m_axis_tvalid && t->m_axis_tready) {
      uint64_t d = t->m_axis_tdata;
      int n = __builtin_popcount(t->m_axis_tkeep);
      if (cur.empty()) out_first.push_back(cycles);
      for (int i = 0; i < n; i++) cur.push_back((uint8_t)(d >> (8 * i)));
      if (t->m_axis_tlast) check_frame();
    }
    t->clk = 1;
    t->eval();
    cycles++;
    return in_acc;
  }

  void write_reg(uint32_t addr, uint32_t data) {
    t->cfg_wr_valid = 1;
    t->cfg_wr_addr = addr;
    t->cfg_wr_data = data;
    cycle();
    t->cfg_wr_valid = 0;
  }

  uint32_t read_reg(uint32_t addr) {
    t->cfg_rd_valid = 1;
    t->cfg_rd_addr = addr;
    cycle();
    t->cfg_rd_valid = 0;
    t->clk = 0;                             // the answer is valid in the cycle after the request
    t->eval();
    uint32_t v = t->cfg_rd_data;
    if (!t->cfg_rd_data_valid) fprintf(stderr, "read of %x: data not valid\n", addr);
    cycle();
    return v;
  }
};

int main(int argc, char** argv) {
  Verilated::commandArgs(argc, argv);
  std::string cfg_path, frames_path, expect_path;
  uint64_t idle = 200000, max_cycles = 0, gap = 0, total_frames = 0;
  std::string trace_path;
  Sim s;
  for (int i = 1; i < argc; i++) {
    std::string a = argv[i];
    auto next = [&]() -> const char* { return (i + 1 < argc) ? argv[++i] : ""; };
    if (a == "--cfg") cfg_path = next();
    else if (a == "--frames") frames_path = next();
    else if (a == "--expect") expect_path = next();
    else if (a == "--stall") s.stall_pct = atoi(next());
    else if (a == "--seed") rng_state = strtoull(next(), nullptr, 10) * 2654435761ULL + 1;
    else if (a == "--idle") idle = strtoull(next(), nullptr, 10);
    else if (a == "--max-cycles") max_cycles = strtoull(next(), nullptr, 10);
    else if (a == "--gap") gap = strtoull(next(), nullptr, 10);
    else if (a == "--total-frames") total_frames = strtoull(next(), nullptr, 10);
    else if (a == "--trace") trace_path = next();
  }
  if (cfg_path.empty() || frames_path.empty() || expect_path.empty()) {
    fprintf(stderr, "usage: sys_driver --cfg F --frames F --expect F [--stall PCT] [--seed N] [--idle N]\n");
    return 2;
  }
  FILE* fc = fopen(cfg_path.c_str(), "rb");
  FILE* ff = fopen(frames_path.c_str(), "rb");
  s.expect = fopen(expect_path.c_str(), "rb");
  if (!fc || !ff || !s.expect) { fprintf(stderr, "cannot open an input file\n"); return 2; }
  static char buf1[1 << 20], buf2[1 << 20];
  setvbuf(ff, buf1, _IOFBF, sizeof buf1);
  setvbuf(s.expect, buf2, _IOFBF, sizeof buf2);
  fseek(s.expect, 0, SEEK_END);
  s.expect_bytes = (uint64_t)ftell(s.expect);
  fseek(s.expect, 0, SEEK_SET);
  uint64_t expect_frames = s.expect_bytes / OUT_FRAME;

  s.t = new Vsystem_top;
  Vsystem_top* t = s.t;
  t->rst = 1;
  t->s_axis_tvalid = 0; t->s_axis_tlast = 0; t->s_axis_tdata = 0; t->s_axis_tkeep = 0;
  t->m_axis_tready = 1;
  t->cfg_wr_valid = 0; t->cfg_rd_valid = 0; t->cfg_wr_addr = 0; t->cfg_wr_data = 0; t->cfg_rd_addr = 0;
  for (int i = 0; i < 4; i++) s.cycle();
  t->rst = 0;
  s.cycle();

  uint32_t rec[2];
  while (fread(rec, 4, 2, fc) == 2) s.write_reg(rec[0], rec[1]);

  // stream the frames
  std::vector<uint8_t> frame;
  uint64_t frames_in = 0;
  bool done = false;
  auto t_start = std::chrono::steady_clock::now();
  std::vector<uint64_t> in_first, in_last;                // only filled with --trace
  while (!done) {
    uint32_t len;
    if (fread(&len, 4, 1, ff) != 1) break;
    frame.resize(len);
    if (len && fread(frame.data(), 1, len, ff) != len) { fprintf(stderr, "frames file cut short\n"); return 2; }
    for (uint32_t off = 0; off < len; off += 8) {
      uint32_t n = (len - off < 8) ? (len - off) : 8;
      uint64_t d = 0;
      for (uint32_t i = 0; i < n; i++) d |= (uint64_t)frame[off + i] << (8 * i);
      t->s_axis_tdata = d;
      t->s_axis_tkeep = (uint8_t)((1u << n) - 1);
      t->s_axis_tlast = (off + 8 >= len);
      t->s_axis_tvalid = 1;
      while (!s.cycle()) {
        if (max_cycles && s.cycles > max_cycles) { done = true; break; }
      }
      if (done) break;
      if (!trace_path.empty()) {
        if (off == 0) in_first.push_back(s.cycles - 1);
        if (off + 8 >= len) in_last.push_back(s.cycles - 1);
      }
    }
    t->s_axis_tvalid = 0;
    t->s_axis_tlast = 0;
    for (uint64_t g = 0; g < gap; g++) s.cycle();
    frames_in++;
    if (frames_in % 20000 == 0) {
      double el = std::chrono::duration<double>(std::chrono::steady_clock::now() - t_start).count();
      if (total_frames)
        fprintf(stderr, "frames %llu of %llu (%.1f%%) cycles %llu out %llu mismatches %llu elapsed %.0f s eta %.0f s\n",
                (unsigned long long)frames_in, (unsigned long long)total_frames, 100.0 * frames_in / total_frames,
                (unsigned long long)s.cycles, (unsigned long long)s.out_frames, (unsigned long long)s.mismatches,
                el, el * (double)(total_frames - frames_in) / (double)frames_in);
      else
        fprintf(stderr, "frames %llu cycles %llu out %llu mismatches %llu elapsed %.0f s\n", (unsigned long long)frames_in,
                (unsigned long long)s.cycles, (unsigned long long)s.out_frames, (unsigned long long)s.mismatches, el);
      fflush(stderr);
    }
  }
  t->s_axis_tvalid = 0;

  // wait for the last outputs, then a little more to catch frames that should not be there
  uint64_t quiet = 0, last = s.out_frames;
  while ((s.out_frames < expect_frames || quiet < 2000) && quiet < idle) {
    s.cycle();
    if (s.out_frames != last) { last = s.out_frames; quiet = 0; } else quiet++;
  }
  if (!trace_path.empty()) {
    FILE* ft = fopen(trace_path.c_str(), "w");
    for (size_t k = 0; k < in_first.size() && k < in_last.size(); k++)
      fprintf(ft, "in %zu %llu %llu\n", k, (unsigned long long)in_first[k], (unsigned long long)in_last[k]);
    for (size_t k = 0; k < s.out_first.size(); k++)
      fprintf(ft, "out %zu %llu\n", k, (unsigned long long)s.out_first[k]);
    fclose(ft);
  }
  uint32_t c[N_COUNTERS];
  for (int k = 0; k < N_COUNTERS; k++) c[k] = s.read_reg(0x400 + k);

  bool ok = s.mismatches == 0 && s.out_frames == expect_frames && !s.short_expect;
  printf("result=%s frames_in=%llu out_frames=%llu expect_frames=%llu mismatches=%llu first_mismatch=%lld cycles=%llu",
         ok ? "PASS" : "FAIL", (unsigned long long)frames_in, (unsigned long long)s.out_frames,
         (unsigned long long)expect_frames, (unsigned long long)s.mismatches,
         s.first_mismatch == UINT64_MAX ? -1LL : (long long)s.first_mismatch, (unsigned long long)s.cycles);
  for (int k = 0; k < N_COUNTERS; k++) printf(" c%d=%u", k, c[k]);
  printf("\n");
  delete t;
  return ok ? 0 : 1;
}
