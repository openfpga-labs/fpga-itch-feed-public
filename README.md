# fpga-itch-feed

An FPGA feed handler for NASDAQ TotalView-ITCH 5.0, in SystemVerilog: Ethernet/IP/UDP receive,
MoldUDP64 deframing, an ITCH parser, a watchlist filter and a multi-stock order book that outputs
the best bid and offer (BBO) as Ethernet frames. Verified in simulation against a Python golden
model, with the real 30 Jul 2019 NASDAQ sample (282 million messages).

This is a feed handler. It never places orders, and nothing here is a trading system or a
claim about being the fastest anything.

**Status:** v1 (simulation, plus synthesis and timing on a Xilinx 7-series part). Functional
verification is complete and timing at 156.25 MHz is met on an XC7A100T-1 for the fit profile; see
Results. I/O timing to a board is not covered (v2).

## Pipeline

![system_top block diagram](docs/img/pipeline.svg)

64-bit AXI-Stream, 156.25 MHz target, one clock, synchronous reset. Each block has its own
cocotb tests; `rtl/system_top.sv` joins them.

| Block | Does |
|---|---|
| `eth_ip_udp_rx` | Checks the Ethernet MAC, IPv4 header (version, length, fragments, checksum) and UDP port; drops and counts bad frames |
| `moldudp64_deframer` | Checks the MoldUDP64 session and sequence number, drops duplicates, counts gaps, splits the packet into ITCH messages |
| `itch_parser` | Turns 9 ITCH 5.0 message types (S, R, A, F, E, C, X, D, U) into fixed fields (`docs/itch_field_map.md`); other types are counted and dropped |
| `symbol_filter` / `symbol_lookup` | Keeps the messages of watched stocks and gives each its book entry (fit / full profile) |
| `order_book_tob` | `order_table` (hashed, 16 ways, order reference to price, side, shares) and `price_levels` (shares per price, per stock), best bid and ask out |
| `bbo_udp_tx` | Sends each change of the best bid or ask as a 66-byte UDP frame |
| `deframer_tap`, `day_clear` | Watch the message stream; a System Event `O` (start of day) clears the book |
| `symbol_directory` | Fills the watchlist from the stock directory (R) messages |
| `cfg_regs` | Register bus: addresses, watchlist, base prices, enable, 29 counters |

## Two profiles of one design

The same RTL is built in two sizes. The `FULL` parameter picks the stock filter and the table
sizes; `config/fit.mk` and `config/full.mk` hold the settings.

| | fit | full |
|---|---|---|
| Purpose | fits a mid-size FPGA: synthesis, place and route, timing | the whole market, to prove the logic at scale |
| Stock filter | `symbol_filter`: a 4-entry watchlist of tickers | `symbol_lookup`: a RAM indexed by stock locate, 16 watched at a time, the directory fills it |
| Book entries (stocks) | 4 | 9,216 |
| Order table | 2^11 sets x 16 ways = 32,768 orders | 2^18 sets x 16 ways = 4,194,304 orders |
| Price window per stock | 1,024 ticks | 1,024 ticks |
| Verified by | the real-day replay of SPY, AMD and ZION; Vivado on XC7A100T-1 | the real-day replay of every stock (282 million messages) |
| In hardware | yes (this is the profile that is placed and routed) | no: its tables need far more memory than an Artix-7 has (v2 target) |

## Results

Every number below comes from a file in [`results/`](results/). The simulation and Vivado results are
from the same RTL commit, `2c4f508`.

| Result | Value | Source |
|---|---|---|
| Whole market, whole day, full profile, with injected faults and output back-pressure | 282,229,684 messages, 130,970,187 BBO frames, **0 mismatches**, 29 of 29 counters equal | [`system_replay.md`](results/system_replay.md) |
| Fit profile, SPY, AMD and ZION, same conditions | 3,678,341 messages, 1,975,835 BBO frames, **0 mismatches**, 29 of 29 counters equal | [`system_replay.md`](results/system_replay.md) |
| Best bid and ask identical to an exact order book (whole market, full profile model) | 98.97% | [`market_accuracy.md`](results/market_accuracy.md) |
| Cycles per message (book, simulation) | 26 for add, delete, execute (166.4 ns at 156.25 MHz); 51 for replace (326.4 ns); 8 for a message of an unknown order. The book alone | `tb/test_order_book.py`, `make test`; [`vivado_fit.md`](results/vivado_fit.md) |
| Whole pipeline, last input beat to first BBO beat (fit profile, simulation) | add 49 cycles (313.6 ns), execute 48 (307.2 ns), delete 47 (300.8 ns), replace 74 (473.6 ns); one message at a time into an empty pipeline | [`latency_report.md`](results/latency_report.md) |
| Busiest 100 us of the real day against what the book accepts | 3.27 million book messages per second (whole market), 2.03 million (SPY, AMD, ZION); the book accepts 6.01 million add, delete or execute, or 3.06 million replace, per second | [`message_rate.md`](results/message_rate.md) |
| Synthesis, XC7A100T-1, fit profile | Routed: 120 of 135 RAMB36 (88.9%), 6,660 LUT (10.5%), 6,640 flip-flops (5.2%), 3 DSP48E1 | [`vivado_fit.md`](results/vivado_fit.md) |
| Timing at 156.25 MHz | **Met** (Vivado 2022.2, routed, XC7A100T-1, fit profile): setup WNS +0.092 ns, hold WHS +0.065 ns, 0 failing endpoints out of 21,495. The I/O ports are unconstrained, so this is the logic inside the design | [`vivado_fit.md`](results/vivado_fit.md) |

