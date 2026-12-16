// day_clear: resets the book at the start of a new trading day (docs/design_frontend.md, 6.3).
//
// On a System Event message with event code "O" (start of messages), seen on the deframer_tap
// ev_* outputs, day_rst is high for 2 cycles. day_rst is also high while rst is. It is
// connected to the reset of order_book_tob, symbol_directory (clear) and symbol_lookup; the
// book then sweeps its RAMs as after any reset. Other event codes do nothing.
//
// Limits (design_frontend.md, section 3): the clear acts when the event leaves the deframer,
// so up to about three earlier messages can still be inside the parser, filter and book and
// are applied after it; the book counters are cleared with the book. clear_count is not
// cleared by the clear, only by rst.
module day_clear (
  input  logic        clk,
  input  logic        rst,

  input  logic        ev_valid,
  input  logic [7:0]  ev_type,
  input  logic [7:0]  ev_code,

  output logic        day_rst,
  output logic [31:0] clear_count
);

  localparam logic [7:0] TYPE_S    = 8'h53;   // "S": System Event
  localparam logic [7:0] CODE_OPEN = 8'h4F;   // "O": start of messages

  logic       trigger;
  logic [1:0] hold;

  assign trigger = ev_valid && ev_type == TYPE_S && ev_code == CODE_OPEN;
  assign day_rst = rst || hold != 2'd0;

  always_ff @(posedge clk) begin
    if (rst) begin
      hold        <= 2'd0;
      clear_count <= 32'd0;
    end else begin
      if (trigger) begin
        hold <= 2'd2;
        if (clear_count != 32'hFFFF_FFFF) clear_count <= clear_count + 32'd1;
      end else if (hold != 2'd0) begin
        hold <= hold - 2'd1;
      end
    end
  end

endmodule
