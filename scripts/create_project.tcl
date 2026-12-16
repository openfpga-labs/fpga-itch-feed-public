# Create a Vivado project for system_top (fit profile), to open in the GUI.
# Run from the repository root; the part is an argument and can be changed later in
# Settings > General > Project device:
#
#   vivado -mode batch -source scripts/create_project.tcl -tclargs <part>
#   then open build/vivado/itch_feed.xpr
#
# For the full profile set the generics in Settings > Synthesis > More Options, or edit below.
if {$argc < 1} {
  puts "usage: vivado -mode batch -source scripts/create_project.tcl -tclargs <part>"
  exit 1
}
# The order table array is about 3.9 Mbit; Vivado's default limit for one array is 1,000,000 bits.
# Runs started from a project are separate processes, so also put the same line in
# %APPDATA%/Xilinx/Vivado/Vivado_init.tcl (Windows) or ~/.Xilinx/Vivado/Vivado_init.tcl (Linux).
set_param synth.elaboration.rodinMoreOptions {rt::set_parameter var_size_limit 4000000}
set part [lindex $argv 0]
create_project -force itch_feed build/vivado -part $part

add_files -fileset sources_1 [list \
  rtl/pkg/itch_pkg.sv rtl/common/byte_realign.sv rtl/eth_ip_udp_rx.sv rtl/cfg_regs.sv \
  rtl/moldudp64_deframer.sv rtl/deframer_tap.sv rtl/day_clear.sv rtl/itch_parser.sv \
  rtl/symbol_directory.sv rtl/symbol_filter.sv rtl/symbol_lookup.sv rtl/order_table.sv \
  rtl/price_levels.sv rtl/order_book_tob.sv rtl/bbo_udp_tx.sv rtl/system_top.sv]
set_property file_type SystemVerilog [get_files *.sv]
add_files -fileset constrs_1 constraints/system_top.xdc
set_property top system_top [current_fileset]
set_property generic {FULL=0 N_SYMBOLS=4 N_WATCH=4 SETS_LOG2=11 WAYS=16 WINDOW_LOG2=10} [current_fileset]
set_property -name {STEPS.SYNTH_DESIGN.ARGS.MORE OPTIONS} -value {-mode out_of_context} -objects [get_runs synth_1]
puts "Project written to build/vivado/itch_feed.xpr"
