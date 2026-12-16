`timescale 1ns/1ps
// Randomised self-checking test for byte_realign.
// Each trial: random offset 0..7, length 1..40, random upstream gaps and
// downstream back-pressure. Expected output bytes are the message bytes.
module tb_byte_realign_rand;
  logic clk = 0, rst = 1;
  logic [2:0]  cfg_offset; logic [15:0] cfg_len; logic cfg_start;
  logic cfg_ready, trunc_err;
  logic [63:0] s_data; logic [7:0] s_keep; logic s_valid, s_last, s_ready;
  logic [63:0] m_data; logic [7:0] m_keep; logic m_valid, m_last, m_ready;

  byte_realign dut (.clk, .rst, .cfg_offset, .cfg_len, .cfg_start, .cfg_ready, .trunc_err,
    .s_axis_tdata(s_data), .s_axis_tkeep(s_keep), .s_axis_tvalid(s_valid),
    .s_axis_tlast(s_last), .s_axis_tready(s_ready),
    .m_axis_tdata(m_data), .m_axis_tkeep(m_keep), .m_axis_tvalid(m_valid),
    .m_axis_tlast(m_last), .m_axis_tready(m_ready));

  always #5 clk = ~clk;

  byte exp_q[$];          // expected output bytes (all messages, in order)
  int  exp_msgs_left;
  int  errors = 0, got_msgs = 0;
  int  out_cnt;           // bytes received in current message
  int  cur_len[$];

  byte e;
  int  err_pulses = 0, err_expected = 0;
  // trunc_err must pulse exactly with the last beat of a short message
  always @(posedge clk) if (!rst) begin
    if (trunc_err) begin
      err_pulses++;
      if (!(m_valid && m_last)) begin errors++; $display("[%0t] trunc_err not with last beat", $time); end
    end
  end
  // scoreboard
  always @(posedge clk) if (!rst) begin
    m_ready <= ($urandom_range(0,3) != 0);
    if (m_valid && m_ready) begin
      for (int i = 0; i < 8; i++) if (m_keep[i]) begin
        if (exp_q.size() == 0) begin errors++; $display("EXTRA byte"); end
        else begin
          e = exp_q.pop_front();
          if (e !== m_data[8*i +: 8]) begin
            errors++; $display("[%0t] MISMATCH exp=%02h got=%02h", $time, e, m_data[8*i +: 8]);
          end
        end
        out_cnt++;
      end
      if (m_last) begin
        if (out_cnt != cur_len[0]) begin errors++; $display("LEN exp=%0d got=%0d", cur_len[0], out_cnt); end
        void'(cur_len.pop_front()); out_cnt = 0; got_msgs++;
      end
    end
  end

  task automatic send_msg(input int off, input int len, input bit gaps, input int junk_tail);
    byte stream[$];
    int  total, nbeats;
    // junk header bytes then message bytes
    for (int i = 0; i < off; i++) stream.push_back(8'hEE);
    for (int i = 0; i < len; i++) begin
      byte b;
      b = $urandom_range(0,255);
      stream.push_back(b); exp_q.push_back(b);
    end
    // trailing junk only up to the end of the message's last beat: the module
    // does not drain whole extra beats after the message (see contract)
    for (int i = 0; i < junk_tail && ((off+len+i) % 8) != 0; i++) stream.push_back(8'hDD);
    cur_len.push_back(len);
    total  = stream.size();
    nbeats = (total + 7) / 8;

    // issue command (wait for cfg_ready)
    @(negedge clk);
    while (!cfg_ready) @(negedge clk);
    cfg_offset = off; cfg_len = len; cfg_start = 1;
    @(negedge clk); cfg_start = 0;

    for (int b = 0; b < nbeats; b++) begin
      if (gaps) while ($urandom_range(0,2) == 0) begin s_valid = 0; @(negedge clk); end
      s_valid = 1; s_last = (b == nbeats-1); s_keep = 0; s_data = 0;
      for (int l = 0; l < 8; l++) if (b*8+l < total) begin
        s_data[8*l +: 8] = stream[b*8+l]; s_keep[l] = 1;
      end
      @(posedge clk);
      while (!s_ready) @(posedge clk);
      @(negedge clk);
    end
    s_valid = 0; s_last = 0;
  endtask


  // Send one beat built from stream[b*8 +: 8]
  task automatic put_beat(input byte stream[$], input int b, input bit last);
    s_valid = 1; s_last = last; s_keep = 0; s_data = 0;
    for (int l = 0; l < 8; l++) if (b*8+l < stream.size()) begin
      s_data[8*l +: 8] = stream[b*8+l]; s_keep[l] = 1;
    end
    @(posedge clk);
    while (!s_ready) @(posedge clk);
    @(negedge clk);
  endtask

  task automatic pulse_cmd(input int off, input int len);
    @(negedge clk);
    while (!cfg_ready) @(negedge clk);
    cfg_offset = off; cfg_len = len; cfg_start = 1;
    @(negedge clk); cfg_start = 0;
  endtask

  // Command says `len` bytes but the packet only carries `actual` of them.
  // Expect: `actual` bytes out, tlast, and exactly one trunc_err pulse.
  task automatic send_short(input int off, input int len, input int actual);
    byte stream[$];
    int nbeats;
    for (int i = 0; i < off; i++) stream.push_back(8'hEE);
    for (int i = 0; i < actual; i++) begin
      byte b;
      b = $urandom_range(0,255);
      stream.push_back(b); exp_q.push_back(b);
    end
    cur_len.push_back(actual);
    err_expected++;
    nbeats = (stream.size() + 7) / 8;
    pulse_cmd(off, len);
    for (int b = 0; b < nbeats; b++) put_beat(stream, b, b == nbeats-1);
    s_valid = 0; s_last = 0;
  endtask

  // Second command arrives while the first message is still in progress.
  task automatic send_two(input int offA, input int lenA, input int offB, input int lenB);
    byte sa[$], sb[$];
    int na, nb;
    for (int i = 0; i < offA; i++) sa.push_back(8'hEE);
    for (int i = 0; i < lenA; i++) begin byte x; x = $urandom_range(0,255); sa.push_back(x); exp_q.push_back(x); end
    for (int i = 0; i < offB; i++) sb.push_back(8'hEE);
    for (int i = 0; i < lenB; i++) begin byte x; x = $urandom_range(0,255); sb.push_back(x); exp_q.push_back(x); end
    cur_len.push_back(lenA); cur_len.push_back(lenB);
    na = (sa.size() + 7) / 8; nb = (sb.size() + 7) / 8;

    pulse_cmd(offA, lenA);
    put_beat(sa, 0, na == 1);                 // A's first beat is in
    s_valid = 0; s_last = 0;                  // stop re-sending it while B is posted
    // Park command B now (module is busy with A, or A is finishing)
    cfg_offset = offB; cfg_len = lenB; cfg_start = 1;
    @(negedge clk); cfg_start = 0;
    @(negedge clk);
    for (int b = 1; b < na; b++) put_beat(sa, b, b == na-1);
    s_valid = 0; s_last = 0;
    for (int b = 0; b < nb; b++) put_beat(sb, b, b == nb-1);
    s_valid = 0; s_last = 0;
  endtask

  task automatic drain();
    int t = 0;
    while ((cur_len.size() != 0) && t < 400) begin @(posedge clk); t++; end
    if (cur_len.size() != 0) begin errors++; $display("HANG: %0d msg(s) not delivered", cur_len.size()); cur_len.delete(); exp_q.delete(); end
  endtask

  initial begin #50000000; $display("WATCHDOG: sim timeout, errors=%0d msgs=%0d", errors, got_msgs); $finish; end

  initial begin
    cfg_offset = 0; cfg_len = 0; cfg_start = 0; s_valid = 0; s_last = 0; s_data = 0; s_keep = 0; m_ready = 1;
    out_cnt = 0;
    repeat (4) @(posedge clk); rst = 0; @(negedge clk);

    // 1. every offset x several lengths, exact fit (tlast on last needed beat), no gaps
    for (int off = 0; off < 8; off++)
      for (int len = 1; len <= 24; len++) begin
        send_msg(off, len, 0, 0); drain();
      end
    $display("phase1 done msgs=%0d errors=%0d", got_msgs, errors);
    // 2. same with trailing junk bytes after the message in the same packet, with gaps
    for (int off = 0; off < 8; off++)
      for (int len = 1; len <= 24; len++) begin
        send_msg(off, len, 1, $urandom_range(0,12)); drain();
      end
    $display("phase2 done msgs=%0d errors=%0d", got_msgs, errors);
    // 3. random, back-to-back commands (second command queued while busy)
    repeat (300) begin
      send_msg($urandom_range(0,7), $urandom_range(1,40), $urandom_range(0,1), $urandom_range(0,10));
      if ($urandom_range(0,1)) drain();
    end
    drain();
    $display("phase3 done msgs=%0d errors=%0d", got_msgs, errors);

    // 4. truncated packets: trunc_err must fire, bytes delivered must match
    for (int off = 0; off < 8; off++)
      for (int len = 2; len <= 20; len++)
        for (int actual = 1; actual < len; actual++) begin
          send_short(off, len, actual); drain();
        end
    $display("phase4 done msgs=%0d errors=%0d trunc_err pulses=%0d", got_msgs, errors, err_pulses);

    // 5. command arrives while busy (pending slot)
    for (int offA = 0; offA < 8; offA++)
      for (int offB = 0; offB < 8; offB++) begin
        send_two(offA, $urandom_range(1,30), offB, $urandom_range(1,30)); drain();
      end
    $display("phase5 done msgs=%0d errors=%0d", got_msgs, errors);

    if (err_pulses != err_expected) begin
      errors++; $display("trunc_err pulses: expected %0d got %0d", err_expected, err_pulses);
    end
    if (errors == 0 && exp_q.size() == 0) $display("\nPASS: %0d messages", got_msgs);
    else $display("\nFAIL: %0d errors, %0d expected bytes left", errors, exp_q.size());
    $finish;
  end
endmodule
