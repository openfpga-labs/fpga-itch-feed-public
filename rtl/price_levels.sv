// price_levels: the book itself. For every stock and every price tick, the total
// shares waiting there, kept separately for bids (buy orders) and asks (sell
// orders), plus the best bid (highest buy price) and best ask (lowest sell price)
// of each stock. See docs/design_order_book.md, section 5.
//
// A stock's prices live in a window of 2^WINDOW_LOG2 ticks of TICK price units.
// The caller gives the price of tick 0 (req_base) with every request, so the
// window does not depend on the order in which prices arrive. A price below the
// base or beyond the window is rejected, counted, and changes nothing. A price
// between two ticks is added to the tick below it (counted in subtick_count).
//
// Storage per stock and side:
//   qty_ram   total shares of every tick (RAM)
//   bm_ram    one bit per tick, "total is not zero", in words of 32 bits (RAM)
//   summ      one bit per bitmap word, "word is not zero" (registers)
//   best_*    the best price and quantity last reported (registers)
// The best price is found in two small steps: the summary gives the word, the
// word gives the tick. Nothing searches all the ticks at once.
//
// One request at a time. From the cycle the request is accepted to the cycle
// rsp_valid is high: 13 cycles, or 5 if the price is rejected.
//   S_IDLE    request accepted and registered
//   S_OFF     price minus base
//   S_MUL     offset times the reciprocal of the tick (a multiply replaces the division)
//   S_ADDR    tick index and window check
//   S_READ    RAM reads of the tick's total and its bitmap word
//   S_TOT     new total of the tick worked out and registered
//   S_RMW     new total and bitmap word written; "word is not zero" registered
//   S_SUM     summary bit written
//   S_SRCH    word of the best price found from the summary
//   S_RDW     RAM read of that bitmap word
//   S_BEST    tick of the best price found in the word
//   S_RDQ     RAM read of the total at that tick
//   S_FIN     best price stored, response given
//
// The quantity RAM is not cleared: a total is only used when its bitmap bit is
// set. After reset a sweep clears the bitmap RAM (req_ready stays low meanwhile).
module price_levels
  import itch_pkg::*;
