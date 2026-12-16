// order_table: remembers every live order so that messages carrying only an
// order reference (E, C, X, D, U) can be resolved to a side, price and shares.
//
// Organisation: 2^SETS_LOG2 sets of WAYS ways. The set comes from the order
// reference: its low SETS_LOG2 bits (HASHED = 0) or the hash of
// docs/design_order_book.md section 4.1 (HASHED = 1). The bits above the low
// SETS_LOG2 are stored as a tag, which is enough to tell references apart in both
// modes. All ways are read together and the tags compared. Orders from different
// symbols share the table only if the controller inserts them; an order that is
// not found is normal.
//
// One request at a time, four register stages after the read so that each
// stage fits one 156.25 MHz cycle:
//   cycle 0  req_valid and req_ready: the request is accepted, the RAMs are read
//   cycle 1  match:   tag compare of every way, one valid and one free bit per way
//   cycle 2  select:  first hit and first free way, the hit entry is picked
//   cycle 3  execute: new entry, shares arithmetic and the answer are computed
//   cycle 4  write:   the new entry is written from registers
//   cycle 5  rsp_valid for one cycle; req_ready is high again (the next request
//            may be issued in this same cycle)
//
// The response carries the entry as it was BEFORE the operation, so the caller
// can adjust the price level. The RAMs are cleared by a sweep after reset; busy
// is high and req_ready low until it finishes (2^SETS_LOG2 cycles).
module order_table
  import itch_pkg::*;
