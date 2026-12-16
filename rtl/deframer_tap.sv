// deframer_tap: a read-only tap of the deframer output stream (docs/design_frontend.md, 6.1).
//
//   moldudp64_deframer -+-> itch_parser -> ...
//                       +-> deframer_tap -> ev_*
//
// It only looks at tdata, tkeep and tlast of the beats that are transferred (tvalid and
// tready both 1). It has no ready output and never back-pressures, so the stream it watches
// is not changed in any way.
//
// One cycle after the last beat of a message is transferred, ev_valid is 1 for one cycle and
// ev_* describe that message. ev_* stay unchanged until the end of that cycle even if the
// next message starts in it.
//   ev_type    byte 0
//   ev_locate  bytes 1-2
//   ev_code    byte 11  (S message: the event code)
//   ev_ticker  bytes 11-18, byte 11 in the top byte (R message: the stock name, space padded)
// ev_code and ev_ticker are meaningful only for S and R. A message too short to hold a byte
// reads that byte as 0 in ev_ticker, or as whatever the bus carried in ev_code.
module deframer_tap (
  input  logic        clk,
  input  logic        rst,

  // The deframer's m_axis_*, in parallel with the parser
  input  logic [63:0] t_axis_tdata,
  input  logic [7:0]  t_axis_tkeep,
  input  logic        t_axis_tvalid,
  input  logic        t_axis_tready,
  input  logic        t_axis_tlast,

  output logic        ev_valid,
  output logic [7:0]  ev_type,
  output logic [15:0] ev_locate,
  output logic [63:0] ev_ticker,
  output logic [7:0]  ev_code
);

  logic [1:0] beat;                       // 0, 1, 2; 3 for every later beat of the message
  logic       xfer;

  // tkeep is not needed: the fields sit at fixed lanes of the first three beats.
  logic [7:0] unused_keep;
  assign unused_keep = t_axis_tkeep;

  assign xfer = t_axis_tvalid && t_axis_tready;

  always_ff @(posedge clk) begin
    if (rst) begin
      beat     <= 2'd0;
      ev_valid <= 1'b0;
    end else begin
      ev_valid <= xfer && t_axis_tlast;
      if (xfer) begin
        if (t_axis_tlast)   beat <= 2'd0;
        else if (beat != 3) beat <= beat + 2'd1;
      end
    end
  end

  always_ff @(posedge clk) begin
    if (xfer) begin
      case (beat)
        2'd0: begin                       // bytes 0-7: type, locate
          ev_type   <= t_axis_tdata[7:0];
          ev_locate <= {t_axis_tdata[15:8], t_axis_tdata[23:16]};
          ev_ticker <= 64'd0;
        end
        2'd1: begin                       // bytes 8-15: byte 11 is lane 3 ... byte 15 is lane 7
          ev_code               <= t_axis_tdata[31:24];
          ev_ticker[63:24]      <= {t_axis_tdata[31:24], t_axis_tdata[39:32], t_axis_tdata[47:40],
                                    t_axis_tdata[55:48], t_axis_tdata[63:56]};
        end
        2'd2: begin                       // bytes 16-23: bytes 16-18 are lanes 0-2
          ev_ticker[23:0]       <= {t_axis_tdata[7:0], t_axis_tdata[15:8], t_axis_tdata[23:16]};
        end
        default: ;
      endcase
    end
  end

endmodule
