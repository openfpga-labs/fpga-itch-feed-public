// Formal properties for itch_parser (SymbiYosys, bounded model check).
//
// The wrapper drives the parser with free inputs that obey the AXI-Stream
// source rules, and runs a shadow model next to it. The shadow model collects
// every message from the accepted beats and works out, straight from
// docs/itch_field_map.md and without using the RTL's decode, what the parser
// must do when the tlast beat is accepted. One cycle later the parser outputs
// are compared with that expectation. Lengths and byte offsets are written out
// here on purpose, so a typo in itch_pkg.sv or in the decode is also caught.
//
// Run with: make formal
`default_nettype none

module itch_parser_formal
  import itch_pkg::*;
(
  input wire                   clk,
  input wire                   rst,
  input wire [AXIS_DATA_W-1:0] s_axis_tdata,
  input wire [AXIS_KEEP_W-1:0] s_axis_tkeep,
  input wire                   s_axis_tvalid,
  input wire                   s_axis_tlast,
  input wire                   m_msg_ready
);

  wire        s_axis_tready;
  itch_msg_t  m_msg;
  wire        m_msg_valid;
  wire [31:0] unknown_count;
  wire [31:0] len_err_count;

  itch_parser dut (
    .clk          (clk),
    .rst          (rst),
    .s_axis_tdata (s_axis_tdata),
    .s_axis_tkeep (s_axis_tkeep),
    .s_axis_tvalid(s_axis_tvalid),
    .s_axis_tlast (s_axis_tlast),
    .s_axis_tready(s_axis_tready),
    .m_msg        (m_msg),
    .m_msg_valid  (m_msg_valid),
    .m_msg_ready  (m_msg_ready),
    .unknown_count(unknown_count),
    .len_err_count(len_err_count)
  );

  // ---------------------------------------------------------------- history
  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge clk) f_past_valid <= 1'b1;

  reg                   p_rst, p_tvalid, p_tready, p_tlast, p_mvalid, p_mready;
  reg [AXIS_DATA_W-1:0] p_tdata;
  reg [AXIS_KEEP_W-1:0] p_tkeep;
  itch_msg_t            p_msg;
  reg [31:0]            p_unknown, p_len_err;

  always @(posedge clk) begin
    p_rst     <= rst;
    p_tvalid  <= s_axis_tvalid;
    p_tready  <= s_axis_tready;
    p_tlast   <= s_axis_tlast;
    p_tdata   <= s_axis_tdata;
    p_tkeep   <= s_axis_tkeep;
    p_mvalid  <= m_msg_valid;
    p_mready  <= m_msg_ready;
    p_msg     <= m_msg;
    p_unknown <= unknown_count;
    p_len_err <= len_err_count;
  end

  // ------------------------------------------------------------ assumptions
  // The design starts in reset.
  always @(*) if (!f_past_valid) assume(rst);

  // AXI-Stream source rules: a beat that was offered and not accepted is held
  // unchanged until it is accepted.
  always @(*) begin
    if (f_past_valid && !p_rst && p_tvalid && !p_tready) begin
      assume(s_axis_tvalid);
      assume(s_axis_tdata == p_tdata);
      assume(s_axis_tkeep == p_tkeep);
      assume(s_axis_tlast == p_tlast);
    end
  end

  // Packet format from the interface contract: every beat but the last is
  // full, and the last has at least one valid byte, contiguous from lane 0.
  always @(*) begin
    if (s_axis_tvalid) begin
      assume(s_axis_tkeep != 0);
      assume((s_axis_tkeep & (s_axis_tkeep + 1'b1)) == 0);
      if (!s_axis_tlast) assume(s_axis_tkeep == {AXIS_KEEP_W{1'b1}});
    end
  end

  // ----------------------------------------------------------- shadow model
  function automatic [7:0] fbyte(input [AXIS_DATA_W*MAX_BEATS-1:0] mb, input integer k);
    fbyte = mb[8*k +: 8];
  endfunction

  function automatic [31:0] fbe(input [AXIS_DATA_W*MAX_BEATS-1:0] mb,
                                input integer k, input integer n);
    integer i;
    begin
      fbe = 0;
      for (i = 0; i < n; i = i + 1) fbe = (fbe << 8) | mb[8*(k+i) +: 8];
    end
  endfunction

  function automatic [63:0] fbe64(input [AXIS_DATA_W*MAX_BEATS-1:0] mb, input integer k);
    integer i;
    begin
      fbe64 = 0;
      for (i = 0; i < 8; i = i + 1) fbe64 = (fbe64 << 8) | mb[8*(k+i) +: 8];
    end
  endfunction

  function automatic [47:0] fbe48(input [AXIS_DATA_W*MAX_BEATS-1:0] mb, input integer k);
    integer i;
    begin
      fbe48 = 0;
      for (i = 0; i < 6; i = i + 1) fbe48 = (fbe48 << 8) | mb[8*(k+i) +: 8];
    end
  endfunction

  // Expected length per type, from docs/itch_field_map.md. 0 = not supported.
  function automatic [31:0] spec_len(input [7:0] t);
    case (t)
      "S": spec_len = 12;
      "R": spec_len = 39;
      "A": spec_len = 36;
      "F": spec_len = 40;
      "E": spec_len = 31;
      "C": spec_len = 36;
      "X": spec_len = 23;
      "D": spec_len = 19;
      "U": spec_len = 35;
      default: spec_len = 0;
    endcase
  endfunction

  function automatic [3:0] popcnt8(input [7:0] v);
    integer i;
    begin
      popcnt8 = 0;
      for (i = 0; i < 8; i = i + 1) popcnt8 = popcnt8 + v[i];
    end
  endfunction

  wire accept = s_axis_tvalid && s_axis_tready && !rst;

  // Beats of the message in progress, stored the same way the RTL stores them
  // (the tlast beat is not stored; it is read live).
  reg [AXIS_DATA_W*MAX_BEATS-1:0] sh_mb;
  reg [3:0]                       sh_beats;   // beats seen so far, saturates at 15

  always @(posedge clk) begin
    if (rst) begin
      sh_beats <= 4'd0;
    end else if (accept) begin
      if (s_axis_tlast) begin
        sh_beats <= 4'd0;
      end else begin
        if (sh_beats < MAX_BEATS) sh_mb[sh_beats*AXIS_DATA_W +: AXIS_DATA_W] <= s_axis_tdata;
        if (sh_beats != 4'd15) sh_beats <= sh_beats + 4'd1;
      end
    end
  end

  // The complete message as it stands when the tlast beat is accepted.
  reg [AXIS_DATA_W*MAX_BEATS-1:0] full_mb;
  always @(*) begin
    full_mb = sh_mb;
    if (sh_beats < MAX_BEATS) full_mb[sh_beats*AXIS_DATA_W +: AXIS_DATA_W] = s_axis_tdata;
  end

  wire [7:0]  ev_type = fbyte(full_mb, 0);
  wire [31:0] ev_len  = 8 * sh_beats + popcnt8(s_axis_tkeep);
  wire [31:0] ev_exp  = spec_len(ev_type);

  wire exp_unknown = accept && s_axis_tlast && (ev_exp == 0);
  wire exp_lenerr  = accept && s_axis_tlast && (ev_exp != 0) && (ev_len != ev_exp);
  wire exp_ok      = accept && s_axis_tlast && (ev_exp != 0) && (ev_len == ev_exp);

  // Expected decoded message, from the byte offsets in docs/itch_field_map.md.
  itch_msg_t exp_msg;
  always @(*) begin
    exp_msg              = 0;
    exp_msg.msg_type     = ev_type;
    exp_msg.stock_locate = fbe(full_mb, 1, 2);
    exp_msg.timestamp    = fbe48(full_mb, 5);
    case (ev_type)
      "A", "F": begin
        exp_msg.order_ref = fbe64(full_mb, 11);
        exp_msg.side      = (fbyte(full_mb, 19) == "B");
        exp_msg.shares    = fbe(full_mb, 20, 4);
        exp_msg.price     = fbe(full_mb, 32, 4);
      end
      "E", "C", "X": begin
        exp_msg.order_ref = fbe64(full_mb, 11);
        exp_msg.shares    = fbe(full_mb, 19, 4);
      end
      "D": begin
        exp_msg.order_ref = fbe64(full_mb, 11);
      end
      "U": begin
        exp_msg.order_ref     = fbe64(full_mb, 11);
        exp_msg.new_order_ref = fbe64(full_mb, 19);
        exp_msg.shares        = fbe(full_mb, 27, 4);
        exp_msg.price         = fbe(full_mb, 31, 4);
      end
      default: ;
    endcase
  end

  // What the parser must show one cycle after the tlast beat.
  reg        r_ok, r_unknown, r_lenerr;
  itch_msg_t r_msg;
  always @(posedge clk) begin
    r_ok      <= exp_ok;
    r_unknown <= exp_unknown;
    r_lenerr  <= exp_lenerr;
    r_msg     <= exp_msg;
  end

  // The counters add an event one cycle after the message ends (the event is registered, and
  // cleared by reset), so the check at cycle t+1 uses the event flags of cycle t.
  reg d_unknown, d_lenerr;
  always @(posedge clk) begin
    d_unknown <= r_unknown && !p_rst;
    d_lenerr  <= r_lenerr  && !p_rst;
  end

  wire [31:0] unknown_next = (p_unknown == 32'hFFFF_FFFF) ? p_unknown : p_unknown + 32'd1;
  wire [31:0] len_err_next = (p_len_err == 32'hFFFF_FFFF) ? p_len_err : p_len_err + 32'd1;

  // ------------------------------------------------------------- properties
  // Never accept a beat while a finished message is waiting and not taken.
  always @(*) begin
    if (m_msg_valid && !m_msg_ready) assert(!s_axis_tready);
  end

  always @(posedge clk) begin
    if (f_past_valid) begin
      if (p_rst) begin
        // Reset clears the output and both counters.
        assert(!m_msg_valid);
        assert(unknown_count == 0);
        assert(len_err_count == 0);
      end else begin
        // A message that was not accepted stays, unchanged, until it is.
        if (p_mvalid && !p_mready) begin
          assert(m_msg_valid);
          assert(m_msg == p_msg);
        end

        if (r_ok) begin
          // Good message: forwarded, equal to the field-map decode; no counter moves.
          assert(m_msg_valid);
          assert(m_msg == r_msg);
        end else if (r_unknown) begin
          // Unsupported type: dropped, counted once (saturating).
          assert(!m_msg_valid);
        end else if (r_lenerr) begin
          // Known type, wrong length: dropped, counted once (saturating).
          assert(!m_msg_valid);
        end else begin
          // No message ended: nothing new appears, counters hold, and the
          // output is valid only if it was waiting and not taken.
          assert(m_msg_valid == (p_mvalid && !p_mready));
        end

        // Counters: an event of the previous cycle is counted now (saturating).
        assert(unknown_count == (d_unknown ? unknown_next : p_unknown));
        assert(len_err_count == (d_lenerr  ? len_err_next  : p_len_err));
      end
    end
  end

  // ------------------------------------------------------ reachability covers
  // The shortest good message is 2 beats, so back-to-back messages finish two
  // cycles apart.
  reg p_r_ok, p2_r_ok;
  always @(posedge clk) begin
    p_r_ok  <= r_ok;
    p2_r_ok <= p_r_ok;
  end

  always @(posedge clk) begin
    if (f_past_valid && !p_rst) begin
      cover(r_ok && m_msg.msg_type == "A");
      cover(r_ok && m_msg.msg_type == "F");
      cover(r_ok && m_msg.msg_type == "E");
      cover(r_ok && m_msg.msg_type == "C");
      cover(r_ok && m_msg.msg_type == "X");
      cover(r_ok && m_msg.msg_type == "D");
      cover(r_ok && m_msg.msg_type == "U");
      cover(r_ok && m_msg.msg_type == "S");
      cover(r_ok && m_msg.msg_type == "R");
      cover(r_unknown);
      cover(r_lenerr);
      cover(m_msg_valid && !m_msg_ready && p_mvalid && !p_mready);   // back-pressure
      cover(r_ok && p2_r_ok);                                       // back-to-back messages
    end
  end

endmodule