#(
  parameter int unsigned SETS_LOG2 = ORDER_SETS_LOG2,
  parameter int unsigned WAYS      = ORDER_WAYS,
  parameter int unsigned HASHED    = ORDER_HASHED
) (
  input  logic                    clk,
  input  logic                    rst,    // hard reset: everything, the counters included
  input  logic                    clear,  // day clear: empties the table; the counters are kept

  // Request
  input  logic                    req_valid,
  output logic                    req_ready,
  input  order_op_e               req_op,
  input  logic [ORDER_REF_W-1:0]  req_ref,
  input  side_e                   req_side,      // INSERT
  input  logic [PRICE_W-1:0]      req_price,     // INSERT
  input  logic [SHARE_W-1:0]      req_shares,    // INSERT: size; REDUCE: shares to remove

  // Response, one cycle pulse
  output logic                    rsp_valid,
  output logic                    rsp_found,     // order existed; for INSERT: it was stored
  output logic                    rsp_overflow,  // INSERT found no free way
  output logic                    rsp_dup,       // INSERT found the reference already stored and overwrote it (rsp_side, rsp_price, rsp_shares hold the old entry)
  output side_e                   rsp_side,      // entry before the operation
  output logic [PRICE_W-1:0]      rsp_price,
  output logic [SHARE_W-1:0]      rsp_shares,
  output logic [SHARE_W-1:0]      rsp_shares_new, // shares after the operation (0 = removed)

  // Status and counters (32 bits, saturating)
  output logic                    busy,
  output logic [31:0]             overflow_count, // INSERT dropped, every way taken
  output logic [31:0]             dup_count,      // INSERT of a reference already present
  output logic [31:0]             underflow_count // REDUCE by more than the shares held
);

  localparam int unsigned NSETS = 32'd1 << SETS_LOG2;
  localparam int unsigned TAG_W = ORDER_REF_W - SETS_LOG2;
  localparam int unsigned WAY_W = (WAYS > 1) ? $clog2(WAYS) : 1;

  typedef struct packed {
    logic               valid;
    logic [TAG_W-1:0]   tag;
    side_e              side;
    logic [PRICE_W-1:0] price;
    logic [SHARE_W-1:0] shares;
  } entry_t;

  typedef enum logic [2:0] {
    S_SWEEP,    // clearing the RAMs after reset
    S_IDLE,     // ready for a request
    S_RD,       // RAM read, address from the registered reference
    S_RD2,      // RAM output register
    S_MATCH,    // RAM data available: tag compare per way
    S_SELECT,   // pick the hit way, the free way and the hit entry
    S_EXEC,     // work out the new entry and the answer
    S_WRITE     // write the new entry
  } state_e;

  state_e               state_q;

  // One RAM per way, all read together. Synchronous read.
  logic [WAYS-1:0][$bits(entry_t)-1:0] rd_q;   // packed: the entry of each way as read

  // The request being worked on
  order_op_e               op_q;
  side_e                   side_q;
  logic [PRICE_W-1:0]      price_q;
  logic [SHARE_W-1:0]      shares_q;

  // The set of a reference (section 4.1 of the design document)
  // verilator lint_off UNUSEDSIGNAL
  function automatic logic [SETS_LOG2-1:0] set_of(input logic [ORDER_REF_W-1:0] r);
    logic [ORDER_REF_W-1:0] h;
    h = (HASHED != 0) ? (r ^ (r >> SETS_LOG2) ^ (r >> (2 * SETS_LOG2))) : r;
    return h[SETS_LOG2-1:0];
  endfunction
  // verilator lint_on UNUSEDSIGNAL

  // The set index is a register: the sweep counter while clearing, then the set of the request
  logic [SETS_LOG2-1:0]    idx_q;
  logic [TAG_W-1:0]        tag_q;      // the tag of the request: the reference above the set bits

  assign busy      = (state_q == S_SWEEP);
  assign req_ready = (state_q == S_IDLE);

  wire req_accept = req_valid && req_ready;

  // -------------------------------------------------------------------------
  // Match stage: one valid and one free bit per way, registered
  // -------------------------------------------------------------------------
  logic [WAYS-1:0] way_hit_q, way_free_q;

  for (genvar w = 0; w < WAYS; w++) begin : g_match
    // verilator lint_off UNUSEDSIGNAL
    entry_t way_e;           // only valid and tag are looked at
    // verilator lint_on UNUSEDSIGNAL
    assign way_e = entry_t'(rd_q[w]);
    always_ff @(posedge clk) begin
      way_hit_q[w]  <= way_e.valid && (way_e.tag == tag_q);
      way_free_q[w] <= !way_e.valid;
    end
  end

  // -------------------------------------------------------------------------
  // Select stage: the lowest way wins; the hit entry is picked and registered
  // -------------------------------------------------------------------------
  logic             hit, free;
  logic [WAY_W-1:0] hit_way, free_way;

  always_comb begin
    // Scan from the top so the last assignment is way 0.
    hit      = 1'b0;
    free     = 1'b0;
    hit_way  = '0;
    free_way = '0;
    for (int w = WAYS - 1; w >= 0; w--) begin
      if (way_hit_q[w]) begin
        hit     = 1'b1;
        hit_way = WAY_W'(w);
      end
      if (way_free_q[w]) begin
        free     = 1'b1;
        free_way = WAY_W'(w);
      end
    end
  end

  logic                         hit_q, free_q;
  logic [WAY_W-1:0]             hit_way_q, free_way_q;
  logic [$bits(entry_t)-1:0]    hit_entry_raw_q;

  always_ff @(posedge clk) begin
    hit_q           <= hit;
    free_q          <= free;
    hit_way_q       <= hit_way;
    free_way_q      <= free_way;
    hit_entry_raw_q <= rd_q[hit_way];
  end

  // -------------------------------------------------------------------------
  // Execute stage (combinational from the registers above): what to write and
  // what to answer; registered at the end of the stage
  // -------------------------------------------------------------------------
  logic             we;
  logic [WAY_W-1:0] wr_way;
  entry_t           hit_entry;
  entry_t           new_entry;
  entry_t           wdata;

  logic                rsp_found_d, rsp_overflow_d;
  side_e               rsp_side_d;
  logic [PRICE_W-1:0]  rsp_price_d;
  logic [SHARE_W-1:0]  rsp_shares_d, rsp_shares_new_d;
  logic                overflow_evt, dup_evt, underflow_evt;

  always_comb begin
    hit_entry = entry_t'(hit_entry_raw_q);

    new_entry        = '0;
    new_entry.valid  = 1'b1;
    new_entry.tag    = tag_q;
    new_entry.side   = side_q;
    new_entry.price  = price_q;
    new_entry.shares = shares_q;

    we     = 1'b0;
    wr_way = hit_way_q;
    wdata  = '0;

    rsp_found_d      = 1'b0;
    rsp_overflow_d   = 1'b0;
    rsp_side_d       = SIDE_SELL;
    rsp_price_d      = '0;
    rsp_shares_d     = '0;
    rsp_shares_new_d = '0;
    overflow_evt     = 1'b0;
    dup_evt          = 1'b0;
    underflow_evt    = 1'b0;

    if (hit_q) begin
      rsp_side_d   = hit_entry.side;
      rsp_price_d  = hit_entry.price;
      rsp_shares_d = hit_entry.shares;
    end

    case (op_q)
      ORD_LOOKUP: begin
        rsp_found_d      = hit_q;
        rsp_shares_new_d = rsp_shares_d;
      end

      ORD_INSERT: begin
        if (hit_q) begin
          // Same reference again: overwrite and count it.
          dup_evt          = 1'b1;
          rsp_found_d      = 1'b1;
          wdata            = new_entry;
          we               = 1'b1;
          rsp_shares_new_d = shares_q;
        end else if (free_q) begin
          rsp_found_d      = 1'b1;
          wdata            = new_entry;
          we               = 1'b1;
          wr_way           = free_way_q;
          rsp_shares_new_d = shares_q;
        end else begin
          overflow_evt   = 1'b1;
          rsp_overflow_d = 1'b1;
        end
      end

      ORD_DELETE: begin
        rsp_found_d = hit_q;
        we          = hit_q;
        wdata       = '0;
      end

      ORD_REDUCE: begin
        rsp_found_d = hit_q;
        we          = hit_q;
        if (hit_q) begin
          if (shares_q >= hit_entry.shares) begin
            // Everything is gone (or more than was held): remove the order.
            underflow_evt    = (shares_q > hit_entry.shares);
            wdata            = '0;
            rsp_shares_new_d = '0;
          end else begin
            wdata            = hit_entry;
            wdata.shares     = hit_entry.shares - shares_q;
            rsp_shares_new_d = wdata.shares;
          end
        end
      end

      default: ;
    endcase
  end

  // The write, registered so the RAM inputs come straight from flip-flops
  logic                      we_q;
  logic [WAY_W-1:0]          wr_way_q;
  logic [$bits(entry_t)-1:0] wdata_q;

  // -------------------------------------------------------------------------
  // RAMs: sweep clears every way; otherwise write on the write cycle.
  // All ways are read together when a request is accepted and the data is held.
  // -------------------------------------------------------------------------

  // One flat-word memory per way (the form a synthesis tool maps to block RAM):
  // exactly one write statement (the sweep or the request, selected before the write) and
  // one registered read port.
  wire                         sweeping = (state_q == S_SWEEP);
  wire [SETS_LOG2-1:0]         wr_addr  = idx_q;
  wire [$bits(entry_t)-1:0]    wr_data  = wdata_q;   // zero during the sweep (cleared with the state)

  for (genvar w = 0; w < WAYS; w++) begin : g_way
    (* ram_style = "block" *) logic [$bits(entry_t)-1:0] mem [NSETS];
    logic [$bits(entry_t)-1:0] rd_way, rd_way2;
    wire wr_en = sweeping || (state_q == S_WRITE && we_q && wr_way_q == WAY_W'(w));

    always_ff @(posedge clk) begin
      if (wr_en) mem[wr_addr] <= wr_data;
      if (state_q == S_RD) rd_way <= mem[idx_q];   // held while the request is worked on
      rd_way2 <= rd_way;                          // second register: the RAM output register
    end

    assign rd_q[w] = rd_way2;
  end


  // -------------------------------------------------------------------------
  // Control, response and counters
  // -------------------------------------------------------------------------
  always_ff @(posedge clk) begin
    rsp_valid <= 1'b0;

    if (rst || clear) begin
      state_q     <= S_SWEEP;
      idx_q       <= '0;
      wdata_q     <= '0;
    end else begin
      case (state_q)
        S_SWEEP: begin
          idx_q <= idx_q + 1'b1;
          if (idx_q == SETS_LOG2'(NSETS - 1)) state_q <= S_IDLE;
        end

        S_IDLE: begin
          if (req_accept) begin
            op_q     <= req_op;
            tag_q    <= req_ref[ORDER_REF_W-1:SETS_LOG2];
            idx_q    <= set_of(req_ref);
            side_q   <= req_side;
            price_q  <= req_price;
            shares_q <= req_shares;
            state_q  <= S_RD;
          end
        end

        S_RD:  state_q <= S_RD2;

        S_RD2: state_q <= S_MATCH;

        S_MATCH: state_q <= S_SELECT;

        S_SELECT: state_q <= S_EXEC;

        S_EXEC: begin
          we_q           <= we;
          wr_way_q       <= wr_way;
          wdata_q        <= $bits(entry_t)'(wdata);
          rsp_found      <= rsp_found_d;
          rsp_overflow   <= rsp_overflow_d;
          rsp_dup        <= dup_evt;
          rsp_side       <= rsp_side_d;
          rsp_price      <= rsp_price_d;
          rsp_shares     <= rsp_shares_d;
          rsp_shares_new <= rsp_shares_new_d;
          state_q        <= S_WRITE;
        end

        S_WRITE: begin
          rsp_valid <= 1'b1;
          state_q   <= S_IDLE;
        end

        default: state_q <= S_SWEEP;
      endcase
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      overflow_count  <= '0;
      dup_count       <= '0;
      underflow_count <= '0;
    end else if (state_q == S_EXEC) begin
      if (overflow_evt  && (overflow_count  != 32'hFFFF_FFFF)) overflow_count  <= overflow_count  + 1'b1;
      if (dup_evt       && (dup_count       != 32'hFFFF_FFFF)) dup_count       <= dup_count       + 1'b1;
      if (underflow_evt && (underflow_count != 32'hFFFF_FFFF)) underflow_count <= underflow_count + 1'b1;
    end
  end

endmodule
