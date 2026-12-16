// bbo_udp_tx: turns each bbo_t into one Ethernet / IPv4 / UDP frame (docs/design_frontend.md, 5).
//
//   order_book_tob -> bbo_udp_tx -> AXI-Stream (64-bit) to the MAC or the test monitor
//
// The frame is 66 bytes, 9 beats of 8 bytes (byte 0 in lane 0, the last beat has tkeep 0x03):
//   bytes  0-13  Ethernet: destination MAC, source MAC, EtherType 0x0800
//   bytes 14-33  IPv4 header, 20 bytes, no options, header checksum computed here
//   bytes 34-41  UDP header: source port, destination port, length 32, checksum 0
//   bytes 42-65  payload, 24 bytes, big-endian:
//                  0-3 output sequence number (0, +1 per frame, wraps)
//                  4   flags: bit 0 bid_valid, bit 1 ask_valid
//                  5   0
//                  6-7 stock_locate
//                  8-11 bid_px, 12-15 bid_qty, 16-19 ask_px, 20-23 ask_qty
//                  (a price or quantity of a side that is not valid is sent as 0)
// There is no VLAN tag, no FCS (the MAC adds it) and no padding (the frame is over 60 bytes).
//
// Timing: s_bbo_ready is high while the block is idle. The cycle after a bbo_t is accepted the
// first beat is on the output. The frame takes 9 transfers; the block is idle again the cycle
// after the last one, so a frame costs at least 10 cycles. The order book needs at least 14 per
// message, so this block does not limit the pipeline.
//
// The cfg_out_* inputs are static: change them only while no frame is being sent. The IPv4
// header checksum is computed from them every cycle.
module bbo_udp_tx
  import itch_pkg::*;
