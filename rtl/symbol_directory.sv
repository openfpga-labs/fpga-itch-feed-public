// symbol_directory: fills the filter from Stock Directory (R) messages
// (docs/design_frontend.md, section 6.2).
//
//   deframer_tap --ev_*--> symbol_directory --cfg_enable / cfg_locate--> symbol_filter  (fit)
//                                           --lut_wr_*-----------------> symbol_lookup  (full)
//                                           --base_rd_* / base_wr_*----> cfg_regs       (full)
//
// Only ev_valid, ev_type, ev_locate and ev_ticker are used (ev_code is not needed). The
// tap's fields are meaningful for R messages (the ticker) and every type has its locate; an
// event is looked at only in the cycle ev_valid is 1.
//
// FIT (cfg_watch_all = 0): entry i of the watch list is {cfg_watch_valid[i], cfg_watch_ticker[i]}.
//   An R message whose 64-bit ticker equals the ticker of a valid entry i that is not yet
//   enabled sets locate[i] and enable[i]. Outputs are registers: an R seen in cycle t shows on
//   cfg_enable / cfg_locate in cycle t+1. The first Add (A or F) message after a reset or a
//   clear sets dir_missing_count to the number of valid entries still disabled (a later R
//   enables its entry but does not change that count).
//
// FULL (cfg_watch_all = 1): every new R message gets the next free index k (0, 1, 2, ...).
//   For an R seen in cycle t:
//     t+1  lut_wr_valid = 1 with lut_wr_locate = locate, lut_wr_idx = k
//          base_rd_locate = locate (a register; it holds its value when idle)
//     t+2  cfg_regs answers on base_rd_px (one cycle after the read)
//     t+3  base_wr_valid = 1 with base_wr_idx = k, base_wr_px = the price read
//   The pipeline takes one R message per cycle, so back-to-back R messages work.
//   When k has reached N_SYMBOLS the stock is not added and dir_full_count goes up.
//
// DUPLICATES: a second R message for a locate already seen keeps its first entry and counts
//   in dir_dup_count; nothing is written.
//   - Full: a bitmap of 65,536 bits records every locate that was given an index. A locate
//     that was refused because the table was full is not recorded, so a second R for it counts
//     in dir_full_count again, not in dir_dup_count.
//   - Fit: no bitmap (an unwatched locate is not stored anywhere). An R is a duplicate if the
//     locate is that of an enabled entry, or if every entry with its ticker is already enabled.
//
// CLEAR (from day_clear) and RESET forget everything: enables and locates, k, the bitmap, the
//   "first Add seen" flag, and anything still in the full pipeline (its writes are not made).
//   The lookup RAM and the watch list and base prices in cfg_regs are not touched. The three
//   counters are zeroed by reset only: they run across clears (dir_missing_count is set again
//   by the first Add of each day). If clear and an R message are in the same cycle, the R is
//   ignored (the clear wins).
//
// Counters are 32-bit saturating. cfg_watch_all and the watch list are meant to be static.
// '0 on the 65,536-bit bitmap and on the wide vectors of the full profile is meant.
// verilator lint_off WIDTHCONCAT
module symbol_directory
  import itch_pkg::*;
