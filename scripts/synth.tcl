# Out-of-context synthesis and implementation of system_top (fit profile) at 156.25 MHz.
# Run from the repository root; the FPGA part is an argument, so nothing is fixed to one board:
#
#   vivado -mode batch -source scripts/synth.tcl -tclargs <part>
#   e.g.   vivado -mode batch -source scripts/synth.tcl -tclargs xc7a100tcsg324-1
#
# Reports go to results/vivado/ (utilization, timing summary, clocks).
if {$argc < 1} {
  puts "usage: vivado -mode batch -source scripts/synth.tcl -tclargs <part>"
  exit 1
}
# the order table array is about 3.9 Mbit; Vivado's default limit for one array is 1,000,000 bits
set_param synth.elaboration.rodinMoreOptions {rt::set_parameter var_size_limit 4000000}
set part   [lindex $argv 0]
set outdir results/vivado
file mkdir $outdir

read_verilog -sv [list \
  rtl/pkg/itch_pkg.sv rtl/common/byte_realign.sv rtl/eth_ip_udp_rx.sv rtl/cfg_regs.sv \
  rtl/moldudp64_deframer.sv rtl/deframer_tap.sv rtl/day_clear.sv rtl/itch_parser.sv \
  rtl/symbol_directory.sv rtl/symbol_filter.sv rtl/symbol_lookup.sv rtl/order_table.sv \
  rtl/price_levels.sv rtl/order_book_tob.sv rtl/bbo_udp_tx.sv rtl/system_top.sv]
read_xdc constraints/system_top.xdc

# fit profile (config/fit.mk)
synth_design -top system_top -part $part -mode out_of_context \
  -generic FULL=0 -generic N_SYMBOLS=4 -generic N_WATCH=4 \
  -generic SETS_LOG2=11 -generic WAYS=16 -generic WINDOW_LOG2=10
report_utilization    -file $outdir/synth_utilization.rpt
report_timing_summary -file $outdir/synth_timing.rpt

opt_design
place_design
route_design
report_utilization       -file $outdir/impl_utilization.rpt
report_timing_summary    -file $outdir/impl_timing.rpt -max_paths 10
report_clock_utilization -file $outdir/impl_clocks.rpt
