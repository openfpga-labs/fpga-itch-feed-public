# Top-level targets. Run from the repository root with your Python virtual
# environment activated (cocotb installed: pip install -r requirements.txt).
#   make lint      Verilator lint of the RTL (must print no warnings)
#   make sim       cocotb tests with Icarus (SEED=<n> reproduces a random run)
#   make sim-verilator   the same tests with Verilator (much faster)
#   make formal    SymbiYosys proofs of itch_parser (needs yosys, sby, sv2v)
#   make pytest    plain-Python tests of the model (reader and golden book)
#   make test      lint + sim + pytest
#   make sim-realign     self-checking byte_realign testbench (Verilator)
#   make sim-deframer    self-checking moldudp64_deframer testbench (Verilator)
#   make fast-driver PROFILE=fit|full   build the Verilator C++ driver of system_top (scripts/sys_replay.py runs it)
#   make replay    real NASDAQ data (data/replay, see scripts/make_replay_slice.py) through the RTL
#   make clean     remove simulation and formal build output
PKG := rtl/pkg/itch_pkg.sv
RTL := $(PKG) rtl/itch_parser.sv
SYS := $(PKG) rtl/common/byte_realign.sv rtl/eth_ip_udp_rx.sv rtl/cfg_regs.sv rtl/moldudp64_deframer.sv rtl/deframer_tap.sv rtl/day_clear.sv rtl/itch_parser.sv rtl/symbol_directory.sv rtl/symbol_filter.sv rtl/symbol_lookup.sv rtl/order_table.sv rtl/price_levels.sv rtl/order_book_tob.sv rtl/bbo_udp_tx.sv rtl/system_top.sv

.PHONY: test lint sim sim-verilator sim-realign sim-deframer pytest replay formal clean fast-driver

test: lint sim sim-realign sim-deframer pytest

lint:
	verilator --lint-only -Wall --top-module itch_parser $(RTL)
	verilator --lint-only -Wall --top-module symbol_filter $(PKG) rtl/symbol_filter.sv
	verilator --lint-only -Wall --top-module symbol_filter -GN_SYMBOLS=1 $(PKG) rtl/symbol_filter.sv
	verilator --lint-only -Wall --top-module symbol_lookup $(PKG) rtl/symbol_lookup.sv
	verilator --lint-only -Wall --top-module symbol_directory $(PKG) rtl/symbol_directory.sv
	verilator --lint-only -Wall --top-module deframer_tap rtl/deframer_tap.sv
	verilator --lint-only -Wall --top-module day_clear rtl/day_clear.sv
	verilator --lint-only -Wall --top-module bbo_udp_tx $(PKG) rtl/bbo_udp_tx.sv
	verilator --lint-only -Wall --top-module eth_ip_udp_rx $(PKG) rtl/common/byte_realign.sv rtl/eth_ip_udp_rx.sv
	verilator --lint-only -Wall --top-module cfg_regs $(PKG) rtl/cfg_regs.sv
	verilator --lint-only -Wall --top-module cfg_regs -GLOCATE_BASE=0 -GN_SYMBOLS=8 $(PKG) rtl/cfg_regs.sv
	verilator --lint-only -Wall --top-module system_top $(SYS)
	verilator --lint-only -Wall --top-module system_top -GFULL=1 -GN_SYMBOLS=64 -GN_WATCH=16 -GSETS_LOG2=11 $(SYS)
	verilator --lint-only -Wall --top-module order_table $(PKG) rtl/order_table.sv
	verilator --lint-only -Wall --top-module price_levels $(PKG) rtl/price_levels.sv
	verilator --lint-only -Wall --top-module price_levels -GN_SYMBOLS=4 -GWINDOW_LOG2=6 $(PKG) rtl/price_levels.sv
	verilator --lint-only -Wall --top-module order_book_tob $(PKG) rtl/order_table.sv rtl/price_levels.sv rtl/order_book_tob.sv
	verilator --lint-only -Wall --top-module byte_realign $(PKG) rtl/common/byte_realign.sv
	verilator --lint-only -Wall --top-module moldudp64_deframer $(PKG) rtl/common/byte_realign.sv rtl/moldudp64_deframer.sv
	verilator --lint-only -Wall --top-module feed_handler_top $(PKG) rtl/common/byte_realign.sv rtl/moldudp64_deframer.sv rtl/itch_parser.sv rtl/symbol_filter.sv rtl/order_table.sv rtl/price_levels.sv rtl/order_book_tob.sv rtl/feed_handler_top.sv

sim-realign:
	rm -rf tb/sim_build_realign
	verilator --binary --timing -Wno-fatal -Wno-lint --top-module tb_byte_realign_rand $(PKG) rtl/common/byte_realign.sv tb/tb_byte_realign_rand.sv --Mdir tb/sim_build_realign > /dev/null
	./tb/sim_build_realign/Vtb_byte_realign_rand | tee tb/sim_build_realign/out.log
	@grep -q '^PASS' tb/sim_build_realign/out.log

