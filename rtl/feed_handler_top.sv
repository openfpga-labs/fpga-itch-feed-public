// feed_handler_top: the whole feed handler. MoldUDP64 packets come in on an AXI-Stream
// port; for every watched stock a bbo_t comes out whenever its best bid or best ask changes.
//
//   s_axis -> moldudp64_deframer -> itch_parser -> symbol_filter -> order_book_tob -> m_bbo
//
// Every link is valid/ready (AXI-Stream rules, docs/interface_spec.md section 1), so a
// block that cannot take a message stops the one before it. There is no FIFO between blocks.
// The watchlist (cfg_enable, cfg_locate) and the price window of each stock (cfg_base) are
// static: set them before the first packet and hold them.
module feed_handler_top
  import itch_pkg::*;
#(
  parameter int unsigned N_SYMBOLS   = BOOK_SYMBOLS,
  parameter int unsigned WINDOW_LOG2 = PRICE_WINDOW_LOG2,
  parameter int unsigned TICK        = PRICE_TICK,
  parameter int unsigned SETS_LOG2   = ORDER_SETS_LOG2,
  parameter int unsigned WAYS        = ORDER_WAYS,
  parameter int unsigned HASHED      = ORDER_HASHED,
  parameter int unsigned SYM_W       = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                                 clk,
  input  logic                                 rst,

  // MoldUDP64 packets in
  input  logic [AXIS_DATA_W-1:0]               s_axis_tdata,
  input  logic [AXIS_KEEP_W-1:0]               s_axis_tkeep,
  input  logic                                 s_axis_tvalid,
  input  logic                                 s_axis_tlast,
  output logic                                 s_axis_tready,

  // Static configuration
  input  logic [N_SYMBOLS-1:0]                 cfg_enable,  // watchlist entry in use
  input  logic [N_SYMBOLS-1:0][LOCATE_W-1:0]   cfg_locate,  // stock locate of each entry
  input  logic [N_SYMBOLS-1:0][PRICE_W-1:0]    cfg_base,    // price of tick 0 of each entry

  // One bbo_t per change of a best bid or best ask
  output bbo_t                                 m_bbo,
  output logic                                 m_bbo_valid,
  input  logic                                 m_bbo_ready,

  // Counters, 32 bits saturating (the deframer sequence number is 64 bits)
  output logic [63:0]                          dfr_expected_seq,
  output logic [31:0]                          dfr_gap_count,
  output logic [31:0]                          dfr_dup_count,
  output logic [31:0]                          dfr_err_count,
  output logic [31:0]                          dfr_session_err_count,
  output logic [31:0]                          par_unknown_count,
  output logic [31:0]                          par_len_err_count,
  output logic [31:0]                          flt_filtered_count,
  output logic [31:0]                          bk_miss_count,
  output logic [31:0]                          bk_table_full_count,
  output logic [31:0]                          bk_dup_count,
  output logic [31:0]                          bk_tbl_underflow_count,
  output logic [31:0]                          bk_outside_count,
  output logic [31:0]                          bk_subtick_count,
  output logic [31:0]                          bk_lvl_underflow_count
);

  // deframer -> parser: one ITCH message per AXI-Stream packet
  logic [AXIS_DATA_W-1:0] msg_tdata;
  logic [AXIS_KEEP_W-1:0] msg_tkeep;
  logic                   msg_tvalid;
  logic                   msg_tlast;
  logic                   msg_tready;

  // parser -> filter
  itch_msg_t              par_msg;
  logic                   par_valid;
  logic                   par_ready;

  // filter -> book
  itch_msg_t              flt_msg;
  logic [SYM_W-1:0]       flt_sym;
  logic                   flt_valid;
  logic                   flt_ready;

  moldudp64_deframer u_dfr (
    .clk, .rst,
    .s_axis_tdata, .s_axis_tkeep, .s_axis_tvalid, .s_axis_tlast, .s_axis_tready,
    .m_axis_tdata  (msg_tdata),
    .m_axis_tkeep  (msg_tkeep),
    .m_axis_tvalid (msg_tvalid),
    .m_axis_tlast  (msg_tlast),
    .m_axis_tready (msg_tready),
    .expected_seq      (dfr_expected_seq),
    .gap_count         (dfr_gap_count),
    .dup_count         (dfr_dup_count),
    .err_count         (dfr_err_count),
    .session_err_count (dfr_session_err_count)
  );

  itch_parser u_par (
    .clk, .rst,
    .s_axis_tdata  (msg_tdata),
    .s_axis_tkeep  (msg_tkeep),
    .s_axis_tvalid (msg_tvalid),
    .s_axis_tlast  (msg_tlast),
    .s_axis_tready (msg_tready),
    .m_msg         (par_msg),
    .m_msg_valid   (par_valid),
    .m_msg_ready   (par_ready),
    .unknown_count (par_unknown_count),
    .len_err_count (par_len_err_count)
  );

  symbol_filter #(.N_SYMBOLS(N_SYMBOLS)) u_flt (
    .clk, .rst,
    .s_msg        (par_msg),
    .s_msg_valid  (par_valid),
    .s_msg_ready  (par_ready),
    .m_msg        (flt_msg),
    .m_sym        (flt_sym),
    .m_msg_valid  (flt_valid),
    .m_msg_ready  (flt_ready),
    .cfg_enable,
    .cfg_locate,
    .filtered_count (flt_filtered_count)
  );

  order_book_tob #(
    .N_SYMBOLS(N_SYMBOLS), .WINDOW_LOG2(WINDOW_LOG2), .TICK(TICK), .SETS_LOG2(SETS_LOG2),
    .WAYS(WAYS), .HASHED(HASHED)
  ) u_book (
    .clk, .rst, .clear (1'b0),
    .s_msg       (flt_msg),
    .s_sym       (flt_sym),
    .s_msg_valid (flt_valid),
    .s_msg_ready (flt_ready),
    .cfg_base,
    .m_bbo, .m_bbo_valid, .m_bbo_ready,
    .miss_count          (bk_miss_count),
    .table_full_count    (bk_table_full_count),
    .dup_count           (bk_dup_count),
    .tbl_underflow_count (bk_tbl_underflow_count),
    .outside_count       (bk_outside_count),
    .subtick_count       (bk_subtick_count),
    .lvl_underflow_count (bk_lvl_underflow_count)
  );

endmodule
