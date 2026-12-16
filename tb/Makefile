# cocotb testbenches. Usage:
#   make                      run the parser tests with Icarus
#   make BLOCK=order_table    run the order_table tests (SETS_LOG2=<n> sets its size)
#   make BLOCK=price_levels   run the price_levels tests (WINDOW_LOG2=<n> sets the window,
#                             6 to 10; N_SYMBOLS=<n> sets the number of stocks)
#   make BLOCK=order_book     run the order book tests (SETS_LOG2, WINDOW_LOG2 and N_SYMBOLS set the sizes)
#   make BLOCK=symbol_filter  run the symbol_filter tests (N_SYMBOLS=<n> sets the watchlist size)
#   make BLOCK=symbol_lookup  run the symbol_lookup tests (N_SYMBOLS=<n> sets the size)
#   make BLOCK=symbol_directory  run the symbol_directory tests (N_SYMBOLS=<n>, N_WATCH=<n>)
#   make BLOCK=deframer_tap   run the deframer_tap tests; BLOCK=day_clear the day_clear tests
#   make BLOCK=bbo_udp_tx     run the bbo_udp_tx tests
#   make BLOCK=eth_ip_udp_rx  run the eth_ip_udp_rx tests
#   make BLOCK=cfg_regs       run the cfg_regs tests (N_SYMBOLS, N_WATCH, LOCATE_BASE set the parameters)
#   make BLOCK=system_top     run the whole-system tests; PROFILE=fit (default) or PROFILE=full (config/*.mk)
#   make BLOCK=top            run the whole path (feed_handler_top) from MoldUDP64 packets.
#                             DFR and FILTER pick the deframer and filter sources (defaults:
#                             rtl/moldudp64_deframer.sv and rtl/symbol_filter.sv)
#   make BLOCK=replay SIM=verilator   replay data/replay (real NASDAQ data) against the golden model
#   make SEED=7               reproduce a random run
#   make WAVES=1              also write a waveform (open it in Surfer)
#   make SIM=verilator        use Verilator (about 1000x faster; the counter-
#                             saturation test of the parser is skipped there)
BLOCK ?= itch_parser
SIM ?= icarus
TOPLEVEL_LANG ?= verilog

REPO := $(abspath $(CURDIR)/..)
PKG  := $(REPO)/rtl/pkg/itch_pkg.sv

ifeq ($(BLOCK),itch_parser)
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/itch_parser.sv
COCOTB_TOPLEVEL = itch_parser
COCOTB_TEST_MODULES = test_parser
endif

ifeq ($(BLOCK),symbol_filter)
# A small watchlist keeps the runs short; N_SYMBOLS=1 and 16 are worth a run too.
N_SYMBOLS ?= 4
export N_SYMBOLS
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/symbol_filter.sv
COCOTB_TOPLEVEL = symbol_filter
COCOTB_TEST_MODULES = test_symbol_filter
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Psymbol_filter.N_SYMBOLS=$(N_SYMBOLS)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GN_SYMBOLS=$(N_SYMBOLS)
endif
endif

ifeq ($(BLOCK),symbol_lookup)
N_SYMBOLS ?= 4
export N_SYMBOLS
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/symbol_lookup.sv
COCOTB_TOPLEVEL = symbol_lookup
COCOTB_TEST_MODULES = test_symbol_lookup
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Psymbol_lookup.N_SYMBOLS=$(N_SYMBOLS)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GN_SYMBOLS=$(N_SYMBOLS)
endif
endif

ifeq ($(BLOCK),symbol_directory)
N_SYMBOLS ?= 4
N_WATCH ?= $(N_SYMBOLS)
export N_SYMBOLS N_WATCH
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/symbol_directory.sv
COCOTB_TOPLEVEL = symbol_directory
COCOTB_TEST_MODULES = test_symbol_directory
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Psymbol_directory.N_SYMBOLS=$(N_SYMBOLS) -Psymbol_directory.N_WATCH=$(N_WATCH)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GN_SYMBOLS=$(N_SYMBOLS) -GN_WATCH=$(N_WATCH)
endif
endif

ifeq ($(BLOCK),deframer_tap)
VERILOG_SOURCES = $(REPO)/rtl/deframer_tap.sv
COCOTB_TOPLEVEL = deframer_tap
COCOTB_TEST_MODULES = test_deframer_tap
endif

ifeq ($(BLOCK),bbo_udp_tx)
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/bbo_udp_tx.sv
COCOTB_TOPLEVEL = bbo_udp_tx
COCOTB_TEST_MODULES = test_bbo_udp_tx
endif

ifeq ($(BLOCK),eth_ip_udp_rx)
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/common/byte_realign.sv $(REPO)/rtl/eth_ip_udp_rx.sv
COCOTB_TOPLEVEL = eth_ip_udp_rx
COCOTB_TEST_MODULES = test_eth_ip_udp_rx
endif

