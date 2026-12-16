// symbol_lookup: the filter of the full profile (docs/design_frontend.md, section 6.4).
//
//   itch_parser -> symbol_lookup -> order_book_tob
//
// Same job and same message-side ports as symbol_filter, but the watchlist is a RAM indexed
// by the stock locate instead of one comparator per entry, so it scales to every stock of the
// day (N_SYMBOLS = 9,216 in the full profile). symbol_filter is not changed and stays the
// filter of the fit profile.
//
// - RAM: 65,536 entries (one per stock locate), each {valid, stock index}. The write port
//   (lut_wr_*) comes from symbol_directory: one write per Stock Directory (R) message.
//   A write sets valid and overwrites the index, so the last write of a locate wins.
//   There is no way to clear an entry. The RAM is not swept by reset (docs/design_frontend.md
//   section 6.2: every stock that has messages in a day has its R message the same day, which
//   overwrites its entry); it is zero at power-up (initial values, which a block RAM
//   supports), so a locate that was never written is not on the watchlist.
// - A message is looked up in the cycle it is accepted. It is kept, with the stored index in
//   m_sym, if its entry is valid and it is not an S or R message. Otherwise it is dropped and
//   counted in filtered_count. S and R are always dropped.
// - A write in cycle t is seen by every message accepted in cycle t+1 or later. A message
//   accepted in cycle t does not see a write made in the same cycle t (the read gets the old
//   entry), and a message already accepted never sees a later write, even if it is waiting
//   inside the block.
// - Two stages: stage 1 holds the accepted message and the RAM output (the RAM read is
//   registered, as a block RAM needs); stage 2 is the output register. One message per cycle
//   when the output is free, and a latency of 2 cycles (symbol_filter has 1): a message
//   accepted in cycle t is on m_msg in cycle t+2.
// - Ready rule: s_msg_ready = !s1_valid || !m_msg_valid || m_msg_ready, that is, the block
//   stops the parser only when both stages are full and the output is not taken. It does not
//   depend on the data. With the output stalled the block takes two messages and then stops.
//   filtered_count counts a drop when the message leaves stage 1, one cycle after it was
//   accepted.
module symbol_lookup
  import itch_pkg::*;
#(
  parameter int unsigned N_SYMBOLS = BOOK_SYMBOLS,
  parameter int unsigned SYM_W     = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                    clk,
  input  logic                    rst,    // hard reset: everything, the counter included
  input  logic                    clear,  // day clear: the pipeline state only; the counter is kept

  // Decoded messages in, from itch_parser
  input  itch_msg_t               s_msg,
  input  logic                    s_msg_valid,
  output logic                    s_msg_ready,

  // Watched messages out, with their stock index, to order_book_tob
  output itch_msg_t               m_msg,
  output logic [SYM_W-1:0]        m_sym,
  output logic                    m_msg_valid,
  input  logic                    m_msg_ready,

  // Write port of the lookup RAM, from symbol_directory (idx must be below N_SYMBOLS)
  input  logic                    lut_wr_valid,
  input  logic [LOCATE_W-1:0]     lut_wr_locate,
  input  logic [SYM_W-1:0]        lut_wr_idx,

  // Counter: messages dropped (stock not in the table, or S / R), 32-bit saturating
  output logic [31:0]             filtered_count
);

  localparam int unsigned DEPTH = 1 << LOCATE_W;

  // Lookup RAM: {valid, stock index} per stock locate.
  logic [SYM_W:0] ram [DEPTH];

  initial begin
    for (int i = 0; i < int'(DEPTH); i++) ram[i] = '0;
  end

  // Stage 1: the accepted message and its RAM entry.
  itch_msg_t      s1_msg;
  logic [SYM_W:0] s1_word;
  logic           s1_valid;

  // Stage 2: the output register.
  itch_msg_t        m_msg_q;
  logic [SYM_W-1:0] m_sym_q;
  logic             m_msg_valid_q;

  logic out_free;   // stage 2 can take a message this cycle
  logic accept;     // a message is taken from the parser this cycle
  logic move;       // the message in stage 1 is kept or dropped this cycle
  logic is_sys;     // S or R: never forwarded
  logic keep_evt;
  logic drop_evt;

  assign out_free    = !m_msg_valid_q || m_msg_ready;
  assign s_msg_ready = !s1_valid || out_free;
  assign accept      = s_msg_valid && s_msg_ready;
  assign move        = s1_valid && out_free;

  assign is_sys   = (s1_msg.msg_type == MSG_SYS_EVENT) || (s1_msg.msg_type == MSG_STOCK_DIR);
  assign keep_evt = move && s1_word[SYM_W] && !is_sys;
  assign drop_evt = move && !(s1_word[SYM_W] && !is_sys);

  assign m_msg       = m_msg_q;
  assign m_sym       = m_sym_q;
  assign m_msg_valid = m_msg_valid_q;

  // RAM write and registered read. Both are in one block so that a read in the cycle of a
  // write to the same locate gets the old entry (read-first), as a block RAM does.
  always_ff @(posedge clk) begin
    if (lut_wr_valid) ram[lut_wr_locate] <= {1'b1, lut_wr_idx};
    if (accept) begin
      s1_msg  <= s_msg;
      s1_word <= ram[s_msg.stock_locate];
    end
  end

  always_ff @(posedge clk) begin
    if (rst || clear) begin
      s1_valid <= 1'b0;
    end else if (accept) begin
      s1_valid <= 1'b1;
    end else if (move) begin
      s1_valid <= 1'b0;
    end
  end

  // Output register. A new message may replace the one being taken in the same cycle.
  always_ff @(posedge clk) begin
    if (rst || clear) begin
      m_msg_valid_q <= 1'b0;
      m_sym_q       <= '0;
    end else if (keep_evt) begin
      m_msg_q       <= s1_msg;
      m_sym_q       <= s1_word[SYM_W-1:0];
      m_msg_valid_q <= 1'b1;
    end else if (m_msg_ready) begin
      m_msg_valid_q <= 1'b0;
    end
  end

  // Saturating 32-bit counter.
  always_ff @(posedge clk) begin
    if (rst) begin
      filtered_count <= '0;
    end else if (drop_evt && (filtered_count != 32'hFFFF_FFFF)) begin
      filtered_count <= filtered_count + 1'b1;
    end
  end

endmodule
