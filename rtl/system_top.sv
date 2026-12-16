// system_top: Ethernet frames in, Ethernet frames (one bbo_t each) out, and a register bus.
// docs/design_frontend.md section 8.
//
//   s_axis -> eth_ip_udp_rx -> moldudp64_deframer -> itch_parser -> filter -> order_book_tob
//                                    |                                ^              |
//                                    +-> deframer_tap -> symbol_directory             v
//                                    |         |                              bbo_udp_tx -> m_axis
//                                    |         +-> day_clear (day_rst: book, directory, lookup)
//   cfg bus <-> cfg_regs (addresses, watchlist, base prices, 29 counters)
//
// Profiles (one codebase, section 2): FULL = 0 uses symbol_filter (parallel compare, fit
// profile), FULL = 1 uses symbol_lookup (RAM by stock locate, full profile). cfg_regs gets
// LOCATE_BASE = FULL. The run-time bit watch_all (control register bit 0) must be 1 for the
// full profile and 0 for the fit profile; the parameter picks the hardware, the register tells
// symbol_directory how to fill it.
//
// Data path enable: control register bit 1 (cfg_dp_enable). While it is 0, s_axis_tready is 0
// and no frame enters. A frame that is in flight when the bit is cleared is cut off at that
// beat; set the bit once before the first frame and leave it. After a reset or a day clear the
// book sweeps its RAMs; until it has finished, the stream is held by ordinary back-pressure.
// There is no FIFO between the blocks.
//
// Counters: the order of config/counters.txt.
module system_top
  import itch_pkg::*;
