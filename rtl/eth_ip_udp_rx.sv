// eth_ip_udp_rx: Ethernet / IPv4 / UDP receive filter (docs/design_frontend.md, section 4).
//
//   Ethernet frames (no FCS) -> eth_ip_udp_rx -> moldudp64_deframer
//
// Checks the headers of each frame and hands the UDP payload (one MoldUDP64 packet) on as one
// AXI-Stream packet with byte 0 in lane 0.
//
// Frame layout (64-bit beats, byte 0 in lane 0):
//   beat 0   bytes  0-7   destination MAC (0-5), source MAC (6-7)
//   beat 1   bytes  8-15  source MAC (8-11), EtherType (12-13), version/IHL (14), DSCP (15)
//   beat 2   bytes 16-23  IP total length (16-17), id, flags/fragment (20-21), TTL, protocol (23)
//   beat 3   bytes 24-31  IP header checksum (24-25), source IP, destination IP high (30-31)
//   beat 4   bytes 32-39  destination IP low (32-33), UDP ports (34-37), UDP length (38-39)
//   beat 5   bytes 40-47  UDP checksum (40-41, not checked), payload from byte 42 (lane 2)
//
// Behaviour:
// - Beats 0 to 4 are always accepted. The header fields are captured as they arrive and the
//   checks of section 4.1 are evaluated, in table order, when beat 4 is accepted; the result
//   is registered, so the decision at beat 5 only reads registers.
// - At beat 5 a frame that passes starts byte_realign with offset 2 and length UDP length - 8
//   and is forwarded from beat 5 on (cut-through, no buffer). Beats 0 to 4 never reach the
//   realigner. Beats after the one holding the last payload byte (Ethernet padding beyond the
//   IP total length) are dropped here.
// - A frame that fails a check is dropped from beat 5 to its end, and the counter of the first
//   failing check in table order goes up.
// - Every frame adds exactly one to exactly one counter:
//     a drop counter            a header check failed
//     trunc_count               the frame is shorter than 42 bytes, or ends before the payload
//                               is as long as the UDP length says (it is forwarded as far as
//                               it goes; the deframer then rejects the short packet)
//     frames_ok                 the whole payload was forwarded (or the payload is empty:
//                               UDP length 8 passes the checks and nothing is forwarded)
//   so the sum of the ten counters is the number of frames received (until one saturates).
// - A frame of exactly 42 bytes whose UDP length promises a payload has no payload byte to
//   forward: it is dropped and counted in trunc_count.
//
// Latency: the decision is made when beat 5 arrives; byte_realign adds its own cycle.
// Throughput: one beat per cycle; payload beats wait for the realigner (back-pressure from
// the deframer reaches s_axis_tready).
//
// Assumptions: tkeep is all ones on every beat except the last, and contiguous from lane 0 on
// the last beat. cfg_* inputs are static (change them only between frames).
module eth_ip_udp_rx
  import itch_pkg::*;
