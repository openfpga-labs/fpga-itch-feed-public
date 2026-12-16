// byte_realign.sv — 8-lane AXI-Stream byte realigner
//
// Shifts streaming beats by a configurable byte offset (0..7) so that Byte 0
// of a downstream packet (e.g. an ITCH message) is realigned to Lane 0 of
// the output AXI-Stream bus.
//
// Ports:
//   s_axis_* : incoming unaligned AXI-Stream beats (64-bit data, 8-bit keep)
//   m_axis_* : outgoing realigned AXI-Stream beats (64-bit data, 8-bit keep)
//   cfg_offset : byte index (0..7) in the incoming beat where the message starts
//   cfg_len    : message length in bytes (1..65535); 0 is ignored
//   cfg_start  : one-cycle command. Accepted when cfg_ready is high. If the
//                module is busy, the command is held in a one-deep pending
//                register and started when the current message finishes.
//   cfg_ready  : high when a new command can be accepted (pending slot free)
//   trunc_err  : one-cycle pulse, aligned with the last output beat of a
//                message that was cut short (upstream tlast / tkeep ended the
//                data before cfg_len bytes were delivered)
//
// Contract: a message's first byte is in the FIRST upstream beat accepted
// after the command starts (at lane cfg_offset). Bytes that follow the end of
// the message in its last upstream beat are not preserved.

module byte_realign
  import itch_pkg::*;