ifeq ($(BLOCK),cfg_regs)
CFG_N_SYMBOLS ?= 4
CFG_N_WATCH ?= 4
LOCATE_BASE ?= 1
N_SYMBOLS := $(CFG_N_SYMBOLS)
N_WATCH := $(CFG_N_WATCH)
export N_SYMBOLS N_WATCH LOCATE_BASE
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/cfg_regs.sv
COCOTB_TOPLEVEL = cfg_regs
COCOTB_TEST_MODULES = test_cfg_regs
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Pcfg_regs.N_SYMBOLS=$(N_SYMBOLS) -Pcfg_regs.N_WATCH=$(N_WATCH) -Pcfg_regs.LOCATE_BASE=$(LOCATE_BASE)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GN_SYMBOLS=$(N_SYMBOLS) -GN_WATCH=$(N_WATCH) -GLOCATE_BASE=$(LOCATE_BASE)
endif
endif

ifeq ($(BLOCK),system_top)
# The profile file of config/ sets FULL, N_SYMBOLS, N_WATCH, SETS_LOG2, WAYS, WINDOW_LOG2.
# PROFILE=fit (default) or PROFILE=full. The build folder is per profile, so parameters are rebuilt.
PROFILE ?= fit
include $(REPO)/config/$(PROFILE).mk
export FULL N_SYMBOLS N_WATCH SETS_LOG2 WAYS WINDOW_LOG2
SIM_BUILD ?= sim_build_system_top_$(PROFILE)_$(SIM)
VERILOG_SOURCES = $(PKG) $(addprefix $(REPO)/rtl/,common/byte_realign.sv eth_ip_udp_rx.sv cfg_regs.sv moldudp64_deframer.sv deframer_tap.sv day_clear.sv itch_parser.sv symbol_directory.sv symbol_filter.sv symbol_lookup.sv order_table.sv price_levels.sv order_book_tob.sv bbo_udp_tx.sv system_top.sv)
COCOTB_TOPLEVEL = system_top
COCOTB_TEST_MODULES = test_system_top
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Psystem_top.FULL=$(FULL) -Psystem_top.N_SYMBOLS=$(N_SYMBOLS) -Psystem_top.N_WATCH=$(N_WATCH) -Psystem_top.SETS_LOG2=$(SETS_LOG2) -Psystem_top.WAYS=$(WAYS) -Psystem_top.WINDOW_LOG2=$(WINDOW_LOG2)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GFULL=$(FULL) -GN_SYMBOLS=$(N_SYMBOLS) -GN_WATCH=$(N_WATCH) -GSETS_LOG2=$(SETS_LOG2) -GWAYS=$(WAYS) -GWINDOW_LOG2=$(WINDOW_LOG2)
endif
endif

ifeq ($(BLOCK),day_clear)
VERILOG_SOURCES = $(REPO)/rtl/day_clear.sv
COCOTB_TOPLEVEL = day_clear
COCOTB_TEST_MODULES = test_day_clear
endif

ifeq ($(BLOCK),order_table)
# A small table keeps the reset sweep short and makes collisions common.
SETS_LOG2 ?= 4
WAYS ?= 2
HASHED ?= 0
export SETS_LOG2 WAYS HASHED
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/order_table.sv
COCOTB_TOPLEVEL = order_table
COCOTB_TEST_MODULES = test_order_table
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Porder_table.SETS_LOG2=$(SETS_LOG2) -Porder_table.WAYS=$(WAYS) -Porder_table.HASHED=$(HASHED)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GSETS_LOG2=$(SETS_LOG2) -GWAYS=$(WAYS) -GHASHED=$(HASHED)
endif
endif

ifeq ($(BLOCK),price_levels)
# A small window and few stocks make the window edges easy to reach and the sweep short.
WINDOW_LOG2 ?= 6
N_SYMBOLS ?= 4
export WINDOW_LOG2 N_SYMBOLS
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/price_levels.sv
COCOTB_TOPLEVEL = price_levels
COCOTB_TEST_MODULES = test_price_levels
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Pprice_levels.WINDOW_LOG2=$(WINDOW_LOG2) -Pprice_levels.N_SYMBOLS=$(N_SYMBOLS)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GWINDOW_LOG2=$(WINDOW_LOG2) -GN_SYMBOLS=$(N_SYMBOLS)
endif
endif