#(
  parameter int unsigned N_SYMBOLS   = BOOK_SYMBOLS,
  parameter int unsigned WINDOW_LOG2 = PRICE_WINDOW_LOG2,  // 6 to 10
  parameter int unsigned TICK        = PRICE_TICK,
  parameter int unsigned SYM_W       = (N_SYMBOLS > 1) ? $clog2(N_SYMBOLS) : 1  // do not override
) (
  input  logic                   clk,
  input  logic                   rst,    // hard reset: everything, the counters included
  input  logic                   clear,  // day clear: empties the levels; the counters are kept

  // Request
  input  logic                   req_valid,
  output logic                   req_ready,
  input  lvl_op_e                req_op,
  input  logic [SYM_W-1:0]       req_sym,
  input  side_e                  req_side,     // SIDE_BUY = bid side, SIDE_SELL = ask side
  input  logic [PRICE_W-1:0]     req_price,
  input  logic [SHARE_W-1:0]     req_shares,
  input  logic [PRICE_W-1:0]     req_base,     // price of tick 0 of this stock

  // Response, one cycle pulse
  output logic                   rsp_valid,
  output logic                   rsp_rejected,     // below the base or beyond the window
  output logic                   rsp_subtick,      // price was added to the tick below it
  output logic                   rsp_bbo_changed,  // best price or best quantity of this side changed

  // Best bid and best ask of the stock of the last request, valid with rsp_valid
  output logic                   rsp_bid_valid,
  output logic [PRICE_W-1:0]     rsp_bid_px,
  output logic [SHARE_W-1:0]     rsp_bid_qty,
  output logic                   rsp_ask_valid,
  output logic [PRICE_W-1:0]     rsp_ask_px,
  output logic [SHARE_W-1:0]     rsp_ask_qty,

  // Counters (32 bits, saturating)
  output logic [31:0]            outside_count,    // requests rejected
  output logic [31:0]            subtick_count,    // ADDs merged into the tick below
  output logic [31:0]            underflow_count   // SUB of more shares than the tick held
);

  localparam int unsigned WINDOW     = 32'd1 << WINDOW_LOG2;
  localparam int unsigned WORDS_LOG2 = WINDOW_LOG2 - 5;   // bitmap words of 32 bits
  localparam int unsigned SD_W       = SYM_W + 1;         // {symbol, side}

  typedef enum logic [4:0] {
    S_SWEEP,
    S_IDLE,
    S_OFF,
    S_MUL,
    S_ADDR,
    S_READ,
    S_CUR,
    S_TOT,
    S_RMW,
    S_SUM,
    S_SEL,
    S_SRCH,
    S_RDW,
    S_BEST,
    S_RDQ,
    S_FIN,
    S_FIN2
  } state_e;

  state_e state_q;

  // The request being worked on
  lvl_op_e                  op_q;
  logic [SYM_W-1:0]         sym_q;
  logic                     side_q;
  logic [PRICE_W-1:0]       price_q;
  logic [SHARE_W-1:0]       shares_q;
  logic [PRICE_W-1:0]       base_q;
  logic [WINDOW_LOG2-1:0]   idx_q;      // tick of the request
  logic                     rej_q;
  logic                     sub_q;
  logic [31:0]              sub_prod_q;   // tick * TICK, registered before the compare with the offset
  logic [WORDS_LOG2-1:0]    bw_q;       // bitmap word of the best price
  logic [WINDOW_LOG2-1:0]   bi_q;       // tick of the best price
  logic                     has_q;      // the side has a best price

  // Memories. Both are read every cycle (one cycle of delay).
  logic [SHARE_W-1:0] qty_ram [2**(SD_W + WINDOW_LOG2)];
  logic [31:0]        bm_ram  [2**(SD_W + WORDS_LOG2)];
  logic [SHARE_W-1:0] q_rd;
  logic [31:0]        b_rd;
  logic [SD_W+WORDS_LOG2-1:0] sw_q;     // sweep address

  // Per stock and side
  logic [31:0]        summ     [2**SD_W];   // bit w: bitmap word w is not zero
  logic               best_vld [2**SD_W];
  logic [PRICE_W-1:0] best_px  [2**SD_W];
  logic [SHARE_W-1:0] best_qty [2**SD_W];

  assign req_ready = (state_q == S_IDLE);

  // Index of the highest (high = 1) or lowest (high = 0) set bit of v
  function automatic logic [4:0] find_bit(input logic [31:0] v, input logic high);
    find_bit = 5'd0;
    for (int i = 0; i < 32; i++) begin
      if (v[high ? i : 31 - i]) find_bit = 5'(high ? i : 31 - i);
    end
  endfunction

  wire [SD_W-1:0] sd = {sym_q, side_q};

  // S_ADDR: tick index and window check
  // The subtraction has a stage of its own (S_OFF); the window check compares the
  // offset with WINDOW * TICK, which is the same as idx >= WINDOW without a division.
  logic [PRICE_W-1:0] offset_q;
  logic               below_q;     // price below the base
  // A request inside the window has an offset below WINDOW * TICK, so only the low
  // OFF_W bits matter for the tick; the rest decide oow.
  localparam int unsigned OFF_W = $clog2(WINDOW * TICK);
  wire [OFF_W-1:0]   offset_lo = offset_q[OFF_W-1:0];
  // offset / TICK as offset * M >> K, with M = ceil(2^K / TICK). K is large enough that the
  // result is exact for every offset below WINDOW * TICK (checked for TICK 1 to 299, 1000, 10000).
  localparam int unsigned DIV_K  = OFF_W + $clog2(TICK + 1) + 1;
  localparam int unsigned DIV_M  = int'(((64'd1 << DIV_K) + 64'(TICK) - 64'd1) / 64'(TICK));
  localparam int unsigned DIV_MW = $clog2(DIV_M + 1);
  logic [OFF_W+DIV_MW-1:0] prod_q;
  wire [WINDOW_LOG2-1:0] idx_w  = WINDOW_LOG2'(prod_q >> DIV_K);
  wire               oow      = below_q || (offset_q >= PRICE_W'(WINDOW * TICK));

  // RAM addresses: the request's tick, or the best tick in S_RDW and S_RDQ
  wire [SD_W+WINDOW_LOG2-1:0] qaddr = (state_q == S_RDQ) ? {sd, bi_q} : {sd, idx_q};
  wire [SD_W+WORDS_LOG2-1:0]  baddr = (state_q == S_RDW) ? {sd, bw_q} : {sd, idx_q[WINDOW_LOG2-1:5]};

  // S_RMW: new total of the tick and the bitmap word with its bit updated
  wire [SHARE_W-1:0] cur_w   = b_rd[idx_q[4:0]] ? q_rd : '0;
  // The tick's current total and "the other bits of the word" are registered in S_CUR
  logic [SHARE_W-1:0] cur_q;
  logic               others_q;
  wire [SHARE_W-1:0] cur     = cur_q;
  wire [SHARE_W:0]   sum     = {1'b0, cur} + {1'b0, shares_q};
  wire [SHARE_W-1:0] new_tot = (op_q == LVL_ADD) ? (sum[SHARE_W] ? {SHARE_W{1'b1}} : sum[SHARE_W-1:0])
                                                 : (shares_q >= cur ? '0 : cur - shares_q);
  // New total, "total is not zero" and "removed more than held", registered in S_TOT
  logic [SHARE_W-1:0] tot_q;
  logic               uf_q;
  logic               wnz_q;      // the new bitmap word is not zero
  logic [31:0] word_new;
  always_comb begin
    word_new = b_rd;
    word_new[idx_q[4:0]] = (tot_q != '0);
  end

  // S_SRCH and S_BEST: the best word, then the best tick in it
  // verilator lint_off UNUSEDSIGNAL
  logic [31:0] sm_q;                            // the summary word of this side, registered in S_SEL
  wire [4:0] bw = find_bit(sm_q, side_q);   // upper bits unused when the window has under 32 words
  // verilator lint_on UNUSEDSIGNAL
  wire [4:0] bb = find_bit(b_rd, side_q);

  // S_FIN: the new best of this side, and whether it differs from the stored one
  // px_q is worked out in S_RDQ, so S_FIN only compares registered values
  logic [PRICE_W-1:0] px_q;
  // S_FIN registers the quantity and the part of the change test that needs no quantity;
  // S_FIN2 finishes the test and stores the result.
  logic [SHARE_W-1:0] qty_q;
  logic               chg_a_q;

  assign rsp_bid_valid = best_vld[{sym_q, 1'b1}];
  assign rsp_bid_px    = best_px [{sym_q, 1'b1}];
  assign rsp_bid_qty   = best_qty[{sym_q, 1'b1}];
  assign rsp_ask_valid = best_vld[{sym_q, 1'b0}];
  assign rsp_ask_px    = best_px [{sym_q, 1'b0}];
  assign rsp_ask_qty   = best_qty[{sym_q, 1'b0}];

  // -------------------------------------------------------------------------
  // RAMs: the sweep clears the bitmap after reset; the new total and the new
  // bitmap word are written in S_RMW.
  // -------------------------------------------------------------------------
  always_ff @(posedge clk) begin
    if (state_q == S_SWEEP) begin
      bm_ram[sw_q] <= '0;
    end else if (state_q == S_RMW) begin
      bm_ram[baddr]  <= word_new;
      qty_ram[qaddr] <= tot_q;
    end
    q_rd <= qty_ram[qaddr];
    b_rd <= bm_ram[baddr];
  end

  // -------------------------------------------------------------------------
  // Control and outputs
  // -------------------------------------------------------------------------
  always_ff @(posedge clk) begin
    rsp_valid       <= 1'b0;
    rsp_rejected    <= 1'b0;
    rsp_subtick     <= 1'b0;
    rsp_bbo_changed <= 1'b0;

    if (rst || clear) begin
      state_q <= S_SWEEP;
      sw_q    <= '0;
      sym_q   <= '0;      // the response outputs are indexed by sym_q, so it must not be unknown
      side_q  <= 1'b0;
      for (int i = 0; i < 2**SD_W; i++) begin
        summ[i]     <= '0;
        best_vld[i] <= 1'b0;
        best_px[i]  <= '0;
        best_qty[i] <= '0;
      end
    end else begin
      case (state_q)
        S_SWEEP: begin
          sw_q <= sw_q + 1'b1;
          if (sw_q == {(SD_W + WORDS_LOG2){1'b1}}) state_q <= S_IDLE;
        end

        S_IDLE: begin
          if (req_valid) begin
            op_q     <= req_op;
            sym_q    <= req_sym;
            side_q   <= req_side;
            price_q  <= req_price;
            shares_q <= req_shares;
            base_q   <= req_base;
            state_q  <= S_OFF;
          end
        end

        S_OFF: begin
          offset_q <= price_q - base_q;
          below_q  <= (price_q < base_q);
          state_q  <= S_MUL;
        end

        S_MUL: begin
          prod_q  <= offset_lo * (OFF_W+DIV_MW)'(DIV_M);
          state_q <= S_ADDR;
        end

        S_ADDR: begin
          idx_q   <= idx_w;
          rej_q   <= oow;
          if (oow) state_q <= S_FIN2;
          else     state_q <= S_READ;
        end

        S_READ: begin
          sub_prod_q <= 32'(idx_q) * TICK;
          state_q    <= S_CUR;
        end

        S_CUR: begin
          cur_q    <= cur_w;
          sub_q    <= (32'(offset_lo) != sub_prod_q);
          others_q <= ((b_rd & ~(32'd1 << idx_q[4:0])) != 32'd0);
          state_q  <= S_TOT;
        end

        S_TOT: begin
          tot_q   <= new_tot;
          uf_q    <= (op_q == LVL_SUB) && (shares_q > cur);
          state_q <= S_RMW;
        end

        S_RMW: begin
          wnz_q   <= others_q || (tot_q != '0);
          state_q <= S_SUM;
        end

        S_SUM: begin
          summ[sd][5'(idx_q[WINDOW_LOG2-1:5])] <= wnz_q;
          state_q <= S_SEL;
        end

        S_SEL: begin
          sm_q    <= summ[sd];
          state_q <= S_SRCH;
        end

        S_SRCH: begin
          bw_q    <= bw[WORDS_LOG2-1:0];
          has_q   <= (sm_q != '0);
          state_q <= S_RDW;
        end

        S_RDW: begin
          state_q <= S_BEST;
        end

        S_BEST: begin
          bi_q    <= {bw_q, bb[4:0]};
          state_q <= S_RDQ;
        end

        S_RDQ: begin
          px_q    <= has_q ? base_q + PRICE_W'(bi_q) * PRICE_W'(TICK) : '0;
          state_q <= S_FIN;
        end

        S_FIN: begin
          qty_q   <= has_q ? q_rd : '0;
          chg_a_q <= (has_q != best_vld[sd]) || (px_q != best_px[sd]);
          state_q <= S_FIN2;
        end

        S_FIN2: begin
          if (!rej_q) begin
            best_vld[sd] <= has_q;
            best_px[sd]  <= px_q;
            best_qty[sd] <= qty_q;
          end
          rsp_valid       <= 1'b1;
          rsp_rejected    <= rej_q;
          rsp_subtick     <= sub_q && !rej_q;
          rsp_bbo_changed <= !rej_q && (chg_a_q || (qty_q != best_qty[sd]));
          state_q         <= S_IDLE;
        end

        default: state_q <= S_IDLE;
      endcase
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      outside_count   <= '0;
      subtick_count   <= '0;
      underflow_count <= '0;
    end else begin
      if (state_q == S_ADDR && oow && (outside_count != 32'hFFFF_FFFF))
        outside_count <= outside_count + 1'b1;
      if (state_q == S_RMW && op_q == LVL_ADD && sub_q && (subtick_count != 32'hFFFF_FFFF))
        subtick_count <= subtick_count + 1'b1;
      if (state_q == S_RMW && uf_q && (underflow_count != 32'hFFFF_FFFF))
        underflow_count <= underflow_count + 1'b1;
    end
  end

endmodule
