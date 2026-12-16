// order_book_tob: the order book controller. It takes one decoded message at a time
// (with the stock index from symbol_filter), asks order_table and price_levels to
// update the book, and gives one bbo_t when the best bid or best ask of that stock
// changed. The rules per message are in docs/design_order_book.md, section 6.2.
//
//   A, F    insert the order; add its shares at its price (if the price is outside
//           the window, remove the order again)
//   D       delete the order; remove its shares from its price
//   E, C, X reduce the order; remove the shares taken off from the order's own price
//   U       delete the old order, insert the new one on the same side, move the shares
//   other   ignored
//
// An order that is not in the table is counted (miss_count) and nothing else happens.
// The bbo_t has the stock locate of the message.
module order_book_tob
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
  input  logic                                 rst,    // hard reset: everything, the counters included
  input  logic                                 clear,  // day clear: empties the book; the counters are kept

  // Message and stock index from symbol_filter
  // verilator lint_off UNUSEDSIGNAL
  input  itch_msg_t                            s_msg,      // the timestamp is not used
  // verilator lint_on UNUSEDSIGNAL
  input  logic [SYM_W-1:0]                     s_sym,
  input  logic                                 s_msg_valid,
  output logic                                 s_msg_ready,

  // Price of tick 0 of each watchlist entry (static)
  input  logic [N_SYMBOLS-1:0][PRICE_W-1:0]    cfg_base,

  // One bbo_t per change of a best bid or best ask
  output bbo_t                                 m_bbo,
  output logic                                 m_bbo_valid,
  input  logic                                 m_bbo_ready,

  // Counters (32 bits, saturating)
  output logic [31:0]                          miss_count,           // order not in the table
  output logic [31:0]                          table_full_count,     // order dropped, both ways of its set taken
  output logic [31:0]                          dup_count,            // insert of a reference already stored
  output logic [31:0]                          tbl_underflow_count, // reduce by more than the order held
  output logic [31:0]                          outside_count,        // order dropped, price outside the window
  output logic [31:0]                          subtick_count,        // order added to the tick below its price
  output logic [31:0]                          lvl_underflow_count   // remove of more than a tick held
);

  typedef enum logic [3:0] {
    S_IDLE,
    S_INS,  S_INSW,     // order_table insert: request, wait for the response
    S_DEL,  S_DELW,     // order_table delete
    S_RED,  S_REDW,     // order_table reduce
    S_SUBO, S_SUBOW,    // price_levels: remove the shares of the old entry
    S_ADD,  S_ADDW,     // price_levels: add the shares of the new order
    S_UNDO, S_UNDOW,    // order_table delete, to undo an insert whose price was rejected
    S_OUT               // give the bbo_t
  } state_e;

  state_e state_q;

  // The message being worked on
  msg_type_e                type_q;
  logic [LOCATE_W-1:0]      loc_q;
  logic [SYM_W-1:0]         sym_q;
  logic [ORDER_REF_W-1:0]   ref_q, nref_q;
  side_e                    side_q;
  logic [PRICE_W-1:0]       price_q;
  logic [SHARE_W-1:0]       shares_q;
  // The old entry whose shares leave the book
  side_e                    o_side_q;
  logic [PRICE_W-1:0]       o_price_q;
  logic [SHARE_W-1:0]       o_amt_q;
  logic                     chg_q;        // a best price or quantity changed during this message
  logic                     ins_done_q;   // the insert of this message has been answered

  assign s_msg_ready = (state_q == S_IDLE);

  // The reference that is inserted (and removed again on an undo): the new one for U
  wire [ORDER_REF_W-1:0] ins_ref = (type_q == MSG_REPLACE) ? nref_q : ref_q;

  // -------------------------------------------------------------------------
  // order_table
  // -------------------------------------------------------------------------
  logic                  tbl_req_valid, tbl_req_ready;
  order_op_e             tbl_req_op;
  logic [ORDER_REF_W-1:0] tbl_req_ref;
  logic                  tbl_rsp_valid, tbl_rsp_found, tbl_rsp_overflow, tbl_rsp_dup;
  side_e                 tbl_rsp_side;
  logic [PRICE_W-1:0]    tbl_rsp_price;
  logic [SHARE_W-1:0]    tbl_rsp_shares, tbl_rsp_shares_new;

  always_comb begin
    tbl_req_valid = (state_q == S_INS) || (state_q == S_DEL) || (state_q == S_RED) || (state_q == S_UNDO);
    tbl_req_ref   = ((state_q == S_INS) || (state_q == S_UNDO)) ? ins_ref : ref_q;
    if (state_q == S_INS)      tbl_req_op = ORD_INSERT;
    else if (state_q == S_RED) tbl_req_op = ORD_REDUCE;
    else                       tbl_req_op = ORD_DELETE;
  end

  // verilator lint_off PINCONNECTEMPTY
  order_table #(.SETS_LOG2(SETS_LOG2), .WAYS(WAYS), .HASHED(HASHED)) u_tbl (
    .clk(clk), .rst(rst), .clear(clear),
    .req_valid(tbl_req_valid), .req_ready(tbl_req_ready), .req_op(tbl_req_op),
    .req_ref(tbl_req_ref), .req_side(side_q), .req_price(price_q), .req_shares(shares_q),
    .rsp_valid(tbl_rsp_valid), .rsp_found(tbl_rsp_found), .rsp_overflow(tbl_rsp_overflow),
    .rsp_dup(tbl_rsp_dup), .rsp_side(tbl_rsp_side), .rsp_price(tbl_rsp_price),
    .rsp_shares(tbl_rsp_shares), .rsp_shares_new(tbl_rsp_shares_new),
    .busy(),
    .overflow_count(table_full_count), .dup_count(dup_count), .underflow_count(tbl_underflow_count)
  );

  // -------------------------------------------------------------------------
  // price_levels
  // -------------------------------------------------------------------------
  logic                  lvl_req_valid, lvl_req_ready;
  lvl_op_e               lvl_req_op;
  side_e                 lvl_req_side;
  logic [PRICE_W-1:0]    lvl_req_price;
  logic [SHARE_W-1:0]    lvl_req_shares;
  logic                  lvl_rsp_valid, lvl_rsp_rejected, lvl_rsp_changed;
  logic                  lvl_bid_valid, lvl_ask_valid;
  logic [PRICE_W-1:0]    lvl_bid_px, lvl_ask_px;
  logic [SHARE_W-1:0]    lvl_bid_qty, lvl_ask_qty;

  always_comb begin
    lvl_req_valid = (state_q == S_SUBO) || (state_q == S_ADD);
    if (state_q == S_SUBO) begin
      lvl_req_op     = LVL_SUB;
      lvl_req_side   = o_side_q;
      lvl_req_price  = o_price_q;
      lvl_req_shares = o_amt_q;
    end else begin
      lvl_req_op     = LVL_ADD;
      lvl_req_side   = side_q;
      lvl_req_price  = price_q;
      lvl_req_shares = shares_q;
    end
  end

  price_levels #(.N_SYMBOLS(N_SYMBOLS), .WINDOW_LOG2(WINDOW_LOG2), .TICK(TICK)) u_lvl (
    .clk(clk), .rst(rst), .clear(clear),
    .req_valid(lvl_req_valid), .req_ready(lvl_req_ready), .req_op(lvl_req_op),
    .req_sym(sym_q), .req_side(lvl_req_side), .req_price(lvl_req_price),
    .req_shares(lvl_req_shares), .req_base(cfg_base[sym_q]),
    .rsp_valid(lvl_rsp_valid), .rsp_rejected(lvl_rsp_rejected), .rsp_subtick(),
    .rsp_bbo_changed(lvl_rsp_changed),
    .rsp_bid_valid(lvl_bid_valid), .rsp_bid_px(lvl_bid_px), .rsp_bid_qty(lvl_bid_qty),
    .rsp_ask_valid(lvl_ask_valid), .rsp_ask_px(lvl_ask_px), .rsp_ask_qty(lvl_ask_qty),
    .outside_count(outside_count), .subtick_count(subtick_count), .underflow_count(lvl_underflow_count)
  );
  // verilator lint_on PINCONNECTEMPTY

  // -------------------------------------------------------------------------
  // Control
  // -------------------------------------------------------------------------
  always_ff @(posedge clk) begin
    if (m_bbo_ready) m_bbo_valid <= 1'b0;

    if (rst || clear) begin
      state_q     <= S_IDLE;
      m_bbo_valid <= 1'b0;
    end else begin
      case (state_q)
        S_IDLE: begin
          if (s_msg_valid) begin
            type_q     <= s_msg.msg_type;
            loc_q      <= s_msg.stock_locate;
            sym_q      <= s_sym;
            ref_q      <= s_msg.order_ref;
            nref_q     <= s_msg.new_order_ref;
            side_q     <= s_msg.side;
            price_q    <= s_msg.price;
            shares_q   <= s_msg.shares;
            chg_q      <= 1'b0;
            ins_done_q <= 1'b0;
            case (s_msg.msg_type)
              MSG_ORDER_ADD, MSG_ADD_MPID:        state_q <= S_INS;
              MSG_DELETE, MSG_REPLACE:            state_q <= S_DEL;
              MSG_EXEC, MSG_EXEC_PX, MSG_CANCEL:  state_q <= S_RED;
              default: ;
            endcase
          end
        end

        S_INS:  if (tbl_req_ready) state_q <= S_INSW;
        S_INSW: begin
          if (tbl_rsp_valid) begin
            ins_done_q <= 1'b1;
            if (tbl_rsp_overflow) begin
              state_q <= S_OUT;
            end else if (tbl_rsp_dup) begin
              o_side_q  <= tbl_rsp_side;
              o_price_q <= tbl_rsp_price;
              o_amt_q   <= tbl_rsp_shares;
              state_q   <= S_SUBO;
            end else begin
              state_q <= S_ADD;
            end
          end
        end

        S_DEL:  if (tbl_req_ready) state_q <= S_DELW;
        S_DELW: begin
          if (tbl_rsp_valid) begin
            side_q    <= tbl_rsp_side;      // a Replace keeps the side of the old order
            o_side_q  <= tbl_rsp_side;
            o_price_q <= tbl_rsp_price;
            o_amt_q   <= tbl_rsp_shares;
            if (tbl_rsp_found) state_q <= S_SUBO;
            else               state_q <= S_IDLE;
          end
        end

        S_RED:  if (tbl_req_ready) state_q <= S_REDW;
        S_REDW: begin
          if (tbl_rsp_valid) begin
            o_side_q  <= tbl_rsp_side;
            o_price_q <= tbl_rsp_price;
            o_amt_q   <= tbl_rsp_shares - tbl_rsp_shares_new;
            if (tbl_rsp_found) state_q <= S_SUBO;
            else               state_q <= S_IDLE;
          end
        end

        S_SUBO:  if (lvl_req_ready) state_q <= S_SUBOW;
        S_SUBOW: begin
          if (lvl_rsp_valid) begin
            chg_q <= chg_q || lvl_rsp_changed;
            if (ins_done_q)                 state_q <= S_ADD;   // after a duplicate insert
            else if (type_q == MSG_REPLACE) state_q <= S_INS;
            else                            state_q <= S_OUT;
          end
        end

        S_ADD:  if (lvl_req_ready) state_q <= S_ADDW;
        S_ADDW: begin
          if (lvl_rsp_valid) begin
            chg_q <= chg_q || lvl_rsp_changed;
            if (lvl_rsp_rejected) state_q <= S_UNDO;
            else                  state_q <= S_OUT;
          end
        end

        S_UNDO:  if (tbl_req_ready) state_q <= S_UNDOW;
        S_UNDOW: if (tbl_rsp_valid) state_q <= S_OUT;

        S_OUT: begin
          if (!chg_q) begin
            state_q <= S_IDLE;
          end else if (!m_bbo_valid || m_bbo_ready) begin
            m_bbo.stock_locate <= loc_q;
            m_bbo.bid_px       <= lvl_bid_px;
            m_bbo.bid_qty      <= lvl_bid_qty;
            m_bbo.ask_px       <= lvl_ask_px;
            m_bbo.ask_qty      <= lvl_ask_qty;
            m_bbo.bid_valid    <= lvl_bid_valid;
            m_bbo.ask_valid    <= lvl_ask_valid;
            m_bbo_valid        <= 1'b1;
            state_q            <= S_IDLE;
          end
        end

        default: state_q <= S_IDLE;
      endcase
    end
  end

  // An order that the table does not know
  always_ff @(posedge clk) begin
    if (rst) miss_count <= '0;
    else if (tbl_rsp_valid && !tbl_rsp_found && (state_q == S_DELW || state_q == S_REDW) &&
             (miss_count != 32'hFFFF_FFFF))
      miss_count <= miss_count + 1'b1;
  end

endmodule