ifeq ($(BLOCK),order_book)
# The whole book: order_table, price_levels and the controller. Small sizes keep the
# sweeps short and make table collisions and window edges common.
SETS_LOG2 ?= 4
WINDOW_LOG2 ?= 6
N_SYMBOLS ?= 4
WAYS ?= 2
HASHED ?= 0
export SETS_LOG2 WINDOW_LOG2 N_SYMBOLS WAYS HASHED
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/order_table.sv $(REPO)/rtl/price_levels.sv $(REPO)/rtl/order_book_tob.sv
COCOTB_TOPLEVEL = order_book_tob
COCOTB_TEST_MODULES = test_order_book
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Porder_book_tob.SETS_LOG2=$(SETS_LOG2) -Porder_book_tob.WINDOW_LOG2=$(WINDOW_LOG2) -Porder_book_tob.N_SYMBOLS=$(N_SYMBOLS) -Porder_book_tob.WAYS=$(WAYS) -Porder_book_tob.HASHED=$(HASHED)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GSETS_LOG2=$(SETS_LOG2) -GWINDOW_LOG2=$(WINDOW_LOG2) -GN_SYMBOLS=$(N_SYMBOLS) -GWAYS=$(WAYS) -GHASHED=$(HASHED)
endif
endif

ifeq ($(BLOCK),top)
# The whole path, with the real deframer and filter. FILTER=<repo>/tb/stubs/symbol_filter.sv
# runs the path with the filter stand-in instead of rtl/symbol_filter.sv.
DFR    ?= $(REPO)/rtl/common/byte_realign.sv $(REPO)/rtl/moldudp64_deframer.sv
FILTER ?= $(REPO)/rtl/symbol_filter.sv
SETS_LOG2 ?= 4
WINDOW_LOG2 ?= 6
N_SYMBOLS ?= 4
WAYS ?= 2
HASHED ?= 0
export SETS_LOG2 WINDOW_LOG2 N_SYMBOLS WAYS HASHED
VERILOG_SOURCES = $(PKG) $(DFR) $(REPO)/rtl/itch_parser.sv $(FILTER) $(REPO)/rtl/order_table.sv $(REPO)/rtl/price_levels.sv $(REPO)/rtl/order_book_tob.sv $(REPO)/rtl/feed_handler_top.sv
COCOTB_TOPLEVEL = feed_handler_top
COCOTB_TEST_MODULES = test_top
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Pfeed_handler_top.SETS_LOG2=$(SETS_LOG2) -Pfeed_handler_top.WINDOW_LOG2=$(WINDOW_LOG2) -Pfeed_handler_top.N_SYMBOLS=$(N_SYMBOLS) -Pfeed_handler_top.WAYS=$(WAYS) -Pfeed_handler_top.HASHED=$(HASHED)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GSETS_LOG2=$(SETS_LOG2) -GWINDOW_LOG2=$(WINDOW_LOG2) -GN_SYMBOLS=$(N_SYMBOLS) -GWAYS=$(WAYS) -GHASHED=$(HASHED)
endif
endif

ifeq ($(BLOCK),replay)
# Real data (data/replay, made by scripts/make_replay_slice.py) through the whole path, compared
# with model/golden_book.py. Sizes are the real ones; N_SYMBOLS must equal the number of stocks
# in data/replay/watch.json. REPLAY_DIR, REPLAY_LIMIT (messages) and STALL=1 (random
# back-pressure on m_bbo) are read by the test. Use SIM=verilator: the run is long.
SETS_LOG2 ?= 11
WINDOW_LOG2 ?= 10
N_SYMBOLS ?= 3
WAYS ?= 16
HASHED ?= 1
export SETS_LOG2 WINDOW_LOG2 N_SYMBOLS WAYS HASHED
VERILOG_SOURCES = $(PKG) $(REPO)/rtl/common/byte_realign.sv $(REPO)/rtl/moldudp64_deframer.sv $(REPO)/rtl/itch_parser.sv $(REPO)/rtl/symbol_filter.sv $(REPO)/rtl/order_table.sv $(REPO)/rtl/price_levels.sv $(REPO)/rtl/order_book_tob.sv $(REPO)/rtl/feed_handler_top.sv
COCOTB_TOPLEVEL = feed_handler_top
COCOTB_TEST_MODULES = test_replay
ifeq ($(SIM),icarus)
COMPILE_ARGS += -Pfeed_handler_top.SETS_LOG2=$(SETS_LOG2) -Pfeed_handler_top.WINDOW_LOG2=$(WINDOW_LOG2) -Pfeed_handler_top.N_SYMBOLS=$(N_SYMBOLS) -Pfeed_handler_top.WAYS=$(WAYS) -Pfeed_handler_top.HASHED=$(HASHED)
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += -GSETS_LOG2=$(SETS_LOG2) -GWINDOW_LOG2=$(WINDOW_LOG2) -GN_SYMBOLS=$(N_SYMBOLS) -GWAYS=$(WAYS) -GHASHED=$(HASHED)
endif
endif

export PYTHONPATH := $(REPO):$(CURDIR)

# One build directory per block and simulator, so they do not overwrite each other.
SIM_BUILD ?= sim_build_$(BLOCK)_$(SIM)

ifeq ($(SIM),icarus)
COMPILE_ARGS += -g2012
endif
ifeq ($(SIM),verilator)
EXTRA_ARGS += --timing -Wno-fatal
endif

include $(shell cocotb-config --makefiles)/Makefile.sim