sim-deframer:
	rm -rf tb/sim_build_deframer
	verilator --binary --timing -Wno-fatal -Wno-lint --top-module tb_moldudp64_deframer $(PKG) rtl/common/byte_realign.sv rtl/moldudp64_deframer.sv tb/tb_moldudp64_deframer.sv --Mdir tb/sim_build_deframer > /dev/null
	./tb/sim_build_deframer/Vtb_moldudp64_deframer | tee tb/sim_build_deframer/out.log
	@grep -q '^PASS' tb/sim_build_deframer/out.log

replay:
	@test -f data/replay/slice.itch || (echo 'no data/replay/slice.itch: run scripts/make_replay_slice.py first'; exit 1)
	python scripts/replay_model.py
	$(MAKE) -C tb SIM=verilator BLOCK=replay

sim:
	$(MAKE) -C tb BLOCK=itch_parser
	$(MAKE) -C tb BLOCK=symbol_filter
	$(MAKE) -C tb BLOCK=symbol_lookup
	$(MAKE) -C tb BLOCK=symbol_directory
	$(MAKE) -C tb BLOCK=deframer_tap
	$(MAKE) -C tb BLOCK=day_clear
	$(MAKE) -C tb BLOCK=bbo_udp_tx
	$(MAKE) -C tb BLOCK=eth_ip_udp_rx
	$(MAKE) -C tb BLOCK=cfg_regs
	$(MAKE) -C tb BLOCK=system_top PROFILE=fit
	$(MAKE) -C tb BLOCK=system_top PROFILE=full_small
	$(MAKE) -C tb BLOCK=order_table
	$(MAKE) -C tb BLOCK=price_levels
	$(MAKE) -C tb BLOCK=order_book
	$(MAKE) -C tb BLOCK=top

sim-verilator:
	$(MAKE) -C tb SIM=verilator BLOCK=itch_parser
	$(MAKE) -C tb SIM=verilator BLOCK=symbol_filter
	$(MAKE) -C tb SIM=verilator BLOCK=symbol_lookup
	$(MAKE) -C tb SIM=verilator BLOCK=symbol_directory
	$(MAKE) -C tb SIM=verilator BLOCK=deframer_tap
	$(MAKE) -C tb SIM=verilator BLOCK=day_clear
	$(MAKE) -C tb SIM=verilator BLOCK=bbo_udp_tx
	$(MAKE) -C tb SIM=verilator BLOCK=eth_ip_udp_rx
	$(MAKE) -C tb SIM=verilator BLOCK=cfg_regs
	$(MAKE) -C tb SIM=verilator BLOCK=system_top PROFILE=fit
	$(MAKE) -C tb SIM=verilator BLOCK=system_top PROFILE=full_small
	$(MAKE) -C tb SIM=verilator BLOCK=order_table
	$(MAKE) -C tb SIM=verilator BLOCK=price_levels
	$(MAKE) -C tb SIM=verilator BLOCK=order_book
	$(MAKE) -C tb SIM=verilator BLOCK=top

pytest:
	PYTHONPATH=$(CURDIR):$(CURDIR)/tb python -m pytest -q tests

formal:
	mkdir -p formal/build
	sv2v -E Assert $(RTL) formal/itch_parser_formal.sv > formal/build/itch_parser_formal.v
	cd formal && sby -f -d build/bmc   itch_parser.sby bmc
	cd formal && sby -f -d build/prove itch_parser.sby prove
	cd formal && sby -f -d build/cover itch_parser.sby cover

clean:
	rm -rf tb/sim_build tb/sim_build_* tb/results.xml tb/__pycache__ tb/common/__pycache__ model/__pycache__ formal/build

# Fast driver: system_top built with Verilator into a C++ program (tb/fast/sys_driver.cpp), no
# cocotb. PROFILE picks config/<PROFILE>.mk. The build folder is per profile and is removed first.
PROFILE ?= fit
fast-driver:
	@$(MAKE) --no-print-directory fast-driver-build PROFILE=$(PROFILE)

fast-driver-build:
	$(eval include config/$(PROFILE).mk)
	rm -rf tb/sim_build_fast_$(PROFILE)
	verilator --cc --exe --build -O3 -CFLAGS -O2 --x-assign fast --x-initial fast -Wno-fatal -Wno-lint -Wno-style \
	  --top-module system_top -GFULL=$(FULL) -GN_SYMBOLS=$(N_SYMBOLS) -GN_WATCH=$(N_WATCH) \
	  -GSETS_LOG2=$(SETS_LOG2) -GWAYS=$(WAYS) -GWINDOW_LOG2=$(WINDOW_LOG2) \
	  $(SYS) tb/fast/sys_driver.cpp --Mdir tb/sim_build_fast_$(PROFILE) -o sys_driver