#(
  parameter int unsigned N_SYMBOLS = BOOK_SYMBOLS,
  parameter int unsigned N_WATCH   = N_SYMBOLS,  // watch entries; at most N_SYMBOLS
  parameter bit          FULL      = 1'b1,       // 0: fit profile only, the all-stocks logic is left out
  parameter int unsigned SYM_W     = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                                clk,
  input  logic                                rst,

  // Events from deframer_tap
  input  logic                                ev_valid,
  input  logic [7:0]                          ev_type,
  input  logic [LOCATE_W-1:0]                 ev_locate,
  input  logic [63:0]                         ev_ticker,
  input  logic [7:0]                          ev_code,

  // From day_clear and cfg_regs
  input  logic                                clear,
  input  logic                                cfg_watch_all,
  input  logic [N_WATCH-1:0][63:0]            cfg_watch_ticker,
  input  logic [N_WATCH-1:0]                  cfg_watch_valid,

  // Fit profile: the inputs of symbol_filter
  output logic [N_SYMBOLS-1:0]                cfg_enable,
  output logic [N_SYMBOLS-1:0][LOCATE_W-1:0]  cfg_locate,

  // Full profile: write port of symbol_lookup
  output logic                                lut_wr_valid,
  output logic [LOCATE_W-1:0]                 lut_wr_locate,
  output logic [SYM_W-1:0]                    lut_wr_idx,

  // Full profile: base price by locate (read from cfg_regs, answered one cycle later) and
  // the write of cfg_base[idx]
  output logic [LOCATE_W-1:0]                 base_rd_locate,
  input  logic [PRICE_W-1:0]                  base_rd_px,
  output logic                                base_wr_valid,
  output logic [SYM_W-1:0]                    base_wr_idx,
  output logic [PRICE_W-1:0]                  base_wr_px,

  // Counters, 32-bit saturating
  output logic [31:0]                         dir_full_count,
  output logic [31:0]                         dir_dup_count,
  output logic [31:0]                         dir_missing_count
);

  // ev_code is part of the tap's port list but the directory does not need it.
  logic unused_ev_code;
  assign unused_ev_code = &{1'b0, ev_code};

  localparam int unsigned K_W = $clog2(N_SYMBOLS + 1);  // k counts 0 .. N_SYMBOLS

  if (N_WATCH > N_SYMBOLS || N_WATCH < 1) begin : g_bad_params
    $error("symbol_directory: N_WATCH must be between 1 and N_SYMBOLS");
  end

  logic ev_r;     // an R message to act on this cycle
  logic ev_add;   // an Add (A or F) message this cycle
  assign ev_r   = ev_valid && !clear && (ev_type == 8'(MSG_STOCK_DIR));
  assign ev_add = ev_valid && !clear && (ev_type == 8'(MSG_ORDER_ADD) || ev_type == 8'(MSG_ADD_MPID));

  // ---------------------------------------------------------------- fit profile
  logic [N_SYMBOLS-1:0] hit;        // valid, not yet enabled watch entries with this ticker
  logic                 hit_any;    // some valid entry has this ticker (enabled or not)
  logic                 loc_used;   // an enabled entry already has this locate
  logic                 fit_dup;
  logic [31:0]          disabled_n; // valid entries not enabled

  always_comb begin
    hit        = '0;
    hit_any    = 1'b0;
    loc_used   = 1'b0;
    disabled_n = '0;
    for (int i = 0; i < int'(N_WATCH); i++) begin
      if (cfg_watch_valid[i] && cfg_watch_ticker[i] == ev_ticker) begin
        hit_any = 1'b1;
        if (!cfg_enable[i]) hit[i] = 1'b1;
      end
      if (cfg_watch_valid[i] && !cfg_enable[i]) disabled_n = disabled_n + 32'd1;
    end
    if (!cfg_watch_all) begin
      for (int i = 0; i < int'(N_SYMBOLS); i++) begin
        if (cfg_enable[i] && cfg_locate[i] == ev_locate) loc_used = 1'b1;
      end
    end
  end

  assign fit_dup = loc_used || (hit_any && !(|hit));

  logic add_seen;   // the first Add of the day has been seen

  always_ff @(posedge clk) begin
    if (rst || clear) begin
      cfg_enable <= '0;
      cfg_locate <= '0;
      add_seen   <= 1'b0;
    end else begin
      // The locate of a not yet enabled entry is stored on every hit; it only counts once the
      // entry is enabled, which waits for "no other entry has this locate".
      if (ev_r && !cfg_watch_all) begin
        for (int i = 0; i < int'(N_WATCH); i++) begin
          if (hit[i]) begin
            cfg_locate[i] <= ev_locate;
            if (!loc_used) cfg_enable[i] <= 1'b1;
          end
        end
      end
      if (ev_add) add_seen <= 1'b1;
    end
  end

  logic miss_set;
  assign miss_set = ev_add && !add_seen && !cfg_watch_all;

  // ---------------------------------------------------------------- full profile
  logic              full_dup;
  logic              full_full;

  if (FULL) begin : g_full
    logic [65535:0]    seen;       // locates that were given an index
    logic [K_W-1:0]    k;          // next free index
    logic              full_new;

    assign full_dup  = seen[ev_locate];
    assign full_full = !full_dup && (k == K_W'(N_SYMBOLS));
    assign full_new  = !full_dup && !full_full;

    // Stage 1 (registered outputs lut_wr_* and base_rd_locate), stage 2 (waiting for the
    // price), stage 3 (registered outputs base_wr_*).
    logic             p2_valid;
    logic [SYM_W-1:0] p2_idx;

    always_ff @(posedge clk) begin
      if (rst || clear) begin
        seen          <= '0;
        k             <= '0;
        lut_wr_valid  <= 1'b0;
        lut_wr_locate <= '0;
        lut_wr_idx    <= '0;
        base_rd_locate <= '0;
        p2_valid      <= 1'b0;
        p2_idx        <= '0;
        base_wr_valid <= 1'b0;
        base_wr_idx   <= '0;
        base_wr_px    <= '0;
      end else begin
        lut_wr_valid  <= 1'b0;
        p2_valid      <= lut_wr_valid;
        p2_idx        <= lut_wr_idx;
        base_wr_valid <= p2_valid;
        if (p2_valid) begin
          base_wr_idx <= p2_idx;
          base_wr_px  <= base_rd_px;
        end
        if (ev_r && cfg_watch_all && full_new) begin
          seen[ev_locate] <= 1'b1;
          k               <= k + 1'b1;
          lut_wr_valid    <= 1'b1;
          lut_wr_locate   <= ev_locate;
          lut_wr_idx      <= k[SYM_W-1:0];
          base_rd_locate  <= ev_locate;
        end
      end
    end
  end else begin : g_nofull
    // fit profile: no all-stocks logic (this is what keeps a 65,536-bit register out of the chip)
    assign full_dup       = 1'b0;
    assign full_full      = 1'b0;
    assign lut_wr_valid   = 1'b0;
    assign lut_wr_locate  = '0;
    assign lut_wr_idx     = '0;
    assign base_rd_locate = '0;
    assign base_wr_valid  = 1'b0;
    assign base_wr_idx    = '0;
    assign base_wr_px     = '0;
    // verilator lint_off UNUSEDSIGNAL
    logic unused_px;
    assign unused_px = ^base_rd_px;
    // verilator lint_on UNUSEDSIGNAL
  end

  // ---------------------------------------------------------------- counters
  logic full_evt;
  logic dup_evt;
  assign full_evt = ev_r &&  cfg_watch_all && full_full;
  assign dup_evt  = ev_r && ((cfg_watch_all && full_dup) || (!cfg_watch_all && fit_dup));

  // The counters count the events one cycle later, so the event logic does not feed their enables.
  logic full_evt_q, dup_evt_q;
  always_ff @(posedge clk) begin
    if (rst) begin
      full_evt_q <= 1'b0;
      dup_evt_q  <= 1'b0;
    end else begin
      full_evt_q <= full_evt;
      dup_evt_q  <= dup_evt;
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      dir_full_count    <= '0;
      dir_dup_count     <= '0;
      dir_missing_count <= '0;
    end else begin
      if (full_evt_q && (dir_full_count != 32'hFFFF_FFFF)) dir_full_count <= dir_full_count + 1'b1;
      if (dup_evt_q  && (dir_dup_count  != 32'hFFFF_FFFF)) dir_dup_count  <= dir_dup_count  + 1'b1;
      if (miss_set) dir_missing_count <= disabled_n;
    end
  end

endmodule
// verilator lint_on WIDTHCONCAT