#(
  parameter bit          FULL        = 1'b0,
  parameter int unsigned N_SYMBOLS   = 4,
  parameter int unsigned N_WATCH     = 4,   // watch entries of cfg_regs, at most min(N_SYMBOLS, 256)
  parameter int unsigned WINDOW_LOG2 = PRICE_WINDOW_LOG2,
  parameter int unsigned TICK        = PRICE_TICK,
  parameter int unsigned SETS_LOG2   = ORDER_SETS_LOG2,
  parameter int unsigned WAYS        = ORDER_WAYS,
  parameter int unsigned HASHED      = ORDER_HASHED,
  parameter int unsigned N_COUNTERS  = 29,  // lines of config/counters.txt
  parameter int unsigned SYM_W       = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                   clk,
  input  logic                   rst,

  // Ethernet frames in (no FCS)
  input  logic [AXIS_DATA_W-1:0] s_axis_tdata,
  input  logic [AXIS_KEEP_W-1:0] s_axis_tkeep,
  input  logic                   s_axis_tvalid,
  input  logic                   s_axis_tlast,
  output logic                   s_axis_tready,

  // Ethernet frames out: one 66-byte BBO frame per bbo_t
  output logic [AXIS_DATA_W-1:0] m_axis_tdata,
  output logic [AXIS_KEEP_W-1:0] m_axis_tkeep,
  output logic                   m_axis_tvalid,
  output logic                   m_axis_tlast,
  input  logic                   m_axis_tready,

  // Register bus (docs/design_frontend.md section 7)
  input  logic                   cfg_wr_valid,
  input  logic [19:0]            cfg_wr_addr,
  input  logic [31:0]            cfg_wr_data,
  input  logic                   cfg_rd_valid,
  input  logic [19:0]            cfg_rd_addr,
  output logic [31:0]            cfg_rd_data,
  output logic                   cfg_rd_data_valid,

  // Next sequence number the deframer expects (for the monitor)
  output logic [63:0]            dfr_expected_seq
);

  // ------------------------------------------------------------------ signals
  // cfg_regs outputs
  logic                                 cfg_watch_all, cfg_dp_enable;
  logic [47:0]                          cfg_mac, cfg_out_src_mac, cfg_out_dst_mac;
  logic [31:0]                          cfg_dst_ip, cfg_out_src_ip, cfg_out_dst_ip;
  logic [15:0]                          cfg_udp_port, cfg_out_port;
  logic [N_WATCH-1:0][63:0]             cfg_watch_ticker;
  logic [N_WATCH-1:0]                   cfg_watch_valid;
  logic [N_SYMBOLS-1:0][PRICE_W-1:0]    cfg_base;
  logic [PRICE_W-1:0]                   base_rd_px;
  logic [N_COUNTERS-1:0][31:0]          counters;

  // eth_ip_udp_rx -> deframer
  logic [AXIS_DATA_W-1:0] eth_tdata;
  logic [AXIS_KEEP_W-1:0] eth_tkeep;
  logic                   eth_tvalid, eth_tlast, eth_tready;
  logic                   rx_tready;

  // deframer -> parser (and the tap)
  logic [AXIS_DATA_W-1:0] msg_tdata;
  logic [AXIS_KEEP_W-1:0] msg_tkeep;
  logic                   msg_tvalid, msg_tlast, msg_tready;

  // parser -> filter, filter -> book
  itch_msg_t              par_msg, flt_msg;
  logic                   par_valid, par_ready;
  logic [SYM_W-1:0]       flt_sym;
  logic                   flt_valid, flt_ready;

  // book -> bbo_udp_tx
  bbo_t                   bbo;
  logic                   bbo_valid, bbo_ready;

  // tap, day clear, directory
  logic                   ev_valid;
  logic [7:0]             ev_type, ev_code;
  logic [LOCATE_W-1:0]    ev_locate;
  logic [63:0]            ev_ticker;
  logic                   day_rst;

  // The directory drives both ways of filling a filter; each profile uses one of them
  /* verilator lint_off UNUSEDSIGNAL */
  logic [N_SYMBOLS-1:0]               dir_enable;
  logic [N_SYMBOLS-1:0][LOCATE_W-1:0] dir_locate;
  logic                               lut_wr_valid;
  logic [LOCATE_W-1:0]                lut_wr_locate;
  logic [SYM_W-1:0]                   lut_wr_idx;
  /* verilator lint_on UNUSEDSIGNAL */
  logic [LOCATE_W-1:0]                base_rd_locate;
  logic                               base_wr_valid;
  logic [SYM_W-1:0]                   base_wr_idx;
  logic [PRICE_W-1:0]                 base_wr_px;

  // counters, one wire each, then packed in the order of config/counters.txt
  logic [31:0] eth_mac_drop, eth_type_drop, eth_ip_drop, eth_len_drop, eth_frag_drop;
  logic [31:0] eth_proto_drop, eth_csum_drop, eth_port_drop, eth_trunc, eth_frames_ok;
  logic [31:0] tx_frames_sent;
  logic [31:0] dfr_gap, dfr_dup, dfr_err, dfr_session_err;
  logic [31:0] par_unknown, par_len_err, flt_filtered;
  logic [31:0] bk_miss, bk_table_full, bk_outside, bk_subtick, bk_dup, bk_tbl_underflow;
  logic [31:0] bk_lvl_underflow;
  logic [31:0] dir_full, dir_dup, dir_missing, day_clear_count;

  assign counters = {
    day_clear_count, dir_missing, dir_dup, dir_full,                          // 28 .. 25
    bk_lvl_underflow, bk_tbl_underflow, bk_dup, bk_subtick, bk_outside,       // 24 .. 20
    bk_table_full, bk_miss, flt_filtered, par_len_err, par_unknown,           // 19 .. 15
    dfr_session_err, dfr_err, dfr_dup, dfr_gap, tx_frames_sent,               // 14 .. 10
    eth_frames_ok, eth_trunc, eth_port_drop, eth_csum_drop, eth_proto_drop,   //  9 ..  5
    eth_frag_drop, eth_len_drop, eth_ip_drop, eth_type_drop, eth_mac_drop     //  4 ..  0
  };

  // ------------------------------------------------------------------ data path enable
  assign s_axis_tready = rx_tready && cfg_dp_enable;

  // ------------------------------------------------------------------ blocks
  cfg_regs #(
    .N_SYMBOLS(N_SYMBOLS), .N_WATCH(N_WATCH), .N_COUNTERS(N_COUNTERS), .LOCATE_BASE(FULL)
  ) u_cfg (
    .clk, .rst,
    .cfg_wr_valid, .cfg_wr_addr, .cfg_wr_data,
    .cfg_rd_valid, .cfg_rd_addr, .cfg_rd_data, .cfg_rd_data_valid,
    .cfg_watch_all, .cfg_dp_enable,
    .cfg_mac, .cfg_dst_ip, .cfg_udp_port,
    .cfg_out_src_mac, .cfg_out_dst_mac, .cfg_out_src_ip, .cfg_out_dst_ip, .cfg_out_port,
    .cfg_watch_ticker, .cfg_watch_valid,
    .cfg_base,
    .base_rd_locate, .base_rd_px,
    .base_wr_valid, .base_wr_idx, .base_wr_px,
    .counters
  );

  eth_ip_udp_rx u_eth (
    .clk, .rst,
    .s_axis_tdata, .s_axis_tkeep,
    .s_axis_tvalid (s_axis_tvalid && cfg_dp_enable),
    .s_axis_tlast,
    .s_axis_tready (rx_tready),
    .m_axis_tdata  (eth_tdata),
    .m_axis_tkeep  (eth_tkeep),
    .m_axis_tvalid (eth_tvalid),
    .m_axis_tlast  (eth_tlast),
    .m_axis_tready (eth_tready),
    .cfg_mac, .cfg_dst_ip, .cfg_udp_port,
    .mac_drop_count   (eth_mac_drop),
    .type_drop_count  (eth_type_drop),
    .ip_drop_count    (eth_ip_drop),
    .len_drop_count   (eth_len_drop),
    .frag_drop_count  (eth_frag_drop),
    .proto_drop_count (eth_proto_drop),
    .csum_drop_count  (eth_csum_drop),
    .port_drop_count  (eth_port_drop),
    .trunc_count      (eth_trunc),
    .frames_ok        (eth_frames_ok)
  );

  moldudp64_deframer u_dfr (
    .clk, .rst,
    .s_axis_tdata  (eth_tdata),
    .s_axis_tkeep  (eth_tkeep),
    .s_axis_tvalid (eth_tvalid),
    .s_axis_tlast  (eth_tlast),
    .s_axis_tready (eth_tready),
    .m_axis_tdata  (msg_tdata),
    .m_axis_tkeep  (msg_tkeep),
    .m_axis_tvalid (msg_tvalid),
    .m_axis_tlast  (msg_tlast),
    .m_axis_tready (msg_tready),
    .expected_seq      (dfr_expected_seq),
    .gap_count         (dfr_gap),
    .dup_count         (dfr_dup),
    .err_count         (dfr_err),
    .session_err_count (dfr_session_err)
  );

  deframer_tap u_tap (
    .clk, .rst,
    .t_axis_tdata  (msg_tdata),
    .t_axis_tkeep  (msg_tkeep),
    .t_axis_tvalid (msg_tvalid),
    .t_axis_tready (msg_tready),
    .t_axis_tlast  (msg_tlast),
    .ev_valid, .ev_type, .ev_locate, .ev_ticker, .ev_code
  );

  day_clear u_day (
    .clk, .rst,
    .ev_valid, .ev_type, .ev_code,
    .day_rst,
    .clear_count (day_clear_count)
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
    .unknown_count (par_unknown),
    .len_err_count (par_len_err)
  );

  symbol_directory #(.N_SYMBOLS(N_SYMBOLS), .N_WATCH(N_WATCH), .FULL(FULL)) u_dir (
    .clk, .rst,
    .ev_valid, .ev_type, .ev_locate, .ev_ticker, .ev_code,
    .clear (day_rst),
    .cfg_watch_all, .cfg_watch_ticker, .cfg_watch_valid,
    .cfg_enable (dir_enable), .cfg_locate (dir_locate),
    .lut_wr_valid, .lut_wr_locate, .lut_wr_idx,
    .base_rd_locate, .base_rd_px,
    .base_wr_valid, .base_wr_idx, .base_wr_px,
    .dir_full_count    (dir_full),
    .dir_dup_count     (dir_dup),
    .dir_missing_count (dir_missing)
  );

  if (FULL) begin : g_lookup
    symbol_lookup #(.N_SYMBOLS(N_SYMBOLS)) u_flt (
      .clk, .rst, .clear (day_rst),
      .s_msg       (par_msg),
      .s_msg_valid (par_valid),
      .s_msg_ready (par_ready),
      .m_msg       (flt_msg),
      .m_sym       (flt_sym),
      .m_msg_valid (flt_valid),
      .m_msg_ready (flt_ready),
      .lut_wr_valid, .lut_wr_locate, .lut_wr_idx,
      .filtered_count (flt_filtered)
    );
  end else begin : g_filter
    symbol_filter #(.N_SYMBOLS(N_SYMBOLS)) u_flt (
      .clk, .rst,
      .s_msg       (par_msg),
      .s_msg_valid (par_valid),
      .s_msg_ready (par_ready),
      .m_msg       (flt_msg),
      .m_sym       (flt_sym),
      .m_msg_valid (flt_valid),
      .m_msg_ready (flt_ready),
      .cfg_enable  (dir_enable),
      .cfg_locate  (dir_locate),
      .filtered_count (flt_filtered)
    );
  end

  order_book_tob #(
    .N_SYMBOLS(N_SYMBOLS), .WINDOW_LOG2(WINDOW_LOG2), .TICK(TICK), .SETS_LOG2(SETS_LOG2),
    .WAYS(WAYS), .HASHED(HASHED)
  ) u_book (
    .clk, .rst, .clear (day_rst),
    .s_msg       (flt_msg),
    .s_sym       (flt_sym),
    .s_msg_valid (flt_valid),
    .s_msg_ready (flt_ready),
    .cfg_base,
    .m_bbo       (bbo),
    .m_bbo_valid (bbo_valid),
    .m_bbo_ready (bbo_ready),
    .miss_count          (bk_miss),
    .table_full_count    (bk_table_full),
    .dup_count           (bk_dup),
    .tbl_underflow_count (bk_tbl_underflow),
    .outside_count       (bk_outside),
    .subtick_count       (bk_subtick),
    .lvl_underflow_count (bk_lvl_underflow)
  );

  bbo_udp_tx u_tx (
    .clk, .rst,
    .s_bbo       (bbo),
    .s_bbo_valid (bbo_valid),
    .s_bbo_ready (bbo_ready),
    .cfg_out_dst_mac, .cfg_out_src_mac, .cfg_out_src_ip, .cfg_out_dst_ip, .cfg_out_port,
    .m_axis_tdata, .m_axis_tkeep, .m_axis_tvalid, .m_axis_tlast, .m_axis_tready,
    .frames_sent (tx_frames_sent)
  );

endmodule
