// Test stand-in for rtl/symbol_filter.sv: the behaviour of docs/design_order_book.md,
// section 6.0. No longer the default in tb/Makefile; kept so the path can still be run with it
// (make BLOCK=top FILTER=<repo>/tb/stubs/symbol_filter.sv).
module symbol_filter
  import itch_pkg::*;
#(
  parameter int unsigned N_SYMBOLS = BOOK_SYMBOLS,
  parameter int unsigned SYM_W     = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                               clk,
  input  logic                               rst,
  input  itch_msg_t                          s_msg,
  input  logic                               s_msg_valid,
  output logic                               s_msg_ready,
  output itch_msg_t                          m_msg,
  output logic [SYM_W-1:0]                   m_sym,
  output logic                               m_msg_valid,
  input  logic                               m_msg_ready,
  input  logic [N_SYMBOLS-1:0]               cfg_enable,
  input  logic [N_SYMBOLS-1:0][LOCATE_W-1:0] cfg_locate,
  output logic [31:0]                        filtered_count
);
  logic             match;
  logic [SYM_W-1:0] idx;

  always_comb begin
    match = 1'b0;
    idx   = '0;
    for (int i = int'(N_SYMBOLS) - 1; i >= 0; i--) begin   // the lowest index wins
      if (cfg_enable[i] && cfg_locate[i] == s_msg.stock_locate) begin
        match = 1'b1;
        idx   = SYM_W'(i);
      end
    end
    if (s_msg.msg_type == MSG_SYS_EVENT || s_msg.msg_type == MSG_STOCK_DIR) match = 1'b0;
  end

  assign s_msg_ready = !m_msg_valid || m_msg_ready;

  always_ff @(posedge clk) begin
    if (rst) begin
      m_msg_valid    <= 1'b0;
      filtered_count <= '0;
    end else begin
      if (m_msg_ready) m_msg_valid <= 1'b0;
      if (s_msg_valid && s_msg_ready) begin
        if (match) begin
          m_msg       <= s_msg;
          m_sym       <= idx;
          m_msg_valid <= 1'b1;
        end else if (filtered_count != 32'hFFFFFFFF) begin
          filtered_count <= filtered_count + 32'd1;
        end
      end
    end
  end
endmodule