(
  input  logic                   clk,
  input  logic                   rst,

  // Configuration for next packet/message
  input  logic [2:0]             cfg_offset,
  input  logic [15:0]            cfg_len,
  input  logic                   cfg_start,
  output logic                   cfg_ready,
  output logic                   trunc_err,

  // Upstream AXI-Stream slave interface
  input  logic [AXIS_DATA_W-1:0] s_axis_tdata,
  input  logic [AXIS_KEEP_W-1:0] s_axis_tkeep,
  input  logic                   s_axis_tvalid,
  input  logic                   s_axis_tlast,
  output logic                   s_axis_tready,

  // Downstream AXI-Stream master interface
  output logic [AXIS_DATA_W-1:0] m_axis_tdata,
  output logic [AXIS_KEEP_W-1:0] m_axis_tkeep,
  output logic                   m_axis_tvalid,
  output logic                   m_axis_tlast,
  input  logic                   m_axis_tready
);

  // States
  typedef enum logic [1:0] {
    ST_IDLE   = 2'd0,  // no message in progress
    ST_LOAD   = 2'd1,  // offset != 0: waiting for the first beat (goes into prev)
    ST_STREAM = 2'd2,  // emitting beats
    ST_FLUSH  = 2'd3   // everything left is already in prev: emit it, no input needed
  } state_e;

  (* max_fanout = 32 *) state_e state_q;   // drives the whole control logic: Vivado copies it
  state_e state_d;

  // Active message
  logic [2:0]  offset_q, offset_d;
  // extract_reset = no: keep the "zero" cases of rem_bytes_d in the D logic, not on the reset pin
  (* extract_reset = "no" *) logic [15:0] rem_bytes_q;
  logic [15:0] rem_bytes_d;

  // Pending (queued) command
  logic        pend_valid_q, pend_valid_d;
  logic [2:0]  pend_off_q, pend_off_d;
  logic [15:0] pend_len_q, pend_len_d;

  // Carry storage for previous beat
  logic [AXIS_DATA_W-1:0] prev_data_q, prev_data_d;
  logic [AXIS_KEEP_W-1:0] prev_keep_q, prev_keep_d;

  // Output staging registers (to guarantee registered outputs for timing)
  logic [AXIS_DATA_W-1:0] m_data_q, m_data_d;
  logic [AXIS_KEEP_W-1:0] m_keep_q, m_keep_d;
  logic                   m_valid_q, m_valid_d;
  logic                   m_last_q,  m_last_d;
  logic                   err_q,     err_d;

  assign m_axis_tdata  = m_data_q;
  assign m_axis_tkeep  = m_keep_q;
  assign m_axis_tvalid = m_valid_q;
  assign m_axis_tlast  = m_last_q;
  assign trunc_err     = err_q;
  assign cfg_ready     = !pend_valid_q;

  // We can take upstream data if our output buffer is empty or being
  // accepted by downstream this cycle.
  logic out_ready;
  assign out_ready = !m_valid_q || m_axis_tready;

  // 128-bit barrel shifter window: prev in the low half, current beat high
  logic [127:0] window_data;
  logic [15:0]  window_keep;
  logic [63:0]  shifted_data;
  logic [7:0]   shifted_keep;

  always_comb begin
    window_data = {s_axis_tdata, prev_data_q};
    window_keep = {s_axis_tkeep, prev_keep_q};

    shifted_data = window_data[8 * 32'(offset_q) +: 64];
    shifted_keep = window_keep[4'(offset_q) +: 8];
  end

  // keep mask for n valid bytes (n = 0..8)
  function automatic logic [7:0] keep_mask(input logic [15:0] n);
    return 8'((16'd1 << n) - 16'd1);
  endfunction

  // Handshake helper
  logic s_accept;
  assign s_accept = s_axis_tvalid && s_axis_tready;

  // Working variables (module scope, so lint stays clean)
  logic        cmd_valid;      // a command is available this cycle
  logic [2:0]  cmd_off;
  logic [15:0] cmd_len;
  logic        start_phase;    // IDLE with a command, or LOAD
  logic [2:0]  eff_off;        // offset / length in force this cycle
  logic [15:0] eff_len;
  logic [15:0] tail_bytes;     // message bytes held in prev = 8 - offset
  logic        pt_active;      // offset-0 pass-through this cycle
  logic [15:0] pt_len;
  logic [15:0] bib;            // bytes in this output beat
  logic [7:0]  fl_keep;
  logic [7:0]  fl_mask;

  // State machine and datapath logic
  always_comb begin
    state_d      = state_q;
    offset_d     = offset_q;
    rem_bytes_d  = rem_bytes_q;
    prev_data_d  = prev_data_q;
    prev_keep_d  = prev_keep_q;
    pend_valid_d = pend_valid_q;
    pend_off_d   = pend_off_q;
    pend_len_d   = pend_len_q;

    m_data_d     = m_data_q;
    m_keep_d     = m_keep_q;
    m_valid_d    = m_valid_q;
    m_last_d     = m_last_q;
    err_d        = 1'b0;

    s_axis_tready = 1'b0;

    // Clear output register if downstream takes it
    if (m_axis_tvalid && m_axis_tready) begin
      m_valid_d = 1'b0;
      m_last_d  = 1'b0;
    end

    // ---- Command source: pending slot has priority, else the live pulse ----
    cmd_valid = 1'b0;
    cmd_off   = cfg_offset;
    cmd_len   = cfg_len;
    if (pend_valid_q) begin
      cmd_valid = 1'b1;
      cmd_off   = pend_off_q;
      cmd_len   = pend_len_q;
    end else if (cfg_start && (cfg_len != 16'd0)) begin
      cmd_valid = 1'b1;
    end

    // A command that arrives while busy is parked in the pending slot
    if (state_q != ST_IDLE) begin
      if (cfg_start && cfg_ready && (cfg_len != 16'd0)) begin
        pend_valid_d = 1'b1;
        pend_off_d   = cfg_offset;
        pend_len_d   = cfg_len;
      end
    end else if (cmd_valid) begin
      pend_valid_d = 1'b0;  // consumed
    end

    start_phase = ((state_q == ST_IDLE) && cmd_valid) || (state_q == ST_LOAD);
    eff_off     = (state_q == ST_LOAD) ? offset_q   : cmd_off;
    eff_len     = (state_q == ST_LOAD) ? rem_bytes_q : cmd_len;
    tail_bytes  = 16'd8 - 16'(eff_off);

    if ((state_q == ST_IDLE) && cmd_valid) begin
      offset_d    = cmd_off;
      rem_bytes_d = cmd_len;
    end

    // Offset-0 pass-through (first beat or later beats)
    pt_active = (start_phase && (eff_off == 3'd0)) ||
                ((state_q == ST_STREAM) && (offset_q == 3'd0));
    pt_len    = (state_q == ST_STREAM) ? rem_bytes_q : eff_len;
    bib       = 16'd0;
    fl_mask   = 8'd0;
    fl_keep   = 8'd0;

    if (pt_active) begin
      s_axis_tready = out_ready;
      if (s_accept) begin
        bib       = (pt_len > 16'd8) ? 16'd8 : pt_len;
        m_data_d  = s_axis_tdata;
        m_keep_d  = keep_mask(bib) & s_axis_tkeep;
        m_valid_d = 1'b1;
        m_last_d  = (pt_len <= 16'd8) || s_axis_tlast;
        // short: upstream ended early, or tkeep has fewer bytes than owed
        err_d     = ((pt_len <= 16'd8) || s_axis_tlast) &&
                    ((s_axis_tlast && (pt_len > 16'd8)) ||
                     ((keep_mask(bib) & s_axis_tkeep) != keep_mask(bib)));

        // pt_len - min(8, pt_len), without waiting for bib
        rem_bytes_d = (pt_len > 16'd8) ? (pt_len - 16'd8) : 16'd0;
        // rem_bytes_d == 0 is the same as pt_len <= 8: no need to wait for the subtraction
        if ((pt_len <= 16'd8) || s_axis_tlast) state_d = ST_IDLE;
        else                                    state_d = ST_STREAM;
      end else if (start_phase) begin
        state_d = ST_STREAM;
      end

    end else if (start_phase) begin
      // offset != 0: capture the first beat into prev
      s_axis_tready = 1'b1;
      if (s_accept) begin
        prev_data_d = s_axis_tdata;
        prev_keep_d = s_axis_tkeep;
        // Issue 1/2 fix: if the whole message is already in this beat (or
        // upstream ended), no further input is needed.
        // eff_off is 1 to 7 here, so tail_bytes is 1 to 7: compare without a carry chain
        if (((eff_len[15:3] == 13'd0) && (eff_len[2:0] <= ((~eff_off) + 3'd1))) || s_axis_tlast)
          state_d = ST_FLUSH;
        else                                         state_d = ST_STREAM;
      end else begin
        state_d = ST_LOAD;
      end

    end else begin
      case (state_q)
        ST_STREAM: begin
          // offset != 0; prev holds the first (8 - offset) unsent bytes and
          // rem_bytes > (8 - offset), so a new beat is always needed.
          s_axis_tready = out_ready;
          if (s_accept) begin
            tail_bytes = 16'd8 - 16'(offset_q);
            bib        = (rem_bytes_q > 16'd8) ? 16'd8 : rem_bytes_q;

            m_data_d  = shifted_data;
            m_keep_d  = keep_mask(bib) & shifted_keep;
            m_valid_d = 1'b1;
            // only the final beat of the message can report a short message;
            // otherwise ST_FLUSH reports it
            err_d     = (rem_bytes_q <= 16'd8) &&
                        ((keep_mask(bib) & shifted_keep) != keep_mask(bib));

            prev_data_d = s_axis_tdata;
            prev_keep_d = s_axis_tkeep;

            rem_bytes_d = (rem_bytes_q > 16'd8) ? (rem_bytes_q - 16'd8) : 16'd0;   // minus min(8, rem)
            if (rem_bytes_q <= 16'd8) begin             // same as rem_bytes_d == 0
              m_last_d = 1'b1;
              state_d  = ST_IDLE;
            end else if (s_axis_tlast && (32'($countones(s_axis_tkeep)) <= 32'(offset_q))) begin
              // Upstream ended and this beat leaves no byte at lane offset or above: this
              // output beat is the last one (short message), so FLUSH never sends an empty beat
              m_last_d = 1'b1;
              err_d    = 1'b1;
              state_d  = ST_IDLE;
            end else if (((rem_bytes_q[15:4] == 12'd0) && (rem_bytes_q[3:0] <= 4'(4'd0 - 4'(offset_q)))) ||
                         s_axis_tlast) begin   // rem_bytes_d <= tail_bytes: rem_bytes_q <= 16 - offset_q (9 to 15)
              // Issue 1 fix: the rest is already in prev -> flush it now
              state_d = ST_FLUSH;
            end
          end
        end

        ST_FLUSH: begin
          // Emit the residual bytes that are held in prev
          if (out_ready) begin
            tail_bytes = 16'd8 - 16'(offset_q);
            bib        = (rem_bytes_q > tail_bytes) ? tail_bytes : rem_bytes_q;
            fl_mask    = keep_mask(bib);
            fl_keep    = fl_mask & 8'(prev_keep_q >> offset_q);

            m_data_d  = 64'(prev_data_q >> (8 * 32'(offset_q)));
            m_keep_d  = fl_keep;
            m_valid_d = 1'b1;
            m_last_d  = 1'b1;
            // Issue 5: short message (length or keep ran out)
            err_d     = (rem_bytes_q > tail_bytes) || (fl_keep != fl_mask);

            state_d = ST_IDLE;
          end
        end

        default: state_d = ST_IDLE;
      endcase
    end
  end

  // Sequential registers
  always_ff @(posedge clk) begin
    if (rst) begin
      state_q      <= ST_IDLE;
      offset_q     <= 3'd0;
      rem_bytes_q  <= 16'd0;
      pend_valid_q <= 1'b0;
      pend_off_q   <= 3'd0;
      pend_len_q   <= 16'd0;
      prev_data_q  <= '0;
      prev_keep_q  <= '0;
      m_data_q     <= '0;
      m_keep_q     <= '0;
      m_valid_q    <= 1'b0;
      m_last_q     <= 1'b0;
      err_q        <= 1'b0;
    end else begin
      state_q      <= state_d;
      offset_q     <= offset_d;
      rem_bytes_q  <= rem_bytes_d;
      pend_valid_q <= pend_valid_d;
      pend_off_q   <= pend_off_d;
      pend_len_q   <= pend_len_d;
      prev_data_q  <= prev_data_d;
      prev_keep_q  <= prev_keep_d;
      m_data_q     <= m_data_d;
      m_keep_q     <= m_keep_d;
      m_valid_q    <= m_valid_d;
      m_last_q     <= m_last_d;
      err_q        <= err_d;
    end
  end

endmodule
