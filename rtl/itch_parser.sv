module itch_parser
  import itch_pkg::*;
(
  input  logic                   clk,
  input  logic                   rst,

  // AXI-Stream in: one ITCH message per packet, 8 bytes per beat
  input  logic [AXIS_DATA_W-1:0] s_axis_tdata,
  input  logic [AXIS_KEEP_W-1:0] s_axis_tkeep,
  input  logic                   s_axis_tvalid,
  input  logic                   s_axis_tlast,
  output logic                   s_axis_tready,

  // Decoded message out, with its own valid/ready handshake
  output itch_msg_t              m_msg,
  output logic                   m_msg_valid,
  input  logic                   m_msg_ready,

  // Counters
  output logic [31:0]            unknown_count,
  output logic [31:0]            len_err_count
);

  // Beats of the message being collected, one 64-bit beat per slot.
  logic [AXIS_DATA_W-1:0]         buf_q [MAX_BEATS];
  logic [$clog2(MAX_BEATS+1)-1:0] beat_cnt_q;      // beats stored so far

  // Output register: the decoded message waiting for the downstream block.
  itch_msg_t                      m_msg_q;
  logic                           m_msg_valid_q;

   logic beat_accept;

  assign s_axis_tready = !m_msg_valid_q || m_msg_ready;
  assign beat_accept   = s_axis_tvalid && s_axis_tready;


  always_ff @(posedge clk) begin
    if (rst) begin
      beat_cnt_q <= '0;
    end else if (beat_accept) begin
      if (s_axis_tlast) begin
        beat_cnt_q <= '0;
      end else if (32'(beat_cnt_q) < MAX_BEATS) begin
        buf_q[beat_cnt_q] <= s_axis_tdata;
        beat_cnt_q        <= beat_cnt_q + 1'b1;
      end
    end
  end




  logic [AXIS_DATA_W-1:0] beat_v   [MAX_BEATS];
  logic [7:0]             msg_byte [MAX_MSG_LEN];

  always_comb begin
    for (int i = 0; i < MAX_BEATS; i++) begin
      if (32'(beat_cnt_q) == i) beat_v[i] = s_axis_tdata;
      else                      beat_v[i] = buf_q[i];
    end
    for (int k = 0; k < MAX_MSG_LEN; k++) begin
      msg_byte[k] = beat_v[k / AXIS_KEEP_W][8 * (k % AXIS_KEEP_W) +: 8];
    end
  end

  itch_msg_t dec_msg;

  always_comb begin
    dec_msg              = '0;
    dec_msg.msg_type     = msg_type_e'(msg_byte[0]);
    dec_msg.stock_locate = {msg_byte[1], msg_byte[2]};
    dec_msg.timestamp    = {msg_byte[5], msg_byte[6], msg_byte[7],
                            msg_byte[8], msg_byte[9], msg_byte[10]};

    case (msg_byte[0])
      MSG_ORDER_ADD, MSG_ADD_MPID: begin
        dec_msg.order_ref = {msg_byte[11], msg_byte[12], msg_byte[13], msg_byte[14],
                             msg_byte[15], msg_byte[16], msg_byte[17], msg_byte[18]};
        if (msg_byte[19] == "B") dec_msg.side = SIDE_BUY;
        else                     dec_msg.side = SIDE_SELL;
        dec_msg.shares    = {msg_byte[20], msg_byte[21], msg_byte[22], msg_byte[23]};
        dec_msg.price     = {msg_byte[32], msg_byte[33], msg_byte[34], msg_byte[35]};
      end

      MSG_EXEC, MSG_EXEC_PX, MSG_CANCEL: begin
        dec_msg.order_ref = {msg_byte[11], msg_byte[12], msg_byte[13], msg_byte[14],
                             msg_byte[15], msg_byte[16], msg_byte[17], msg_byte[18]};
        dec_msg.shares    = {msg_byte[19], msg_byte[20], msg_byte[21], msg_byte[22]};
      end

      MSG_DELETE: begin
        dec_msg.order_ref = {msg_byte[11], msg_byte[12], msg_byte[13], msg_byte[14],
                             msg_byte[15], msg_byte[16], msg_byte[17], msg_byte[18]};
      end

      MSG_REPLACE: begin
        dec_msg.order_ref     = {msg_byte[11], msg_byte[12], msg_byte[13], msg_byte[14],
                                 msg_byte[15], msg_byte[16], msg_byte[17], msg_byte[18]};
        dec_msg.new_order_ref = {msg_byte[19], msg_byte[20], msg_byte[21], msg_byte[22],
                                 msg_byte[23], msg_byte[24], msg_byte[25], msg_byte[26]};
        dec_msg.shares        = {msg_byte[27], msg_byte[28], msg_byte[29], msg_byte[30]};
        dec_msg.price         = {msg_byte[31], msg_byte[32], msg_byte[33], msg_byte[34]};
      end

      default: ;
    endcase
  end


  logic        last_fire;
  logic [31:0] expected_len;
  logic [31:0] actual_len;
  logic        type_ok;
  logic        len_ok;
  logic        good_msg;
  logic        unknown_evt;
  logic        len_err_evt;

  assign last_fire    = beat_accept && s_axis_tlast;
  assign expected_len = 32'(msg_len(msg_byte[0]));
  assign actual_len   = 32'(AXIS_KEEP_W) * 32'(beat_cnt_q) + 32'($countones(s_axis_tkeep));
  assign type_ok      = (expected_len != 32'd0);
  assign len_ok       = (actual_len == expected_len);
  assign good_msg     = last_fire && type_ok && len_ok;
  assign unknown_evt  = last_fire && !type_ok;
  assign len_err_evt  = last_fire && type_ok && !len_ok;

  assign m_msg       = m_msg_q;
  assign m_msg_valid = m_msg_valid_q;

  // The message register loads on every last beat; only m_msg_valid_q waits for the length
  // check (good_msg). A bad message leaves garbage in m_msg_q with m_msg_valid low, which is
  // safe: a beat is only accepted when the register is empty or being taken this cycle.
  always_ff @(posedge clk) begin
    if (last_fire) m_msg_q <= dec_msg;
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      m_msg_valid_q <= 1'b0;
    end else if (good_msg) begin
      m_msg_valid_q <= 1'b1;
    end else if (m_msg_ready) begin
      m_msg_valid_q <= 1'b0;
    end
  end

  // The counters count the events one cycle later, so the length check does not feed their enables.
  logic unknown_evt_q, len_err_evt_q;
  always_ff @(posedge clk) begin
    if (rst) begin
      unknown_evt_q <= 1'b0;
      len_err_evt_q <= 1'b0;
    end else begin
      unknown_evt_q <= unknown_evt;
      len_err_evt_q <= len_err_evt;
    end
  end

  // Saturating 32-bit counters.
  always_ff @(posedge clk) begin
    if (rst) begin
      unknown_count <= '0;
      len_err_count <= '0;
    end else begin
      if (unknown_evt_q && (unknown_count != 32'hFFFF_FFFF)) unknown_count <= unknown_count + 1'b1;
      if (len_err_evt_q && (len_err_count != 32'hFFFF_FFFF)) len_err_count <= len_err_count + 1'b1;
    end
  end



endmodule
