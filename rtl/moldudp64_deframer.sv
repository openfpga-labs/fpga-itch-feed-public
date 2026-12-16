// moldudp64_deframer.sv — MoldUDP64 packet to ITCH message stream
//
// Input : one MoldUDP64 UDP payload per AXI-Stream packet.
// Output: one ITCH message per AXI-Stream packet (byte 0 in lane 0, tkeep
//         contiguous from lane 0 on the last beat), see interface_spec.md
//         section 2.
//
// Architecture (store and forward, one packet at a time):
//
//   RX   : write every beat into a packet buffer (2**ADDR_W beats).
//   HDR  : read the first three words (the 20-byte header).
//   CHK  : decode session / sequence / count and apply the receive rules of
//          docs/architecture.md section 3.1.
//   LEN  : read the 2-byte length of the next message block.
//   CALC : work out where the message starts and ends (own cycle for timing).
//   CMP  : check the message against the end of the packet.
//   CMD  : give byte_realign the start lane (offset) and length.
//   FEED : send the buffer beats that contain the message to byte_realign as
//          a mini-packet (first byte at lane `offset`, tlast on the last
//          beat). byte_realign shifts it so byte 0 lands in lane 0.
//
// Because every message is fed as its own mini-packet, byte_realign never has
// to keep bytes of the next message (its documented contract).
//
// Decisions made here (to confirm in review, see the end of this header):
//   * The first packet after reset latches the session id and also adopts
//     its sequence number as expected_seq. No gap is counted for it.
//   * gap_count counts gap events (one per packet with seq > expected_seq),
//     not missing messages.
//   * dup_count counts stale messages (seq + i < expected_seq), including
//     stale zero-length messages.
//   * expected_seq is updated when the header is checked, before the
//     messages are emitted.
//   * err_count counts malformed packets: shorter than 20 bytes, longer than
//     the buffer, a length field or message that runs past the end of the
//     packet, or an internal byte_realign truncation. The rest of such a
//     packet is dropped. Bytes after the last of `count` messages are ignored.
//   * A packet is only accepted when the previous one has been fully handed
//     to byte_realign (s_axis_tready is low meanwhile).

module moldudp64_deframer
  import itch_pkg::*;
