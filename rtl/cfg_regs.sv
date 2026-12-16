// cfg_regs: register bus for the static settings and the counter readout
// (docs/design_frontend.md, section 7).
//
//   cfg bus (write / read) -> cfg_regs -> addresses, watchlist and base prices to the blocks
//   counters of every block -> cfg_regs -> cfg bus reads
//
// Bus: a write (cfg_wr_valid) is always accepted and takes effect at the clock edge. A read
// (cfg_rd_valid) returns its data one cycle later with cfg_rd_data_valid. A read and a write
// of the same address in the same cycle return the value from before the write.
//
// Address map (20-bit word addresses, byte address = 4 x word):
//   0x00000              control: bit 0 watch_all, bit 1 enable (the data path is held while 0)
//   0x00001 - 0x00002    cfg_mac high 16 / low 32
//   0x00003, 0x00004     cfg_dst_ip, cfg_udp_port (16 bits)
//   0x00005 - 0x00006    cfg_out_src_mac high 16 / low 32
//   0x00007 - 0x00008    cfg_out_dst_mac high 16 / low 32
//   0x00009, 0x0000A     cfg_out_src_ip, cfg_out_dst_ip
//   0x0000B              cfg_out_port (16 bits)
//   0x00100 + 3 x i      watch entry i: ticker high 32, ticker low 32, base price (cfg_base[i])
//   0x00400 + k          counter k, read only, order in config/counters.txt
//   0x10000 + locate     base price by stock locate (full profile; LOCATE_BASE = 1)
// Bits above a register's width read as 0 and are ignored on write. Any other address reads 0,
// and writes to it (and to the counters) are ignored.
//
// Decisions (to confirm in review):
// - A watch entry is valid when its ticker is not 0 (cfg_watch_valid = |ticker). There is no
//   separate valid bit in the map; write the ticker 0 to disable an entry.
// - cfg_base[idx] can be written by the bus (watch entry, idx < N_WATCH) and by the directory
//   (base_wr_*). If both write the same entry in the same cycle, the directory's write wins.
//   A base_wr_idx at or above N_SYMBOLS is ignored.
// - Reset clears every register and cfg_base. The by-locate RAM is not reset (a RAM); a locate
//   that was never written reads an unknown value.
//
// Parameters:
//   N_SYMBOLS    entries of cfg_base (the book's N_SYMBOLS)
//   N_WATCH      watch entries in the map (fit profile), 1 .. min(N_SYMBOLS, 256)
//   N_COUNTERS   counters read at 0x400 + k (lines of config/counters.txt)
//   LOCATE_BASE  1: the 65,536 x 32 base price RAM by locate exists (full profile)
//                0: no RAM; 0x10000 + locate reads 0 and base_rd_px is 0 (fit profile)
module cfg_regs
  import itch_pkg::*;