(
  input  logic        clk,
  input  logic        rst,

  // bbo_t in, from order_book_tob (valid / ready as in docs/interface_spec.md, section 1)
  input  bbo_t        s_bbo,
  input  logic        s_bbo_valid,
  output logic        s_bbo_ready,

  // Static addresses (from cfg_regs)
  input  logic [47:0] cfg_out_dst_mac,
  input  logic [47:0] cfg_out_src_mac,
  input  logic [31:0] cfg_out_src_ip,
  input  logic [31:0] cfg_out_dst_ip,
  input  logic [15:0] cfg_out_port,       // UDP source and destination port

  // Frame out, AXI-Stream, 64-bit
  output logic [63:0] m_axis_tdata,
  output logic [7:0]  m_axis_tkeep,
  output logic        m_axis_tvalid,
  output logic        m_axis_tlast,
  input  logic        m_axis_tready,

  // Frames sent, 32-bit saturating
  output logic [31:0] frames_sent
);

  localparam int unsigned LAST_BEAT = 8;

  logic        busy;                      // a frame is being sent
  logic [3:0]  beat;                      // beat of the frame on the output, 0 to 8
  bbo_t        r_bbo;                     // the bbo_t of the frame being sent
  logic [31:0] seq;                       // sequence number of the next frame
  logic [31:0] r_seq;                     // sequence number of the frame being sent

  logic [7:0]  fb [0:71];                 // frame bytes; 66 to 71 are 0 (they fill the last beat)

  assign s_bbo_ready   = !busy;
  assign m_axis_tvalid = busy;
  assign m_axis_tlast  = (beat == 4'(LAST_BEAT));
  assign m_axis_tkeep  = (beat == 4'(LAST_BEAT)) ? 8'h03 : 8'hFF;

  // IPv4 header checksum: ones' complement of the sum of the ten 16-bit header words, the
  // checksum word itself taken as 0. Header words: 4500, total length 52, id 0, 4000, 4011.
  logic [19:0] ip_sum;
  logic [16:0] ip_fold1;
  logic [15:0] ip_fold2;
  logic [15:0] ip_cksum;

  assign ip_sum   = 20'h4500 + 20'd52 + 20'h0000 + 20'h4000 + 20'h4011
                  + {4'd0, cfg_out_src_ip[31:16]} + {4'd0, cfg_out_src_ip[15:0]}
                  + {4'd0, cfg_out_dst_ip[31:16]} + {4'd0, cfg_out_dst_ip[15:0]};
  assign ip_fold1 = {1'b0, ip_sum[15:0]} + {13'd0, ip_sum[19:16]};
  assign ip_fold2 = ip_fold1[15:0] + {15'd0, ip_fold1[16]};
  assign ip_cksum = ~ip_fold2;

  logic [31:0] bid_px, bid_qty, ask_px, ask_qty;
  assign bid_px  = r_bbo.bid_valid ? r_bbo.bid_px  : 32'd0;
  assign bid_qty = r_bbo.bid_valid ? r_bbo.bid_qty : 32'd0;
  assign ask_px  = r_bbo.ask_valid ? r_bbo.ask_px  : 32'd0;
  assign ask_qty = r_bbo.ask_valid ? r_bbo.ask_qty : 32'd0;

  always_comb begin
    for (int i = 0; i < 72; i++) fb[i] = 8'h00;
    for (int i = 0; i < 6; i++) begin
      fb[i]     = cfg_out_dst_mac[8 * (5 - i) +: 8];
      fb[6 + i] = cfg_out_src_mac[8 * (5 - i) +: 8];
    end
    fb[12] = 8'h08;                       // EtherType 0x0800
    fb[13] = 8'h00;
    fb[14] = 8'h45;                       // IPv4, 5 words
    fb[15] = 8'h00;
    fb[16] = 8'h00;                       // total length 52
    fb[17] = 8'd52;
    fb[18] = 8'h00;                       // identification 0
    fb[19] = 8'h00;
    fb[20] = 8'h40;                       // don't fragment
    fb[21] = 8'h00;
    fb[22] = 8'd64;                       // TTL
    fb[23] = 8'd17;                       // UDP
    fb[24] = ip_cksum[15:8];
    fb[25] = ip_cksum[7:0];
    for (int i = 0; i < 4; i++) begin
      fb[26 + i] = cfg_out_src_ip[8 * (3 - i) +: 8];
      fb[30 + i] = cfg_out_dst_ip[8 * (3 - i) +: 8];
    end
    fb[34] = cfg_out_port[15:8];          // UDP source port
    fb[35] = cfg_out_port[7:0];
    fb[36] = cfg_out_port[15:8];          // UDP destination port
    fb[37] = cfg_out_port[7:0];
    fb[38] = 8'h00;                       // UDP length 32
    fb[39] = 8'd32;
    fb[40] = 8'h00;                       // UDP checksum 0
    fb[41] = 8'h00;
    for (int i = 0; i < 4; i++) begin
      fb[42 + i] = r_seq[8 * (3 - i) +: 8];
      fb[50 + i] = bid_px[8 * (3 - i) +: 8];
      fb[54 + i] = bid_qty[8 * (3 - i) +: 8];
      fb[58 + i] = ask_px[8 * (3 - i) +: 8];
      fb[62 + i] = ask_qty[8 * (3 - i) +: 8];
    end
    fb[46] = {6'd0, r_bbo.ask_valid, r_bbo.bid_valid};
    fb[47] = 8'h00;
    fb[48] = r_bbo.stock_locate[15:8];
    fb[49] = r_bbo.stock_locate[7:0];
  end

  always_comb begin
    for (int lane = 0; lane < 8; lane++)
      m_axis_tdata[8 * lane +: 8] = fb[{beat[3:0], 3'b000} + 7'(lane)];
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      busy        <= 1'b0;
      beat        <= 4'd0;
      seq         <= 32'd0;
      frames_sent <= 32'd0;
    end else begin
      if (!busy) begin
        if (s_bbo_valid) begin
          busy  <= 1'b1;
          beat  <= 4'd0;
          r_bbo <= s_bbo;
          r_seq <= seq;
          seq   <= seq + 32'd1;
        end
      end else if (m_axis_tready) begin
        if (beat == 4'(LAST_BEAT)) begin
          busy <= 1'b0;
          beat <= 4'd0;
          if (frames_sent != 32'hFFFF_FFFF) frames_sent <= frames_sent + 32'd1;
        end else begin
          beat <= beat + 4'd1;
        end
      end
    end
  end

endmodule