#(
  parameter int unsigned ADDR_W = 8   // packet buffer = 2**ADDR_W beats (8 bytes each)
) (
  input  logic                   clk,
  input  logic                   rst,

  // MoldUDP64 packet in
  input  logic [AXIS_DATA_W-1:0] s_axis_tdata,
  input  logic [AXIS_KEEP_W-1:0] s_axis_tkeep,
  input  logic                   s_axis_tvalid,
  input  logic                   s_axis_tlast,
  output logic                   s_axis_tready,

  // One ITCH message per packet out
  output logic [AXIS_DATA_W-1:0] m_axis_tdata,
  output logic [AXIS_KEEP_W-1:0] m_axis_tkeep,
  output logic                   m_axis_tvalid,
  output logic                   m_axis_tlast,
  input  logic                   m_axis_tready,

  // Status
  output logic [63:0]            expected_seq,
  output logic [31:0]            gap_count,
  output logic [31:0]            dup_count,
  output logic [31:0]            err_count,
  output logic [31:0]            session_err_count
);

  localparam int unsigned DEPTH     = 1 << ADDR_W;
  localparam int unsigned PB_W      = ADDR_W + 4;   // byte positions up to DEPTH*8
  localparam int unsigned HDR_BYTES = 20;

  // --------------------------------------------------------------------
  // State and registers
  // --------------------------------------------------------------------
  typedef enum logic [3:0] {
    ST_RX   = 4'd0,
    ST_HDR  = 4'd1,
    ST_CHK  = 4'd2,
    ST_LEN  = 4'd3,
    ST_CMD  = 4'd4,
    ST_FEED = 4'd5,
    ST_CALC = 4'd6,
    ST_CHK2 = 4'd7,
    ST_CMP  = 4'd8
  } state_e;

  state_e state_q, state_d;

  // Packet buffer: asynchronous read (two ports), synchronous write
  logic [AXIS_DATA_W-1:0] mem [DEPTH];
  logic                   mem_we;
  logic [ADDR_W-1:0]      mem_waddr;
  // Read addresses are registers, set from the next state (the same value the state mux gave
  // in the cycle before). Vivado copies them to cut the wire to the many memory loads.
  (* max_fanout = 32 *) logic [ADDR_W-1:0] rd_addr_a;
  (* max_fanout = 32 *) logic [ADDR_W-1:0] rd_addr_b;   // only used in ST_LEN: the word after a
  logic [AXIS_DATA_W-1:0] rd_a, rd_b;

  always_ff @(posedge clk) begin
    if (mem_we) mem[mem_waddr] <= s_axis_tdata;
  end

  assign rd_a = mem[rd_addr_a];
  assign rd_b = mem[rd_addr_b];

  // Receive side
  logic [ADDR_W:0]        wr_ptr_q,    wr_ptr_d;     // value DEPTH means full
  logic [PB_W-1:0]        pkt_bytes_q, pkt_bytes_d;

  // Header capture
  logic [1:0]             hdr_idx_q, hdr_idx_d;
  logic [63:0]            w0_q, w0_d, w1_q, w1_d, w2_q, w2_d;

  // Session and sequence tracking
  (* max_fanout = 32 *) logic sess_valid_q;   // feeds 64-bit compares: Vivado copies the flip-flop
  logic                   sess_valid_d;
  logic [79:0]            sess_q, sess_d;
  logic [63:0]            exp_seq_q, exp_seq_d;

  // Message walk
  logic [15:0]            msgs_left_q, msgs_left_d;
  logic [15:0]            skip_q, skip_d;
  logic [PB_W-1:0]        pos_q, pos_d;               // byte position of the next length field
  logic [2:0]             cmd_off_q, cmd_off_d;
  logic [15:0]            cmd_len_q, cmd_len_d;
  // ST_CHK results, registered for ST_CHK2
  logic [63:0]            chk_old_q, chk_end_q, chk_diff_q;
  logic [15:0]            chk_n_q;
  logic                   chk_gt_q, chk_lt_q;
  logic [ADDR_W+2:0]      start_q;                    // message start and end, from ST_CALC
  logic [31:0]            end_q;
  logic [15:0]            len_q, len_d;               // length field read in ST_LEN, used in ST_CALC
  logic [ADDR_W-1:0]      feed_word_q, feed_word_d;
  logic [ADDR_W-1:0]      last_word_q, last_word_d;

  // Counters
  logic [31:0]            gap_q, dup_q, err_q, sess_err_q;

  assign expected_seq      = exp_seq_q;
  assign gap_count         = gap_q;
  assign dup_count         = dup_q;
  assign err_count         = err_q;
  assign session_err_count = sess_err_q;

  // --------------------------------------------------------------------
  // byte_realign instance
  // --------------------------------------------------------------------
  logic                   ra_cfg_start;
  logic                   ra_cfg_ready;
  logic                   ra_trunc_err;
  logic                   ra_s_ready;
  logic                   ra_s_last;

  // The start pulse is registered: the state decode does not feed byte_realign's control logic.
  // The command values (cmd_off_q, cmd_len_q) do not change until the next message.
  logic ra_cfg_start_q;
  always_ff @(posedge clk) begin
    if (rst) ra_cfg_start_q <= 1'b0;
    else     ra_cfg_start_q <= (state_q == ST_CMD) && ra_cfg_ready;
  end
  assign ra_cfg_start = ra_cfg_start_q;
  assign ra_s_last    = (feed_word_q == last_word_q);

  // Two-entry buffer between the packet memory and byte_realign. Its ready depends only on
  // its own fill count, so byte_realign's ready does not reach the deframer's next-state logic,
  // and the memory read does not share a cycle with the realigner's shifter.
  logic [1:0]             sl_cnt_q;
  logic [AXIS_DATA_W-1:0] sl_d0_q, sl_d1_q;
  logic                   sl_l0_q, sl_l1_q;
  logic                   sl_ready, sl_push, sl_pop;
  assign sl_ready = (sl_cnt_q != 2'd2);
  assign sl_push  = (state_q == ST_FEED) && sl_ready;
  assign sl_pop   = (sl_cnt_q != 2'd0) && ra_s_ready;

  always_ff @(posedge clk) begin
    if (rst) begin
      sl_cnt_q <= 2'd0;
    end else begin
      case ({sl_push, sl_pop})
        2'b10:   sl_cnt_q <= sl_cnt_q + 2'd1;
        2'b01:   sl_cnt_q <= sl_cnt_q - 2'd1;
        default: ;
      endcase
    end
    if (sl_pop) begin
      sl_d0_q <= sl_d1_q;
      sl_l0_q <= sl_l1_q;
    end
    if (sl_push) begin
      if ((sl_cnt_q == 2'd0) || ((sl_cnt_q == 2'd1) && sl_pop)) begin
        sl_d0_q <= rd_a;
        sl_l0_q <= ra_s_last;
      end else begin
        sl_d1_q <= rd_a;
        sl_l1_q <= ra_s_last;
      end
    end
  end

  byte_realign u_realign (
    .clk           (clk),
    .rst           (rst),
    .cfg_offset    (cmd_off_q),
    .cfg_len       (cmd_len_q),
    .cfg_start     (ra_cfg_start),
    .cfg_ready     (ra_cfg_ready),
    .trunc_err     (ra_trunc_err),
    .s_axis_tdata  (sl_d0_q),
    .s_axis_tkeep  ({AXIS_KEEP_W{1'b1}}),
    .s_axis_tvalid (sl_cnt_q != 2'd0),
    .s_axis_tlast  (sl_l0_q),
    .s_axis_tready (ra_s_ready),
    .m_axis_tdata  (m_axis_tdata),
    .m_axis_tkeep  (m_axis_tkeep),
    .m_axis_tvalid (m_axis_tvalid),
    .m_axis_tlast  (m_axis_tlast),
    .m_axis_tready (m_axis_tready)
  );

  // --------------------------------------------------------------------
  // Helpers
  // --------------------------------------------------------------------
  function automatic logic [3:0] popcount8(input logic [7:0] v);
    logic [3:0] n;
    n = 4'd0;
    for (int i = 0; i < 8; i++) n = n + 4'(v[i]);
    return n;
  endfunction

  function automatic logic [31:0] sat_inc(input logic [31:0] c);
    return (c == 32'hFFFF_FFFF) ? c : c + 32'd1;
  endfunction

  // --------------------------------------------------------------------
  // Header decode (valid in ST_CHK, from w0_q..w2_q)
  // Byte i of the packet is hdr_bytes[8*i +: 8]; fields are big-endian.
  // --------------------------------------------------------------------
  logic [191:0] hdr_bytes;
  logic [79:0]  sess_in;
  logic [63:0]  seq_in;
  logic [15:0]  count_in;

  always_comb begin
    hdr_bytes = {w2_q, w1_q, w0_q};
    for (int i = 0; i < 10; i++) sess_in[79 - 8*i -: 8] = hdr_bytes[8*i +: 8];
    for (int i = 0; i < 8;  i++) seq_in[63 - 8*i -: 8]  = hdr_bytes[8*(10+i) +: 8];
    count_in = {hdr_bytes[8*18 +: 8], hdr_bytes[8*19 +: 8]};
  end

  // Length field at byte position pos_q (valid in ST_LEN)
  logic [127:0] len_pair;
  logic [15:0]  len_win;
  logic [15:0]  len_in;
  always_comb begin
    len_pair = {rd_b, rd_a};
    len_win  = len_pair[8 * 32'(pos_q[2:0]) +: 16];
    len_in  = {len_win[7:0], len_win[15:8]};
  end

  // ST_CALC: where the message starts and ends, registered every cycle (used in ST_CMP)
  always_ff @(posedge clk) begin
    start_q <= (ADDR_W+3)'(32'(pos_q) + 32'd2);
    end_q   <= 32'(pos_q) + 32'd2 + 32'(len_q);
  end

  // ST_CHK: arithmetic of the sequence rules, registered every cycle (used in ST_CHK2)
  wire [63:0] chk_old_c = sess_valid_q ? exp_seq_q : seq_in;       // first packet adopts its own number
  wire [15:0] chk_n_c   = (count_in == 16'hFFFF) ? 16'd0 : count_in; // end of session: no blocks
  always_ff @(posedge clk) begin
    chk_old_q  <= chk_old_c;
    chk_n_q    <= chk_n_c;
    chk_end_q  <= seq_in + 64'(chk_n_c);
    chk_gt_q   <= (seq_in > chk_old_c);
    chk_lt_q   <= (seq_in < chk_old_c);
    chk_diff_q <= chk_old_c - seq_in;
  end

  // Working variables
  logic [31:0] pos32;
  logic [31:0] pk32;
  logic        ev_err, ev_gap, ev_dup, ev_sess;

  // --------------------------------------------------------------------
  // Control and datapath
  // --------------------------------------------------------------------
  always_comb begin
    state_d      = state_q;
    wr_ptr_d     = wr_ptr_q;
    pkt_bytes_d  = pkt_bytes_q;
    hdr_idx_d    = hdr_idx_q;
    w0_d         = w0_q;
    w1_d         = w1_q;
    w2_d         = w2_q;
    sess_valid_d = sess_valid_q;
    sess_d       = sess_q;
    exp_seq_d    = exp_seq_q;
    msgs_left_d  = msgs_left_q;
    skip_d       = skip_q;
    pos_d        = pos_q;
    cmd_off_d    = cmd_off_q;
    cmd_len_d    = cmd_len_q;
    len_d        = len_q;
    feed_word_d  = feed_word_q;
    last_word_d  = last_word_q;

    mem_we        = 1'b0;
    mem_waddr     = wr_ptr_q[ADDR_W-1:0];
    s_axis_tready = 1'b0;

    ev_err  = 1'b0;
    ev_gap  = 1'b0;
    ev_dup  = 1'b0;
    ev_sess = 1'b0;

    pos32    = 32'(pos_q);
    pk32     = 32'(pkt_bytes_q);

    if (ra_trunc_err) ev_err = 1'b1;   // should never happen; keep it visible

    case (state_q)
      // ---------------------------------------------------------- receive
      ST_RX: begin
        s_axis_tready = 1'b1;
        if (s_axis_tvalid) begin
          if (wr_ptr_q != (ADDR_W+1)'(DEPTH)) begin
            mem_we   = 1'b1;
            wr_ptr_d = wr_ptr_q + (ADDR_W+1)'(1);
          end
          if (s_axis_tlast) begin
            wr_ptr_d = '0;
            if (wr_ptr_q == (ADDR_W+1)'(DEPTH)) begin
              ev_err = 1'b1;                       // packet larger than the buffer
            end else begin
              pkt_bytes_d = PB_W'({wr_ptr_q, 3'b000}) + PB_W'(popcount8(s_axis_tkeep));
              if (pkt_bytes_d < PB_W'(HDR_BYTES)) begin
                ev_err = 1'b1;                     // too short for a header
              end else begin
                hdr_idx_d = 2'd0;
                state_d   = ST_HDR;
              end
            end
          end
        end
      end

      // ----------------------------------------------------- read header
      ST_HDR: begin
        case (hdr_idx_q)
          2'd0:    w0_d = rd_a;
          2'd1:    w1_d = rd_a;
          default: w2_d = rd_a;
        endcase
        hdr_idx_d = hdr_idx_q + 2'd1;
        if (hdr_idx_q == 2'd2) state_d = ST_CHK;
      end

      // ----------------------------------- session / sequence rules (3.1)
      ST_CHK: begin
        if (sess_valid_q && (sess_in != sess_q)) begin
          ev_sess = 1'b1;                          // wrong session: drop the packet
          state_d = ST_RX;
        end else begin
          sess_valid_d = 1'b1;
          sess_d       = sess_in;
          // first packet after reset adopts its own sequence number
          // The arithmetic is registered here and used in ST_CHK2.
          state_d = ST_CHK2;
        end
      end

      ST_CHK2: begin
        if (chk_gt_q) begin
          ev_gap = 1'b1;
          skip_d = 16'd0;
        end else if (chk_lt_q) begin
          skip_d = (chk_diff_q > 64'(chk_n_q)) ? chk_n_q : chk_diff_q[15:0];
        end else begin
          skip_d = 16'd0;
        end

        exp_seq_d   = (chk_end_q > chk_old_q) ? chk_end_q : chk_old_q;
        msgs_left_d = chk_n_q;
        pos_d       = PB_W'(HDR_BYTES);
        state_d     = ST_LEN;
      end

      // ------------------------------------------- next message block
      ST_LEN: begin
        if (msgs_left_q == 16'd0) begin
          state_d = ST_RX;                         // all messages handled
        end else if ((pos32 + 32'd2) > pk32) begin
          ev_err  = 1'b1;                          // length field past end of packet
          state_d = ST_RX;
        end else begin
          len_d   = len_in;                        // checked in ST_CALC, one cycle later
          state_d = ST_CALC;
        end
      end

      // ---------------------------- check the message against the packet end
      ST_CALC: begin
        state_d = ST_CMP;                          // start and end are registered below
      end

      // ---------------------------- check the message against the packet end
      ST_CMP: begin
        if (end_q > pk32) begin
          ev_err  = 1'b1;                          // message past end of packet
          state_d = ST_RX;
        end else begin
          msgs_left_d = msgs_left_q - 16'd1;
          pos_d       = PB_W'(end_q);
          state_d     = ST_LEN;
          if (skip_q != 16'd0) begin
            skip_d = skip_q - 16'd1;               // stale message: drop
            ev_dup = 1'b1;
          end else if (len_q != 16'd0) begin
            cmd_off_d   = start_q[2:0];
            cmd_len_d   = len_q;
            feed_word_d = start_q[ADDR_W+2:3];
            last_word_d = ADDR_W'((end_q - 32'd1) >> 3);
            state_d     = ST_CMD;
          end
          // zero-length message: consumed, nothing forwarded
        end
      end

      // --------------------------------------- tell byte_realign what comes
      ST_CMD: begin
        if (ra_cfg_ready) state_d = ST_FEED;
      end

      // ----------------------------------------- stream the message beats
      ST_FEED: begin
        if (sl_ready) begin
          if (ra_s_last) state_d = ST_LEN;
          else           feed_word_d = feed_word_q + ADDR_W'(1);
        end
      end

      default: state_d = ST_RX;
    endcase

  end

  // The counters count the events one cycle later, so the event logic does not feed their enables.
  logic ev_gap_q, ev_dup_q, ev_err_q, ev_sess_q;
  always_ff @(posedge clk) begin
    if (rst) begin
      ev_gap_q <= 1'b0; ev_dup_q <= 1'b0; ev_err_q <= 1'b0; ev_sess_q <= 1'b0;
    end else begin
      ev_gap_q <= ev_gap; ev_dup_q <= ev_dup; ev_err_q <= ev_err; ev_sess_q <= ev_sess;
    end
  end

  // --------------------------------------------------------------------
  // Registers
  // --------------------------------------------------------------------
  // Read address of the packet buffer for the next cycle, from the next state
  always_ff @(posedge clk) begin
    if (rst) begin
      rd_addr_a <= '0;
      rd_addr_b <= '0;
    end else begin
      case (state_d)
        ST_HDR:  rd_addr_a <= ADDR_W'(hdr_idx_d);
        ST_LEN:  rd_addr_a <= pos_d[ADDR_W+2:3];
        ST_FEED: rd_addr_a <= feed_word_d;
        default: rd_addr_a <= '0;
      endcase
      rd_addr_b <= pos_d[ADDR_W+2:3] + ADDR_W'(1);
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      state_q      <= ST_RX;
      wr_ptr_q     <= '0;
      pkt_bytes_q  <= '0;
      hdr_idx_q    <= '0;
      w0_q         <= '0;
      w1_q         <= '0;
      w2_q         <= '0;
      sess_valid_q <= 1'b0;
      sess_q       <= '0;
      exp_seq_q    <= '0;
      msgs_left_q  <= '0;
      skip_q       <= '0;
      pos_q        <= '0;
      cmd_off_q    <= '0;
      cmd_len_q    <= '0;
      len_q        <= '0;
      feed_word_q  <= '0;
      last_word_q  <= '0;
      gap_q        <= '0;
      dup_q        <= '0;
      err_q        <= '0;
      sess_err_q   <= '0;
    end else begin
      state_q      <= state_d;
      wr_ptr_q     <= wr_ptr_d;
      pkt_bytes_q  <= pkt_bytes_d;
      hdr_idx_q    <= hdr_idx_d;
      w0_q         <= w0_d;
      w1_q         <= w1_d;
      w2_q         <= w2_d;
      sess_valid_q <= sess_valid_d;
      sess_q       <= sess_d;
      exp_seq_q    <= exp_seq_d;
      msgs_left_q  <= msgs_left_d;
      skip_q       <= skip_d;
      pos_q        <= pos_d;
      cmd_off_q    <= cmd_off_d;
      cmd_len_q    <= cmd_len_d;
      len_q        <= len_d;
      feed_word_q  <= feed_word_d;
      last_word_q  <= last_word_d;
      if (ev_gap_q)  gap_q      <= sat_inc(gap_q);
      if (ev_dup_q)  dup_q      <= sat_inc(dup_q);
      if (ev_err_q)  err_q      <= sat_inc(err_q);
      if (ev_sess_q) sess_err_q <= sat_inc(sess_err_q);
    end
  end

endmodule