#(
  parameter int unsigned N_SYMBOLS   = 4,
  parameter int unsigned N_WATCH     = 4,
  parameter int unsigned N_COUNTERS  = 29,
  parameter bit          LOCATE_BASE = 1'b1,
  parameter int unsigned SYM_W       = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                                 clk,
  input  logic                                 rst,

  // Register bus
  input  logic                                 cfg_wr_valid,
  input  logic [19:0]                          cfg_wr_addr,
  input  logic [31:0]                          cfg_wr_data,
  input  logic                                 cfg_rd_valid,
  input  logic [19:0]                          cfg_rd_addr,
  output logic [31:0]                          cfg_rd_data,
  output logic                                 cfg_rd_data_valid,

  // Control
  output logic                                 cfg_watch_all,
  output logic                                 cfg_dp_enable,

  // Addresses of eth_ip_udp_rx and bbo_udp_tx
  output logic [47:0]                          cfg_mac,
  output logic [31:0]                          cfg_dst_ip,
  output logic [15:0]                          cfg_udp_port,
  output logic [47:0]                          cfg_out_src_mac,
  output logic [47:0]                          cfg_out_dst_mac,
  output logic [31:0]                          cfg_out_src_ip,
  output logic [31:0]                          cfg_out_dst_ip,
  output logic [15:0]                          cfg_out_port,

  // Watchlist (fit profile), to symbol_directory
  output logic [N_WATCH-1:0][63:0]             cfg_watch_ticker,
  output logic [N_WATCH-1:0]                   cfg_watch_valid,

  // Base prices, to order_book_tob
  output logic [N_SYMBOLS-1:0][PRICE_W-1:0]    cfg_base,

  // Base price by locate, read and write ports of symbol_directory (full profile)
  input  logic [LOCATE_W-1:0]                  base_rd_locate,
  output logic [PRICE_W-1:0]                   base_rd_px,        // one cycle after base_rd_locate
  input  logic                                 base_wr_valid,
  input  logic [SYM_W-1:0]                     base_wr_idx,
  input  logic [PRICE_W-1:0]                   base_wr_px,

  // Counters of every block, in the order of config/counters.txt
  input  logic [N_COUNTERS-1:0][31:0]          counters
);

  localparam logic [19:0] A_CTRL       = 20'h00000;
  localparam logic [19:0] A_MAC_HI     = 20'h00001;
  localparam logic [19:0] A_MAC_LO     = 20'h00002;
  localparam logic [19:0] A_DST_IP     = 20'h00003;
  localparam logic [19:0] A_UDP_PORT   = 20'h00004;
  localparam logic [19:0] A_OSMAC_HI   = 20'h00005;
  localparam logic [19:0] A_OSMAC_LO   = 20'h00006;
  localparam logic [19:0] A_ODMAC_HI   = 20'h00007;
  localparam logic [19:0] A_ODMAC_LO   = 20'h00008;
  localparam logic [19:0] A_OSRC_IP    = 20'h00009;
  localparam logic [19:0] A_ODST_IP    = 20'h0000A;
  localparam logic [19:0] A_OPORT      = 20'h0000B;
  localparam logic [19:0] A_WATCH      = 20'h00100;
  localparam logic [19:0] A_COUNTERS   = 20'h00400;

  // ------------------------------------------------------------------ registers
  logic [1:0]  ctrl_q;

  // Next value of the watch tickers, built whole (one assignment per register)
  logic [N_WATCH-1:0][63:0]          ticker_d;
  logic [63:0]                       t_word;

  assign cfg_watch_all = ctrl_q[0];
  assign cfg_dp_enable = ctrl_q[1];

  // Valid when the ticker is not 0; registered, so it follows a ticker write one cycle later
  for (genvar i = 0; i < N_WATCH; i++) begin : g_valid
    always_ff @(posedge clk) begin
      if (rst) cfg_watch_valid[i] <= 1'b0;
      else     cfg_watch_valid[i] <= |cfg_watch_ticker[i];
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      ctrl_q           <= '0;
      cfg_mac          <= '0;
      cfg_dst_ip       <= '0;
      cfg_udp_port     <= '0;
      cfg_out_src_mac  <= '0;
      cfg_out_dst_mac  <= '0;
      cfg_out_src_ip   <= '0;
      cfg_out_dst_ip   <= '0;
      cfg_out_port     <= '0;
      cfg_watch_ticker <= '0;
      cfg_base         <= '0;
    end else begin
      if (cfg_wr_valid) begin
        case (cfg_wr_addr)
          A_CTRL:     ctrl_q                 <= cfg_wr_data[1:0];
          A_MAC_HI:   cfg_mac[47:32]         <= cfg_wr_data[15:0];
          A_MAC_LO:   cfg_mac[31:0]          <= cfg_wr_data;
          A_DST_IP:   cfg_dst_ip             <= cfg_wr_data;
          A_UDP_PORT: cfg_udp_port           <= cfg_wr_data[15:0];
          A_OSMAC_HI: cfg_out_src_mac[47:32] <= cfg_wr_data[15:0];
          A_OSMAC_LO: cfg_out_src_mac[31:0]  <= cfg_wr_data;
          A_ODMAC_HI: cfg_out_dst_mac[47:32] <= cfg_wr_data[15:0];
          A_ODMAC_LO: cfg_out_dst_mac[31:0]  <= cfg_wr_data;
          A_OSRC_IP:  cfg_out_src_ip         <= cfg_wr_data;
          A_ODST_IP:  cfg_out_dst_ip         <= cfg_wr_data;
          A_OPORT:    cfg_out_port           <= cfg_wr_data[15:0];
          default: ;
        endcase
      end
      cfg_watch_ticker <= ticker_d;
      // Base prices: one indexed write per source, not a copy of the whole table (which made the
      // full profile, 9,216 entries, very slow to simulate). The directory's write comes last, so
      // it wins over a bus write to the same entry.
      for (int i = 0; i < int'(N_WATCH); i++) begin
        if (cfg_wr_valid && (cfg_wr_addr == A_WATCH + 20'(3 * i + 2))) cfg_base[i] <= cfg_wr_data;
      end
      if (base_wr_valid && (32'(base_wr_idx) < N_SYMBOLS)) cfg_base[base_wr_idx] <= base_wr_px;
    end
  end

  always_comb begin
    ticker_d = cfg_watch_ticker;
    t_word   = '0;
    for (int i = 0; i < int'(N_WATCH); i++) begin
      t_word = ticker_d[i];
      if (cfg_wr_valid && (cfg_wr_addr == A_WATCH + 20'(3 * i)))     t_word = {cfg_wr_data, t_word[31:0]};
      if (cfg_wr_valid && (cfg_wr_addr == A_WATCH + 20'(3 * i + 1))) t_word = {t_word[63:32], cfg_wr_data};
      ticker_d[i] = t_word;
    end
  end

  // ------------------------------------------------------------------ base price by locate
  logic        loc_rd_q;                 // the read of the last cycle was in the locate RAM
  logic [31:0] loc_rd_data;              // its data (registered read of the RAM)

  if (LOCATE_BASE) begin : g_loc
    logic [PRICE_W-1:0] loc_ram [65536];

    always_ff @(posedge clk) begin
      if (cfg_wr_valid && (cfg_wr_addr[19:16] == 4'h1)) loc_ram[cfg_wr_addr[15:0]] <= cfg_wr_data;
      loc_rd_data <= loc_ram[cfg_rd_addr[15:0]];
      base_rd_px  <= loc_ram[base_rd_locate];
    end
  end else begin : g_no_loc
    // fit profile: no RAM; the read port of the directory is not used
    /* verilator lint_off UNUSEDSIGNAL */
    logic unused_locate;
    assign unused_locate = ^base_rd_locate;
    /* verilator lint_on UNUSEDSIGNAL */
    assign loc_rd_data = '0;
    assign base_rd_px  = '0;
  end

  // ------------------------------------------------------------------ reads
  logic [31:0] rd_mux;
  logic [31:0] rd_reg_q;
  logic [63:0] r_word;

  always_comb begin
    rd_mux = '0;
    r_word = '0;
    case (cfg_rd_addr)
      A_CTRL:     rd_mux = {30'd0, ctrl_q};
      A_MAC_HI:   rd_mux = {16'd0, cfg_mac[47:32]};
      A_MAC_LO:   rd_mux = cfg_mac[31:0];
      A_DST_IP:   rd_mux = cfg_dst_ip;
      A_UDP_PORT: rd_mux = {16'd0, cfg_udp_port};
      A_OSMAC_HI: rd_mux = {16'd0, cfg_out_src_mac[47:32]};
      A_OSMAC_LO: rd_mux = cfg_out_src_mac[31:0];
      A_ODMAC_HI: rd_mux = {16'd0, cfg_out_dst_mac[47:32]};
      A_ODMAC_LO: rd_mux = cfg_out_dst_mac[31:0];
      A_OSRC_IP:  rd_mux = cfg_out_src_ip;
      A_ODST_IP:  rd_mux = cfg_out_dst_ip;
      A_OPORT:    rd_mux = {16'd0, cfg_out_port};
      default: ;
    endcase
    for (int i = 0; i < int'(N_WATCH); i++) begin
      r_word = cfg_watch_ticker[i];
      if (cfg_rd_addr == A_WATCH + 20'(3 * i))     rd_mux = r_word[63:32];
      if (cfg_rd_addr == A_WATCH + 20'(3 * i + 1)) rd_mux = r_word[31:0];
      if (cfg_rd_addr == A_WATCH + 20'(3 * i + 2)) rd_mux = cfg_base[i];
    end
    for (int k = 0; k < int'(N_COUNTERS); k++) begin
      if (cfg_rd_addr == A_COUNTERS + 20'(k)) rd_mux = counters[k];
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      cfg_rd_data_valid <= 1'b0;
      loc_rd_q          <= 1'b0;
    end else begin
      cfg_rd_data_valid <= cfg_rd_valid;
      loc_rd_q          <= LOCATE_BASE && (cfg_rd_addr[19:16] == 4'h1);
    end
    rd_reg_q <= rd_mux;
  end

  assign cfg_rd_data = loc_rd_q ? loc_rd_data : rd_reg_q;

endmodule