(
  input  logic                   clk,
  input  logic                   rst,

  // Ethernet frames in, one frame (no FCS) per packet
  input  logic [AXIS_DATA_W-1:0] s_axis_tdata,
  input  logic [AXIS_KEEP_W-1:0] s_axis_tkeep,
  input  logic                   s_axis_tvalid,
  input  logic                   s_axis_tlast,
  output logic                   s_axis_tready,

  // MoldUDP64 packets out, one per packet, byte 0 in lane 0
  output logic [AXIS_DATA_W-1:0] m_axis_tdata,
  output logic [AXIS_KEEP_W-1:0] m_axis_tkeep,
  output logic                   m_axis_tvalid,
  output logic                   m_axis_tlast,
  input  logic                   m_axis_tready,

  // Addresses to accept (from cfg_regs; static)
  input  logic [47:0]            cfg_mac,
  input  logic [31:0]            cfg_dst_ip,
  input  logic [15:0]            cfg_udp_port,

  // Counters, 32-bit saturating
  output logic [31:0]            mac_drop_count,
  output logic [31:0]            type_drop_count,
  output logic [31:0]            ip_drop_count,
  output logic [31:0]            len_drop_count,
  output logic [31:0]            frag_drop_count,
  output logic [31:0]            proto_drop_count,
  output logic [31:0]            csum_drop_count,
  output logic [31:0]            port_drop_count,
  output logic [31:0]            trunc_count,
  output logic [31:0]            frames_ok
);

  localparam logic [15:0] HDR_LAST_BEAT = 16'd4;   // last beat that holds only header bytes
  localparam logic [2:0]  PAY_LANE      = 3'd2;    // payload starts in beat 5, lane 2

  typedef enum logic [1:0] {
    ST_HDR  = 2'd0,   // header beats 0-4, and the decision at beat 5
    ST_FWD  = 2'd1,   // payload beats to byte_realign
    ST_DROP = 2'd2,   // discard the rest of the frame
    ST_CSUM = 2'd3    // one cycle after header beat 4: checksum fold and the drop cause
  } state_e;

  // Result of the header checks; the order of section 4.1 decides which one is counted
  typedef enum logic [3:0] {
    C_OK    = 4'd0,
    C_MAC   = 4'd1,
    C_TYPE  = 4'd2,
    C_IP    = 4'd3,
    C_LEN   = 4'd4,
    C_FRAG  = 4'd5,
    C_PROTO = 4'd6,
    C_CSUM  = 4'd7,
    C_PORT  = 4'd8
  } cause_e;

  state_e      state_q, state_d;
  logic [15:0] beat_q,  beat_d;          // index of the next beat of the frame

  // Header fields, captured as their beat is accepted
  logic        mac_ok_q,   mac_ok_d;
  logic [15:0] etype_q,    etype_d;
  logic [7:0]  verihl_q,   verihl_d;
  logic [15:0] totlen_q,   totlen_d;
  logic [15:0] frag_q,     frag_d;
  logic [7:0]  proto_q,    proto_d;
  logic [15:0] dstip_hi_q, dstip_hi_d;
  logic [19:0] csum_q,     csum_d;       // sum of the IP header words seen so far

  // Registered decision (written when beat 4 is accepted)
  cause_e      cause_q,    cause_d;
  cause_e      cause_a_q,  cause_a_d;    // checks before the checksum (C_OK: none failed), from beat 4
  cause_e      cause_b_q,  cause_b_d;    // checks after the checksum, from beat 4
  logic [15:0] pay_len_q,  pay_len_d;    // UDP length - 8
  logic [15:0] last_q,     last_d;       // beat holding the last payload byte
  logic [2:0]  last_lane_q, last_lane_d; // its lane

  // Counter events
  logic ev_mac, ev_type, ev_ip, ev_len, ev_frag, ev_proto, ev_csum, ev_port, ev_trunc, ev_ok;

  // ------------------------------------------------------------------ byte_realign
  logic        ra_cfg_start;
  logic        ra_cfg_ready;
  logic        ra_s_valid;
  logic        ra_s_last;
  logic        ra_s_ready;
  /* verilator lint_off UNUSEDSIGNAL */
  logic        ra_trunc_err;             // truncation is counted here, from the frame itself
  /* verilator lint_on UNUSEDSIGNAL */

  byte_realign u_realign (
    .clk           (clk),
    .rst           (rst),
    .cfg_offset    (PAY_LANE),
    .cfg_len       (pay_len_q),
    .cfg_start     (ra_cfg_start),
    .cfg_ready     (ra_cfg_ready),
    .trunc_err     (ra_trunc_err),
    .s_axis_tdata  (s_axis_tdata),
    .s_axis_tkeep  (s_axis_tkeep),
    .s_axis_tvalid (ra_s_valid),
    .s_axis_tlast  (ra_s_last),
    .s_axis_tready (ra_s_ready),
    .m_axis_tdata  (m_axis_tdata),
    .m_axis_tkeep  (m_axis_tkeep),
    .m_axis_tvalid (m_axis_tvalid),
    .m_axis_tlast  (m_axis_tlast),
    .m_axis_tready (m_axis_tready)
  );

  // ------------------------------------------------------------------ helpers
  // Big-endian 16-bit word made of the bytes in lanes 2k and 2k+1
  function automatic logic [15:0] word_at(input logic [63:0] d, input int k);
    return {d[16*k +: 8], d[16*k + 8 +: 8]};
  endfunction

  function automatic logic [31:0] sat_inc(input logic [31:0] c);
    return (c == 32'hFFFF_FFFF) ? c : c + 32'd1;
  endfunction

  // ------------------------------------------------------------------ header capture
  logic        hdr_beat;                 // a header beat (0-4) is accepted this cycle
  logic [16:0] csum_f1;
  logic [16:0] last_byte;                // index of the last payload byte, 33 + UDP length
  logic [15:0] udplen_in;
  logic [15:0] dport_in;
  logic [31:0] dstip_in;

  assign hdr_beat = (state_q == ST_HDR) && s_axis_tvalid && (beat_q <= HDR_LAST_BEAT);

  always_comb begin
    mac_ok_d   = mac_ok_q;
    etype_d    = etype_q;
    verihl_d   = verihl_q;
    totlen_d   = totlen_q;
    frag_d     = frag_q;
    proto_d    = proto_q;
    dstip_hi_d = dstip_hi_q;
    csum_d     = csum_q;
    cause_d    = cause_q;
    cause_a_d  = cause_a_q;
    cause_b_d  = cause_b_q;
    pay_len_d  = pay_len_q;
    last_d     = last_q;
    last_lane_d = last_lane_q;

    udplen_in = word_at(s_axis_tdata, 3);                  // bytes 38-39 in beat 4
    dport_in  = word_at(s_axis_tdata, 2);                  // bytes 36-37 in beat 4
    dstip_in  = {dstip_hi_q, word_at(s_axis_tdata, 0)};    // bytes 30-31, 32-33
    csum_f1   = '0;
    last_byte = 17'd33 + 17'(udplen_in);

    if (hdr_beat) begin
      case (beat_q[2:0])
        3'd0: begin
          mac_ok_d = ({s_axis_tdata[7:0],   s_axis_tdata[15:8],  s_axis_tdata[23:16],
                       s_axis_tdata[31:24], s_axis_tdata[39:32], s_axis_tdata[47:40]} == cfg_mac);
        end
        3'd1: begin
          etype_d  = word_at(s_axis_tdata, 2);             // bytes 12-13
          verihl_d = s_axis_tdata[55:48];                  // byte 14
          csum_d   = 20'(word_at(s_axis_tdata, 3));        // header word 0, bytes 14-15
        end
        3'd2: begin
          totlen_d = word_at(s_axis_tdata, 0);             // bytes 16-17
          frag_d   = word_at(s_axis_tdata, 2);             // bytes 20-21
          proto_d  = s_axis_tdata[63:56];                  // byte 23
          csum_d   = csum_q + 20'(word_at(s_axis_tdata, 0)) + 20'(word_at(s_axis_tdata, 1))
                            + 20'(word_at(s_axis_tdata, 2)) + 20'(word_at(s_axis_tdata, 3));
        end
        3'd3: begin
          dstip_hi_d = word_at(s_axis_tdata, 3);           // bytes 30-31
          csum_d     = csum_q + 20'(word_at(s_axis_tdata, 0)) + 20'(word_at(s_axis_tdata, 1))
                              + 20'(word_at(s_axis_tdata, 2)) + 20'(word_at(s_axis_tdata, 3));
        end
        default: begin                                     // beat 4: all fields known
          csum_d  = csum_q + 20'(word_at(s_axis_tdata, 0));  // header word 9, bytes 32-33
          // The checks before and after the checksum are decided now; the checksum fold and
          // the final choice are made in ST_CSUM, one cycle later.
          if      (!mac_ok_q)                              cause_a_d = C_MAC;
          else if (etype_q != 16'h0800)                    cause_a_d = C_TYPE;
          else if (verihl_q != 8'h45)                      cause_a_d = C_IP;
          else if (totlen_q < 16'd28)                      cause_a_d = C_LEN;
          else if ((frag_q & 16'h3FFF) != 16'd0)           cause_a_d = C_FRAG;   // MF or offset
          else if (proto_q != 8'd17)                       cause_a_d = C_PROTO;
          else                                             cause_a_d = C_OK;

          if      (dstip_in != cfg_dst_ip)                 cause_b_d = C_IP;
          else if (dport_in != cfg_udp_port)               cause_b_d = C_PORT;
          else if ((udplen_in < 16'd8) ||
                   (udplen_in != totlen_q - 16'd20))       cause_b_d = C_LEN;
          else                                             cause_b_d = C_OK;

          pay_len_d   = udplen_in - 16'd8;
          last_d      = 16'(last_byte >> 3);
          last_lane_d = last_byte[2:0];
        end
      endcase
    end

    if (state_q == ST_CSUM) begin
      // ones' complement sum of the ten words must be 0xFFFF
      // The folded sum is 0xFFFF only if low + high is exactly 0x0FFFF: with a carry out, the
      // second fold gives at most 0x000F
      csum_f1 = {1'b0, csum_q[15:0]} + 17'(csum_q[19:16]);
      if      (cause_a_q != C_OK)      cause_d = cause_a_q;
      else if (csum_f1 != 17'h0FFFF)   cause_d = C_CSUM;
      else                             cause_d = cause_b_q;
    end
  end

  // ------------------------------------------------------------------ frame control
  logic is_last_pay;                     // the beat on the input holds the last payload byte
  logic dec_beat;                        // beat 5 is on the input: the decision is taken
  logic go;                              // beat 5 of a passing frame goes to the realigner

  assign is_last_pay = (beat_q == last_q);
  assign dec_beat    = (state_q == ST_HDR) && (beat_q > HDR_LAST_BEAT) && s_axis_tvalid;
  assign go          = dec_beat && !(s_axis_tlast && !s_axis_tkeep[1]) && (cause_q == C_OK) &&
                       (pay_len_q != 16'd0) && !(s_axis_tlast && !s_axis_tkeep[PAY_LANE]) &&
                       ra_cfg_ready;

  // Valid and start towards byte_realign never depend on its ready (no combinational loop)
  assign ra_cfg_start = go;
  assign ra_s_valid   = go || ((state_q == ST_FWD) && s_axis_tvalid);
  assign ra_s_last    = s_axis_tlast || is_last_pay;

  always_comb begin
    state_d       = state_q;
    beat_d        = beat_q;
    s_axis_tready = 1'b0;

    ev_mac = 1'b0; ev_type = 1'b0; ev_ip = 1'b0; ev_len = 1'b0; ev_frag = 1'b0;
    ev_proto = 1'b0; ev_csum = 1'b0; ev_port = 1'b0; ev_trunc = 1'b0; ev_ok = 1'b0;

    case (state_q)
      // ---------------------------------------------------------------- header
      ST_HDR: begin
        if (beat_q <= HDR_LAST_BEAT) begin
          s_axis_tready = 1'b1;
          if (s_axis_tvalid) begin
            if (s_axis_tlast) begin
              ev_trunc = 1'b1;                   // frame ended inside the header
              beat_d   = '0;
            end else begin
              beat_d   = beat_q + 16'd1;
              if (beat_q == HDR_LAST_BEAT) state_d = ST_CSUM;
            end
          end
        end else if (s_axis_tvalid) begin        // beat 5: the decision
          if (s_axis_tlast && !s_axis_tkeep[1]) begin
            s_axis_tready = 1'b1;                // shorter than 42 bytes
            ev_trunc      = 1'b1;
            beat_d        = '0;
          end else if (cause_q != C_OK) begin
            s_axis_tready = 1'b1;
            case (cause_q)
              C_MAC:   ev_mac   = 1'b1;
              C_TYPE:  ev_type  = 1'b1;
              C_IP:    ev_ip    = 1'b1;
              C_LEN:   ev_len   = 1'b1;
              C_FRAG:  ev_frag  = 1'b1;
              C_PROTO: ev_proto = 1'b1;
              C_CSUM:  ev_csum  = 1'b1;
              default: ev_port  = 1'b1;
            endcase
            if (s_axis_tlast) beat_d  = '0;
            else              state_d = ST_DROP;
          end else if (pay_len_q == 16'd0) begin
            s_axis_tready = 1'b1;                // empty payload: nothing to forward
            ev_ok         = 1'b1;
            if (s_axis_tlast) beat_d  = '0;
            else              state_d = ST_DROP;
          end else if (s_axis_tlast && !s_axis_tkeep[PAY_LANE]) begin
            s_axis_tready = 1'b1;                // exactly 42 bytes: no payload byte
            ev_trunc      = 1'b1;
            beat_d        = '0;
          end else if (go) begin
            // Start the realigner and offer beat 5 in the same cycle (ra_cfg_start and
            // ra_s_valid come from `go`). If the realigner is still finishing the previous
            // packet, the command waits in its pending slot and beat 5 is offered again from
            // ST_FWD.
            s_axis_tready = ra_s_ready;
            state_d       = ST_FWD;
            if (ra_s_ready) begin
              if (is_last_pay) begin
                if (s_axis_tkeep[last_lane_q]) ev_ok    = 1'b1;
                else                           ev_trunc = 1'b1;
                if (s_axis_tlast) begin state_d = ST_HDR;  beat_d = '0; end
                else                    state_d = ST_DROP;
              end else if (s_axis_tlast) begin
                ev_trunc = 1'b1;
                state_d  = ST_HDR;
                beat_d   = '0;
              end else begin
                beat_d   = beat_q + 16'd1;
              end
            end
          end
        end
      end

      // ---------------------------------------------------------------- payload
      ST_FWD: begin
        s_axis_tready = ra_s_ready;
        if (s_axis_tvalid && ra_s_ready) begin
          if (is_last_pay) begin
            if (s_axis_tkeep[last_lane_q]) ev_ok    = 1'b1;
            else                           ev_trunc = 1'b1;
            if (s_axis_tlast) begin state_d = ST_HDR;  beat_d = '0; end
            else                    state_d = ST_DROP;
          end else if (s_axis_tlast) begin
            ev_trunc = 1'b1;                     // frame shorter than the UDP length says
            state_d  = ST_HDR;
            beat_d   = '0;
          end else begin
            beat_d   = beat_q + 16'd1;
          end
        end
      end

      // ------------------------------------------- checksum and cause (no input taken)
      ST_CSUM: state_d = ST_HDR;

      // ---------------------------------------------------------------- discard
      ST_DROP: begin
        s_axis_tready = 1'b1;
        if (s_axis_tvalid && s_axis_tlast) begin
          state_d = ST_HDR;
          beat_d  = '0;
        end
      end

      default: begin
        state_d = ST_HDR;
        beat_d  = '0;
      end
    endcase
  end

  // ------------------------------------------------------------------ registers
  // The counters count the events one cycle later, so the frame logic does not feed their enables.
  logic ev_mac_q, ev_type_q, ev_ip_q, ev_len_q, ev_frag_q, ev_proto_q, ev_csum_q, ev_port_q,
        ev_trunc_q, ev_ok_q;
  always_ff @(posedge clk) begin
    if (rst) begin
      ev_mac_q <= 1'b0; ev_type_q <= 1'b0; ev_ip_q <= 1'b0; ev_len_q <= 1'b0; ev_frag_q <= 1'b0;
      ev_proto_q <= 1'b0; ev_csum_q <= 1'b0; ev_port_q <= 1'b0; ev_trunc_q <= 1'b0; ev_ok_q <= 1'b0;
    end else begin
      ev_mac_q <= ev_mac; ev_type_q <= ev_type; ev_ip_q <= ev_ip; ev_len_q <= ev_len;
      ev_frag_q <= ev_frag; ev_proto_q <= ev_proto; ev_csum_q <= ev_csum; ev_port_q <= ev_port;
      ev_trunc_q <= ev_trunc; ev_ok_q <= ev_ok;
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      state_q     <= ST_HDR;
      beat_q      <= '0;
      mac_ok_q    <= 1'b0;
      etype_q     <= '0;
      verihl_q    <= '0;
      totlen_q    <= '0;
      frag_q      <= '0;
      proto_q     <= '0;
      dstip_hi_q  <= '0;
      csum_q      <= '0;
      cause_q     <= C_OK;
      cause_a_q   <= C_OK;
      cause_b_q   <= C_OK;
      pay_len_q   <= '0;
      last_q      <= '0;
      last_lane_q <= '0;
      mac_drop_count   <= '0;
      type_drop_count  <= '0;
      ip_drop_count    <= '0;
      len_drop_count   <= '0;
      frag_drop_count  <= '0;
      proto_drop_count <= '0;
      csum_drop_count  <= '0;
      port_drop_count  <= '0;
      trunc_count      <= '0;
      frames_ok        <= '0;
    end else begin
      state_q     <= state_d;
      beat_q      <= beat_d;
      mac_ok_q    <= mac_ok_d;
      etype_q     <= etype_d;
      verihl_q    <= verihl_d;
      totlen_q    <= totlen_d;
      frag_q      <= frag_d;
      proto_q     <= proto_d;
      dstip_hi_q  <= dstip_hi_d;
      csum_q      <= csum_d;
      cause_q     <= cause_d;
      cause_a_q   <= cause_a_d;
      cause_b_q   <= cause_b_d;
      pay_len_q   <= pay_len_d;
      last_q      <= last_d;
      last_lane_q <= last_lane_d;
      if (ev_mac_q)   mac_drop_count   <= sat_inc(mac_drop_count);
      if (ev_type_q)  type_drop_count  <= sat_inc(type_drop_count);
      if (ev_ip_q)    ip_drop_count    <= sat_inc(ip_drop_count);
      if (ev_len_q)   len_drop_count   <= sat_inc(len_drop_count);
      if (ev_frag_q)  frag_drop_count  <= sat_inc(frag_drop_count);
      if (ev_proto_q) proto_drop_count <= sat_inc(proto_drop_count);
      if (ev_csum_q)  csum_drop_count  <= sat_inc(csum_drop_count);
      if (ev_port_q)  port_drop_count  <= sat_inc(port_drop_count);
      if (ev_trunc_q) trunc_count      <= sat_inc(trunc_count);
      if (ev_ok_q)    frames_ok        <= sat_inc(frames_ok);
    end
  end

endmodule
