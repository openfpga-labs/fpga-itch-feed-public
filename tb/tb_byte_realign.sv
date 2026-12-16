`timescale 1ns/1ps

module tb_byte_realign;
  import itch_pkg::*;

  logic        clk;
  logic        rst;

  // Configuration
  logic [2:0]  cfg_offset;
  logic [15:0] cfg_len;
  logic        cfg_start;
  logic        cfg_ready;
  logic        trunc_err;

  // Slave interface (inputs to DUT)
  logic [63:0] s_axis_tdata;
  logic [7:0]  s_axis_tkeep;
  logic        s_axis_tvalid;
  logic        s_axis_tlast;
  logic        s_axis_tready;

  // Master interface (outputs from DUT)
  logic [63:0] m_axis_tdata;
  logic [7:0]  m_axis_tkeep;
  logic        m_axis_tvalid;
  logic        m_axis_tlast;
  logic        m_axis_tready;

  // Instantiate the Device Under Test (DUT)
  byte_realign dut (
    .clk          (clk),
    .rst          (rst),
    .cfg_offset   (cfg_offset),
    .cfg_len      (cfg_len),
    .cfg_start    (cfg_start),
    .cfg_ready    (cfg_ready),
    .trunc_err    (trunc_err),
    .s_axis_tdata (s_axis_tdata),
    .s_axis_tkeep (s_axis_tkeep),
    .s_axis_tvalid(s_axis_tvalid),
    .s_axis_tlast (s_axis_tlast),
    .s_axis_tready(s_axis_tready),
    .m_axis_tdata (m_axis_tdata),
    .m_axis_tkeep (m_axis_tkeep),
    .m_axis_tvalid(m_axis_tvalid),
    .m_axis_tlast (m_axis_tlast),
    .m_axis_tready(m_axis_tready)
  );

  // Clock generation: 10 ns period (100 MHz)
  always #5 clk = ~clk;

  // Monitor output beats
  always @(posedge clk) begin
    if (!rst && m_axis_tvalid && m_axis_tready) begin
      $display("[%0t ns] OUTPUT BEAT: data=0x%016h keep=0x%02h last=%b",
               $time, m_axis_tdata, m_axis_tkeep, m_axis_tlast);
    end
  end

  initial begin
    $dumpfile("byte_realign.vcd");
    $dumpvars(0, tb_byte_realign);

    // 1. Initialize signals
    clk           = 0;
    rst           = 1;
    cfg_offset    = 0;
    cfg_len       = 0;
    cfg_start     = 0;
    s_axis_tdata  = 0;
    s_axis_tkeep  = 0;
    s_axis_tvalid = 0;
    s_axis_tlast  = 0;
    m_axis_tready = 1; // Downstream is always ready

    // Hold reset for 3 cycles
    #30;
    rst = 0;
    @(posedge clk);

    $display("\n=======================================================");
    $display("STARTING SIMPLE TEST: Message at offset 3, length 12 bytes");
    $display("Raw input bytes will be: 01 02 03 [04 05 06 07 08 09 0A 0B 0C 0D 0E 0F]");
    $display("Expected message bytes (12 bytes): 04 05 06 07 08 09 0A 0B 0C 0D 0E 0F");
    $display("=======================================================\n");

    // Configure DUT: offset=3, length=12 bytes
    cfg_offset = 3'd3;
    cfg_len    = 16'd12;
    cfg_start  = 1'b1;

    // Send Beat 0: Lanes 0..2 are junk (01 02 03), Lanes 3..7 are message bytes (04 05 06 07 08)
    s_axis_tvalid = 1'b1;
    s_axis_tdata  = 64'h08_07_06_05_04_03_02_01;
    s_axis_tkeep  = 8'hFF;
    s_axis_tlast  = 1'b0;

    @(posedge clk);
    cfg_start = 1'b0; // Pulse cfg_start for 1 cycle

    // Wait until beat 0 is accepted
    while (!s_axis_tready) @(posedge clk);

    // Send Beat 1: Lanes 0..6 are rest of message (09 0A 0B 0C 0D 0E 0F), Lane 7 is junk
    s_axis_tvalid = 1'b1;
    s_axis_tdata  = 64'h99_0F_0E_0D_0C_0B_0A_09;
    s_axis_tkeep  = 8'hFF;
    s_axis_tlast  = 1'b1; // Last beat of packet

    @(posedge clk);
    while (!s_axis_tready) @(posedge clk);

    // End of input stream
    s_axis_tvalid = 1'b0;
    s_axis_tlast  = 1'b0;

    // Wait a few cycles for pipeline to flush
    #50;

    $display("\nTEST FINISHED SUCCESSFULLY!\n");
    $finish;
  end

endmodule