"Equal to the golden model" means the RTL implements the rules in
[`docs/design_order_book.md`](docs/design_order_book.md). The 98.97% line measures how close
those rules are to the real book (limits: a 1,024-tick price window and a finite order table).
Nanoseconds are cycles x 6.4 ns, quoted because Vivado confirmed timing at 6.4 ns.

### One message in the waveform

![waveform of one add order through system_top](docs/img/waveform.svg)

One add order for SPY sent into an idle pipeline (fit profile). The valid signals show it moving
from block to block; the BBO frame starts 49 cycles after the last beat of the input frame, the
same number as in `latency_report.md`. The figure is drawn from the simulation dump of
`test_one_add_into_an_idle_pipeline` in `tb/test_system_top.py`, which also checks the 49 cycles:

```bash
make -C tb BLOCK=system_top PROFILE=fit WAVES=1 FST=-vcd COCOTB_TEST_FILTER=test_one_add_into_an_idle_pipeline
python scripts/wave_svg.py tb/sim_build_system_top_fit_icarus/system_top.fst docs/img/waveform.svg
```

Without `FST=-vcd` the dump is FST, which a waveform viewer (Surfer, GTKWave) opens directly.

## How it is verified

- **A golden model.** `model/golden_book.py` implements the book rules of
  `docs/design_order_book.md` in Python. The RTL must give the same BBO frames and the same
  counters, message for message.
- **Block tests.** 134 cocotb tests across 15 test files (`tb/test_*.py`): directed cases, random
  streams against the model or a reference, back-pressure, faults and counter checks. Two more
  self-checking benches for `byte_realign` and the deframer, and 11 Python tests of the model.
  `make test` runs the block and system tests under Icarus; `make sim-verilator` under Verilator.
- **Formal proofs of the parser.** SymbiYosys proves the properties in
  `formal/itch_parser_formal.sv` (bounded check, unbounded proof with PDR, and cover); `make formal`.
- **Mutation checks.** `scripts/mutate_table.py` and `scripts/mutate_book.py` break the order
  table and the book controller one way at a time and require a test to fail; for the order table
  19 of 19 mutants are caught (`results/real_data_replay.md`).
- **Real data.** The 30 Jul 2019 NASDAQ day is turned into Ethernet frames, with injected faults
  (loss, duplicates, bad MAC, port, checksum, length) and output back-pressure, and replayed
  through `system_top` by a Verilator C++ driver (`tb/fast/sys_driver.cpp`); every output frame and
  every counter is compared with the model (`results/system_replay.md`).
- **Lint.** `make lint`: Verilator `-Wall` on every block and on both profiles, with no warnings.

## Quick start

Tools: Python 3.12 (`pip install -r requirements.txt`), Verilator, Icarus Verilog. For the formal
proofs also yosys, sby, z3 and sv2v (`brew install yosys sby z3 sv2v` on macOS).

```bash
make lint            # Verilator lint, must print nothing
make test            # lint + cocotb tests (Icarus) + self-checking benches + Python model tests
make sim-verilator   # the cocotb tests with Verilator, much faster
make formal          # SymbiYosys proofs of the parser
```

Replay of real data (the sample file is public, 3.66 GB; the first 200 MB are enough to start):

```bash
scripts/get_sample_data.sh
make fast-driver PROFILE=fit
python scripts/sys_replay.py --help
```

Vivado (Windows or Linux): [`docs/vivado_windows.md`](docs/vivado_windows.md).

## Documents

- [`docs/architecture.md`](docs/architecture.md): concepts, protocols, pipeline, conventions, verification plan
- [`docs/interface_spec.md`](docs/interface_spec.md): ports and types
- [`docs/itch_field_map.md`](docs/itch_field_map.md): every ITCH field offset, checked against the NASDAQ specification
- [`docs/design_order_book.md`](docs/design_order_book.md): order table, price levels, controller rules
- [`docs/design_frontend.md`](docs/design_frontend.md): Ethernet front end, profiles, system top
- [`CONTRIBUTING.md`](CONTRIBUTING.md): branches, commits, conventions

## Not in v1

Order entry (OUCH over TCP), pre-trade risk, strategy, MoldUDP64 retransmission requests, UDP
checksum verification on receive (cut-through, a stated limit), hardware measurements. Hardware
on a real board is the next step after v1.

## Known limits

- **Price window.** Each stock's book covers 1,024 ticks around a base price set at the start;
  orders outside it are counted (`outside`) and left out of the book.
- **Sub-tick prices** are booked at the tick below, so such a BBO price is rounded down.
- **The order table can fill up.** Orders that do not fit are counted (`table_full`) and missing
  from the book; the whole-day full-profile run has 142.
- **One message at a time in the book.** In bursts the parser is held back (back-pressure); no
  message is dropped silently. `results/message_rate.md` compares the busiest moments of the real
  day with what the book accepts.
- **A Replace for an unknown order** is not tracked, since its side is unknown.
- **No retransmission.** Gaps in the MoldUDP64 sequence are counted, not recovered.
- **The UDP checksum is not checked** on receive (the IPv4 header checksum is).
- **Timing covers the logic inside the design.** The ports are unconstrained, so I/O timing to a
  real board is not covered.

The full list, with the reasons, is in `docs/design_order_book.md` section 11 and
`docs/design_frontend.md`.

## Data and licence

Copyright 2026 Sanyam Aggarwal, Sambhav Mehta and Manan Garg. Licensed under the Apache License,
Version 2.0: see [`LICENSE`](LICENSE).

The NASDAQ sample file is downloaded from NASDAQ and is not part of this repository or of the
licence; NASDAQ's own terms apply to it.
