`timescale 1ns/1ps
// Randomised self-checking test for moldudp64_deframer (+ byte_realign).
//
// The testbench builds MoldUDP64 packets, applies the receive rules of
// docs/architecture.md section 3.1 in its own model, and checks:
//   * every forwarded ITCH message (bytes, length, order, tlast, tkeep)
//   * expected_seq and the four counters
// Run: make sim-deframer   (Verilator; Icarus does not support the queues)
module tb_moldudp64_deframer;
  logic clk = 0, rst = 1;
  logic [63:0] s_data; logic [7:0] s_keep; logic s_valid, s_last, s_ready;
  logic [63:0] m_data; logic [7:0] m_keep; logic m_valid, m_last, m_ready;
  logic [63:0] expected_seq;
  logic [31:0] gap_count, dup_count, err_count, session_err_count;

  moldudp64_deframer dut (
    .clk, .rst,
    .s_axis_tdata(s_data), .s_axis_tkeep(s_keep), .s_axis_tvalid(s_valid),
    .s_axis_tlast(s_last), .s_axis_tready(s_ready),
    .m_axis_tdata(m_data), .m_axis_tkeep(m_keep), .m_axis_tvalid(m_valid),
    .m_axis_tlast(m_last), .m_axis_tready(m_ready),
    .expected_seq, .gap_count, .dup_count, .err_count, .session_err_count);

  always #5 clk = ~clk;

  // ------------------------------------------------------------ model state
  bit        mdl_first = 1;     // next accepted packet is the first after reset
  bit        mdl_sess_valid = 0;
  int        mdl_sess = 0;
  longint unsigned mdl_exp = 0;
  int        mdl_gap = 0, mdl_dup = 0, mdl_err = 0, mdl_sess_err = 0;
  byte       exp_bytes[$];      // flattened expected output messages
  int        exp_lens[$];
  int        errors = 0, msgs_out = 0, pkts = 0;
  int        out_cnt = 0;
  byte       e;

  // ----------------------------------------------------------- output checker
  always @(posedge clk) if (!rst) begin
    m_ready <= ($urandom_range(0,3) != 0);
    if (m_valid && m_ready) begin
      // tkeep must be all ones, except on the last beat: contiguous from lane 0
      if (!m_last && m_keep != 8'hFF) begin errors++; $display("[%0t] keep != FF on non-last beat: %02h", $time, m_keep); end
      if (m_last && ((m_keep & (m_keep + 8'd1)) != 8'd0 || m_keep == 8'd0)) begin
        errors++; $display("[%0t] bad keep on last beat: %02h", $time, m_keep);
      end
      for (int i = 0; i < 8; i++) if (m_keep[i]) begin
        if (exp_bytes.size() == 0) begin errors++; $display("[%0t] EXTRA output byte", $time); end
        else begin
          e = exp_bytes.pop_front();
          if (e !== m_data[8*i +: 8]) begin
            errors++; $display("[%0t] MISMATCH exp=%02h got=%02h", $time, e, m_data[8*i +: 8]);
          end
        end
        out_cnt++;
      end
      if (m_last) begin
        if (exp_lens.size() == 0) begin errors++; $display("[%0t] EXTRA message", $time); end
        else begin
          if (out_cnt != exp_lens[0]) begin errors++; $display("[%0t] LEN exp=%0d got=%0d", $time, exp_lens[0], out_cnt); end
          void'(exp_lens.pop_front());
        end
        out_cnt = 0; msgs_out++;
      end
    end
  end

  // -------------------------------------------------------- packet transport
  task automatic send_bytes(input byte pkt[$], input bit gaps);
    int total, nbeats;
    total  = pkt.size();
    nbeats = (total + 7) / 8;
    @(negedge clk);          // drive only on the falling edge (no race with the DUT)
    for (int b = 0; b < nbeats; b++) begin
      if (gaps) while ($urandom_range(0,3) == 0) begin s_valid = 0; @(negedge clk); end
      s_valid = 1; s_last = (b == nbeats-1); s_keep = 0; s_data = 0;
      for (int l = 0; l < 8; l++) if (b*8 + l < total) begin
        s_data[8*l +: 8] = pkt[b*8 + l]; s_keep[l] = 1;
      end
      @(posedge clk);
      while (!s_ready) @(posedge clk);
      @(negedge clk);
    end
    s_valid = 0; s_last = 0;
    pkts++;
  endtask

  // -------------------------------------------------- packet build + model
  // kind: 0 in-order, 1 gap, 2 stale/overlap, 3 heartbeat, 4 end of session,
  //       5 wrong session, 6 too short, 7 corrupt length, 8 oversize
  task automatic do_packet(input int kind, input int sess_id, input longint unsigned seq,
                           input int count, input int maxlen, input bit gaps);
    byte pkt[$];
    byte mb[$];            // message bytes
    int  ml[$];            // message lengths
    int  mstart[$];
    int  bad_idx, n, skip;
    longint unsigned exp_old;
    int  cnt_field;

    bad_idx = -1;
    n = (kind == 3 || kind == 4 || kind == 6 || kind == 8) ? 0 : count;

    // random messages
    for (int i = 0; i < n; i++) begin
      int l;
      l = ($urandom_range(0,9) == 0) ? 0 : $urandom_range(1, maxlen);   // some zero-length
      ml.push_back(l);
    end

    // header
    for (int i = 0; i < 10; i++) pkt.push_back(8'h41 + i + sess_id);
    for (int i = 7; i >= 0; i--) pkt.push_back(seq[8*i +: 8]);
    cnt_field = (kind == 4) ? 16'hFFFF : n;
    pkt.push_back(cnt_field[15:8]);
    pkt.push_back(cnt_field[7:0]);

    // message blocks
    if (kind == 7 && n > 0) bad_idx = n - 1;
    for (int i = 0; i < n; i++) begin
      int lf;
      lf = ml[i] + ((i == bad_idx) ? $urandom_range(40, 90) : 0);
      pkt.push_back(lf[15:8]);
      pkt.push_back(lf[7:0]);
      for (int j = 0; j < ml[i]; j++) begin
        byte b;
        b = $urandom_range(0,255);
        pkt.push_back(b);
        mb.push_back(b);
      end
    end
    if (kind == 6) begin                      // keep only 1..19 bytes
      int keep_n;
      keep_n = $urandom_range(1,19);
      while (pkt.size() > keep_n) void'(pkt.pop_back());
    end
    if (kind == 8) begin                      // bigger than the 2048-byte buffer
      while (pkt.size() < 2100) pkt.push_back(8'h5A);
    end

    // ---------------------------------------------------------------- model
    if (kind == 6 || kind == 8) begin
      mdl_err++;
    end else if (mdl_sess_valid && sess_id != mdl_sess) begin
      mdl_sess_err++;
    end else begin
      mdl_sess_valid = 1; mdl_sess = sess_id;
      exp_old = mdl_first ? seq : mdl_exp;
      mdl_first = 0;
      if (seq > exp_old) mdl_gap++;
      skip = 0;
      if (seq < exp_old) skip = ((exp_old - seq) > n) ? n : int'(exp_old - seq);
      begin
        int off;
        off = 0;
        for (int i = 0; i < n; i++) begin
          if (i == bad_idx) begin
            mdl_err++;
          end else if (i < skip) begin
            mdl_dup++;
          end else if (ml[i] > 0) begin
            exp_lens.push_back(ml[i]);
            for (int j = 0; j < ml[i]; j++) exp_bytes.push_back(mb[off + j]);
          end
          off += ml[i];
        end
      end
      mdl_exp = (seq + n > exp_old) ? seq + n : exp_old;
    end

    send_bytes(pkt, gaps);
  endtask

  // Wait until the DUT has handed out everything it should
  task automatic drain();
    int t = 0;
    while ((exp_lens.size() != 0 || dut.state_q != 3'd0) && t < 20000) begin @(posedge clk); t++; end
    repeat (4) @(posedge clk);
    if (exp_lens.size() != 0) begin errors++; $display("HANG: %0d message(s) not delivered", exp_lens.size()); exp_lens.delete(); exp_bytes.delete(); end
  endtask

  task automatic check_status(input string tag);
    if (expected_seq !== mdl_exp) begin errors++; $display("[%s] expected_seq exp=%0d got=%0d", tag, mdl_exp, expected_seq); end
    if (gap_count !== mdl_gap)         begin errors++; $display("[%s] gap_count exp=%0d got=%0d", tag, mdl_gap, gap_count); end
    if (dup_count !== mdl_dup)         begin errors++; $display("[%s] dup_count exp=%0d got=%0d", tag, mdl_dup, dup_count); end
    if (err_count !== mdl_err)         begin errors++; $display("[%s] err_count exp=%0d got=%0d", tag, mdl_err, err_count); end
    if (session_err_count !== mdl_sess_err) begin errors++; $display("[%s] session_err_count exp=%0d got=%0d", tag, mdl_sess_err, session_err_count); end
  endtask

  initial begin #400000000; $display("WATCHDOG: timeout errors=%0d msgs=%0d pkts=%0d", errors, msgs_out, pkts); $finish; end

  int kind;
  longint unsigned sq;
  initial begin
    s_valid = 0; s_last = 0; s_data = 0; s_keep = 0; m_ready = 1;
    repeat (4) @(posedge clk); rst = 0; @(negedge clk);

    // 1. directed: first packet adopts its seq, then in-order packets
    do_packet(0, 0, 1000, 3, 30, 0); drain(); check_status("first");
    do_packet(0, 0, 1003, 5, 40, 1); drain(); check_status("inorder");
    // heartbeat in sequence, heartbeat with a gap, end of session
    do_packet(3, 0, 1008, 0, 10, 0); drain(); check_status("heartbeat");
    do_packet(3, 0, 1012, 0, 10, 0); drain(); check_status("hb-gap");
    do_packet(4, 0, 1012, 0, 10, 0); drain(); check_status("eos");
    // stale: full duplicate, partial overlap
    do_packet(2, 0, 1005, 4, 20, 0); drain(); check_status("stale");
    do_packet(2, 0, 1010, 6, 20, 0); drain(); check_status("overlap");
    // wrong session, too short, corrupt length, oversize
    do_packet(5, 1, 2000, 2, 20, 0); drain(); check_status("session");
    do_packet(6, 0, 3000, 0, 10, 0); drain(); check_status("short");
    do_packet(7, 0, mdl_exp, 3, 20, 0); drain(); check_status("corrupt");
    do_packet(8, 0, 0, 0, 10, 0); drain(); check_status("oversize");
    $display("directed done: msgs=%0d pkts=%0d errors=%0d", msgs_out, pkts, errors);

    // 2. random mix
    repeat (1500) begin
      kind = $urandom_range(0, 99);
      if      (kind < 50) do_packet(0, 0, mdl_exp, $urandom_range(1,8), 45, $urandom_range(0,1));
      else if (kind < 60) do_packet(1, 0, mdl_exp + $urandom_range(1,5), $urandom_range(1,6), 45, 1);
      else if (kind < 72) begin
        sq = (mdl_exp > 6) ? mdl_exp - $urandom_range(1,6) : mdl_exp;
        do_packet(2, 0, sq, $urandom_range(1,8), 30, 1);
      end
      else if (kind < 80) do_packet(3, 0, (mdl_exp > 0 && $urandom_range(0,2) == 0) ? mdl_exp - 1 : mdl_exp + $urandom_range(0,3), 0, 10, 0);
      else if (kind < 84) do_packet(4, 0, mdl_exp, 0, 10, 0);
      else if (kind < 90) do_packet(5, 1, mdl_exp, $urandom_range(1,4), 20, 0);
      else if (kind < 94) do_packet(6, 0, mdl_exp, 0, 10, 1);
      else if (kind < 99) do_packet(7, 0, mdl_exp, $urandom_range(1,5), 25, 1);
      else                do_packet(8, 0, mdl_exp, 0, 10, 0);
      if ($urandom_range(0,7) == 0) begin drain(); check_status("rand"); end
    end
    drain();
    check_status("final");

    if (errors == 0 && exp_bytes.size() == 0)
      $display("\nPASS: %0d packets, %0d messages, gaps=%0d dups=%0d errs=%0d sess_errs=%0d",
               pkts, msgs_out, mdl_gap, mdl_dup, mdl_err, mdl_sess_err);
    else
      $display("\nFAIL: %0d errors, %0d expected bytes left", errors, exp_bytes.size());
    $finish;
  end
endmodule
