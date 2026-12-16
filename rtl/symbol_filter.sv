// symbol_filter: keeps the messages of the stocks on the watchlist and tells the order book
// which watchlist entry each one belongs to (docs/design_order_book.md, section 6.0).
//
//   itch_parser -> symbol_filter -> order_book_tob
//
// - The stock locate of every message is compared with every enabled watchlist entry in
//   parallel. On a match the message and the index of the entry go to the output register.
//   If two enabled entries hold the same locate, the lowest index wins.
// - No match: the message is dropped and filtered_count goes up. S and R messages are
//   always dropped (and counted): they carry no order and the book ignores them.
// - One message per cycle when the output is free, one cycle of latency. The ready rule is
//   the parser's: s_msg_ready = !m_msg_valid || m_msg_ready.
// - The watchlist (cfg_enable, cfg_locate) is static: set it before the first message and
//   hold it. Stock locates are assigned per day, so they come from the Stock Directory (R)
//   messages of the replay file.
module symbol_filter
  import itch_pkg::*;
#(
  parameter int unsigned N_SYMBOLS = BOOK_SYMBOLS,
  parameter int unsigned SYM_W     = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                               clk,
  input  logic                               rst,

  // Decoded messages in, from itch_parser
  input  itch_msg_t                          s_msg,
  input  logic                               s_msg_valid,
  output logic                               s_msg_ready,

  // Watched messages out, with their stock index, to order_book_tob
  output itch_msg_t                          m_msg,
  output logic [SYM_W-1:0]                   m_sym,
  output logic                               m_msg_valid,
  input  logic                               m_msg_ready,

  // Static watchlist
  input  logic [N_SYMBOLS-1:0]               cfg_enable,  // entry in use
  input  logic [N_SYMBOLS-1:0][LOCATE_W-1:0] cfg_locate,  // stock locate of each entry

  // Counter: messages dropped (stock not on the watchlist, or S / R), 32-bit saturating
  output logic [31:0]                        filtered_count
);

  // Output register: the matched message waiting for the book.
  itch_msg_t        m_msg_q;
  logic [SYM_W-1:0] m_sym_q;
  logic             m_msg_valid_q;

  // Watchlist match, combinational.
  logic [N_SYMBOLS-1:0] hit;        // entry i is enabled and holds this stock locate
  logic                 is_sys;     // S or R: never forwarded
  logic                 match;
  logic [SYM_W-1:0]     match_idx;  // lowest index with hit set

  logic                 accept;     // a message is taken from the parser this cycle
  logic                 keep_evt;   // ... and it is forwarded
  logic                 drop_evt;   // ... and it is dropped

  always_comb begin
    for (int i = 0; i < int'(N_SYMBOLS); i++) begin
      hit[i] = cfg_enable[i] && (cfg_locate[i] == s_msg.stock_locate);
    end
  end

  // Priority encoder: scanning from the top down, the last hit written is the lowest index.
  always_comb begin
    match_idx = '0;
    for (int i = int'(N_SYMBOLS) - 1; i >= 0; i--) begin
      if (hit[i]) match_idx = SYM_W'(i);
    end
  end

  assign is_sys   = (s_msg.msg_type == MSG_SYS_EVENT) || (s_msg.msg_type == MSG_STOCK_DIR);
  assign match    = (|hit) && !is_sys;

  assign s_msg_ready = !m_msg_valid_q || m_msg_ready;
  assign accept      = s_msg_valid && s_msg_ready;
  assign keep_evt    = accept && match;
  assign drop_evt    = accept && !match;

  assign m_msg       = m_msg_q;
  assign m_sym       = m_sym_q;
  assign m_msg_valid = m_msg_valid_q;

  // Output register. A new message may replace the one being taken in the same cycle.
  always_ff @(posedge clk) begin
    if (rst) begin
      m_msg_valid_q <= 1'b0;
      m_sym_q       <= '0;
    end else if (keep_evt) begin
      m_sym_q       <= match_idx;
      m_msg_valid_q <= 1'b1;
    end else if (m_msg_ready) begin
      m_msg_valid_q <= 1'b0;
    end
  end

  // The message loads on every accept; only m_msg_valid_q waits for the match. A dropped message
  // leaves a copy with valid low, which is safe: a beat is accepted only when the register is
  // empty or being taken this cycle.
  always_ff @(posedge clk) begin
    if (accept) m_msg_q <= s_msg;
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
