# Architecture and conventions

Concepts, protocols, the pipeline and the verification plan of fpga-itch-feed. For measured
results see [`results/`](../results/); for the block ports see
[`interface_spec.md`](interface_spec.md) and the `design_*.md` files.

---

## 1. What this is

**One line:** a streaming-protocol processor with a stateful lookup engine, in SystemVerilog, verified against a Python reference model. The parser takes one beat per cycle; the order book needs several cycles per message and back-pressures the parser, and we report the cycle counts. NASDAQ ITCH 5.0 over MoldUDP64 is the test case.

**In plain words:** an exchange broadcasts every change to its order book as a stream of small binary messages. Our hardware listens to that stream, rebuilds the order book, and reports the best bid and best ask. It never places orders and never matches anything. The exchange does the matching; we keep a faithful copy of the book.

| | v1 | v2 |
|---|---|---|
| Where | Simulation (Verilator / Icarus + cocotb), plus implementation reports on a Xilinx XC7A100T-1; no hardware | A real FPGA board |
| Scope | Ethernet/IP/UDP receive and bbo frame transmit, deframer, parser, symbol filter and directory, top-of-book order book, runtime config, verification flow (including formal proofs of the parser), synthesis report for the fit profile (section 4.1) | 10G MAC + IP/UDP receive, A/B arbitration, formal proofs of the other blocks, hardware timestamps, measured wire-to-BBO latency |
| Output | Results tables, latency in cycles, a whole-market replay, timing and utilisation from Vivado for the fit profile | Measured latency on hardware |

Out of scope for both: order entry (OUCH / TCP), pre-trade risk, strategy logic.

Also out of scope for v1: sending MoldUDP64 retransmission (Request) packets when a gap is detected. v1 counts gaps and carries on; it does not recover the missing messages.

**Why this is worth doing:** the same pattern (parse a framed stream, keep per-key state, count every drop, fixed cycles per message) appears in SmartNICs, telecom, network monitoring, database acceleration and radar chains. The finance protocol is only the test case.

---

## 2. Concepts in plain terms

### 2.1 The order book

A **limit order** says "buy (or sell) N shares at this price or better". Orders that cannot trade yet wait in the book.

```
SELL side (asks)           BUY side (bids)
$10.03   200
$10.02   500
$10.01   300  <- best ask  $10.00   400  <- best bid
                           $9.99    600
                           $9.98    250
```

- **Best bid / best ask** = the top of the book (BBO). The gap between them is the **spread**.
- **Rule:** a buy order trades against the sell side if its price is at or above the best ask. Otherwise it waits on the buy side.

| Incoming order | What happens |
|---|---|
| Buy limit 100 @ $9.99 | Below the best ask, so no trade. It joins the buy side: $9.99 goes from 600 to 700 |
| Buy limit 100 @ $10.01 | At the best ask, so it trades. Sell side $10.01 goes from 300 to 200. The order never rests in the book |
| Buy market 500 | Takes 300 @ $10.01, then 200 @ $10.02. The $10.01 level disappears and the best ask moves to $10.02 |
| Buy limit 1000 @ $10.02 | Takes 300 @ $10.01 and 500 @ $10.02. The remaining 200 rests as a new best bid at $10.02 |

Numbers disappear from the **opposite** side when an order trades. They are added to **your own** side when an order waits. A sell order is the mirror image.

### 2.2 What the feed sends

ITCH does not send the incoming order. It sends the **effects** on resting orders:

| Message | Meaning |
|---|---|
| `A` / `F` Add | A new order is now resting in the book |
| `E` / `C` Executed | A resting order was hit (shares removed) |
| `X` Cancel | The owner removed part of a resting order |
| `D` Delete | The owner removed the whole order |
| `U` Replace | The owner replaced an order (new reference, price, shares) |

`E`, `X`, `D` and `U` carry only an **order reference**, not price or side. So our hardware keeps two tables:

| Table | Key to value | Why |
|---|---|---|
| Order table | order ref to side, price, shares | Look up which order a message refers to |
| Price levels | (side, price) to total shares | This is the book itself |

Worked stream (what our hardware does):

| # | Message | Order table | Price levels | Best bid / ask |
|---|---|---|---|---|
| 1 | Add #1, SELL 300 @ 10.01 | #1 = S, 10.01, 300 | S 10.01 = 300 | none / 10.01 |
| 2 | Add #2, BUY 400 @ 10.00 | + #2 = B, 10.00, 400 | B 10.00 = 400 | 10.00 / 10.01 |
| 3 | Add #3, BUY 100 @ 9.99 | + #3 = B, 9.99, 100 | B 9.99 = 100 | 10.00 / 10.01 |
| 4 | Executed #1, 100 shares | #1 shares 300 to 200 | S 10.01 = 200 | 10.00 / 10.01 |
| 5 | Cancel #3, 40 shares | #3 shares 100 to 60 | B 9.99 = 60 | 10.00 / 10.01 |
| 6 | Delete #2 | #2 removed | B 10.00 removed | 9.99 / 10.01 |

In step 6 the best bid moves down because the top level emptied. Finding the next best level in a fixed number of cycles is the hardest part of the order book block.

### 2.3 UDP and TCP

| | UDP | TCP |
|---|---|---|
| Behaviour | Fire and forget | Connection, acknowledgements, resends |
| Loss | Not resent | Detected and resent |
| One sender to many receivers | Yes (multicast) | No |

- **Market data (exchange to us) is UDP multicast.** Everyone must see every change at the same moment, which only multicast does. Loss is handled by sequence numbers plus two identical feeds (A and B), and by a retransmission or snapshot service.
- **Orders (us to exchange) are TCP.** One private, reliable conversation. We do not build this.

### 2.4 Latency terms

- **Wire-to-BBO:** from the first bit of a packet at the port to the updated best bid/ask. Without a MAC and a board, v1 measures the part inside the design: cycles from the input frame to the BBO frame (`results/latency_report.md`).
- **Latency = cycles x clock period.** At 156.25 MHz a cycle is 6.4 ns. Simulation gives cycles. Only Vivado timing results plus hardware measurement turn that into honest nanoseconds.
- **Serialisation delay at 10G:** 8 bytes take 6.4 ns, a 64-byte frame 51.2 ns, a 1500-byte frame 1.2 us. This is why cut-through processing matters.

### 2.5 What this project is and is not

- It is a feed handler: it turns a market-data feed into a best bid and ask. It places no orders.
- The results are cycles in simulation and timing from Vivado, not measurements on hardware.
  They are not comparable with published end-to-end or network-only benchmarks.
- The aim is an open, reproducible design with every number traceable to a file in `results/`.

---

## 3. Protocols

### 3.1 MoldUDP64 (framing, sequence numbers)

| Offset | Size | Field |
|---|---|---|
| 0 | 10 | Session |
| 10 | 8 | Sequence number of the first message |
| 18 | 2 | Message count (0 = heartbeat, 0xFFFF = end of session) |
| 20 | n | Message blocks: `[2-byte length][message bytes]` x count |

All numbers in the MoldUDP64 header and in the 2-byte lengths are big-endian. The length does not include its own 2 bytes, and a message may be zero bytes long.

Receive rules (the deframer implements exactly these; `expected_seq` is the next sequence number we want):

| Case | Rule |
|---|---|
| Session id | Latched from the first packet after reset. A packet with a different session id is dropped and `session_err_count` is incremented |
| Message count 0 (heartbeat) | Carries the next expected sequence number. Compare it with `expected_seq` for gap detection. Nothing is sent downstream |
| Message count `0xFFFF` (end of session) | Never a message count. Treated like a heartbeat for the sequence check; there are no message blocks |
| Packet seq greater than `expected_seq` | Gap: count it and accept the packet. `expected_seq` moves to the packet's seq, so the same gap is not counted twice |
| Packet seq equal to `expected_seq` | Normal: every message is forwarded |
| Packet seq less than `expected_seq` | Stale messages are dropped and counted in `dup_count`. Message `i` of the packet has sequence number `seq + i`; it is stale if `seq + i < expected_seq`. This includes partial overlap: the stale messages are dropped and the new ones are kept |
| After a packet | `expected_seq` becomes the larger of `expected_seq` and `seq + count` |
| Zero-length message | Legal. It consumes a sequence number and its 2-byte length, and nothing is forwarded |

A heartbeat or end-of-session packet with a seq greater than `expected_seq` is a gap, with the same handling as above; with a seq at or below `expected_seq` it changes nothing. Recovery by retransmission request is out of scope for v1.

### 3.2 ITCH 5.0 field map (messages in scope)

All messages start with the same 11-byte header: type (1), stock locate (2), tracking number (2), timestamp (6, ns since midnight).

| Type | Len | Fields after the header (offset: size) |
|---|---|---|
| `S` System event | 12 | 11: event code (1) |
| `R` Stock directory | 39 | 11: stock symbol (8), more fields (locate to symbol map) |
| `A` Add order | 36 | 11: order ref (8), 19: side (1), 20: shares (4), 24: stock (8), 32: price (4) |
| `F` Add order + MPID | 40 | as `A`, plus 36: attribution (4) |
| `E` Executed | 31 | 11: order ref (8), 19: executed shares (4), 23: match no. (8) |
| `C` Executed with price | 36 | 11: order ref (8), 19: executed shares (4), 23: match no. (8), 31: printable (1), 32: exec price (4) |
| `X` Cancel | 23 | 11: order ref (8), 19: cancelled shares (4) |
| `D` Delete | 19 | 11: order ref (8) |
| `U` Replace | 35 | 11: original ref (8), 19: new ref (8), 27: shares (4), 31: price (4) |

This table is a summary. `docs/itch_field_map.md` (checked against the NASDAQ TotalView-ITCH 5.0 specification) and `model/itch_messages.py` are the source of truth.

## 4. Full pipeline and what is built here

```
 RECEIVE (market data)
 SFP+ ──> [1] Transceiver + PCS ──> [2] MAC ──> [3] IP/UDP ──> [4] A/B arbiter
                                                                    │
      [7] Order book <── [6] ITCH parser <── [5] MoldUDP64 deframer <┘
           │
           └──> BBO out (and to a host CPU over PCIe in a full system)
```

| # | Stage | What it does | v1 | v2 |
|---|---|---|---|---|
| 1 | Transceiver + PCS | Bits to words, 64b/66b | | Vendor IP |
| 2 | MAC | Frame detection, FCS | | Vendor or open-source core (not written by us) |
| 3 | IP/UDP | Header decode, multicast filter | Ours (simulation, fed with generated frames) | Ours |
| 4 | A/B arbitration | First copy wins, drop the duplicate | | Ours |
| 5 | MoldUDP64 deframer | Strip header, split messages, byte re-alignment | Ours | Ours |
| 6 | ITCH parser | Decode type and fields | Ours | Ours |
| 7 | Order book | Order table, price levels, best bid/ask | Ours | Ours |

A MAC IP only delivers raw Ethernet frames. Everything from stage 3 onwards is ours. In v1 the block tests feed MoldUDP64 payloads straight into stage 5; the system test feeds complete Ethernet frames into stage 3 and reads Ethernet frames back, with no MAC (the frames are what a MAC would deliver). Stages after the book (risk, order encoding, TCP, transmit) are out of scope.

### 4.1 Profiles (one codebase, two configurations)

| | Fit | Full |
|---|---|---|
| Purpose | Implemented in Vivado for timing and utilisation | Whole-market simulation |
| Stocks | 4 book entries (the replay watches SPY, AMD, ZION) | All stocks in the file (9,216 book entries) |
| Order table | Sized to fit XC7A100T-1 | 2^18 sets of 16 ways |
| Symbol filter | Parallel compare | Lookup RAM |
| Evidence | Post-route Vivado report | Bit-exact replay of the whole day |
| Buildable on a free part | Yes | No (the table alone is about 490 Mbit) |

Both profiles are parameter sets of the same RTL; there are no two branches. The full profile is the target of v2 on larger hardware.

---|---|
| Cut-through | Start acting on the first bytes, never buffer a whole packet |
| Parallel field decode | Extract fields at fixed offsets as the bytes arrive |
| Single clock domain | Avoid synchroniser latency on the hot path |
| Deterministic latency | Same cycle count every time, no stalls on the hot path |
| Pipeline only where needed | Each register adds a cycle, so balance Fmax against cycle count |

---

## 5. Architecture and SystemVerilog data flow

```
                    64-bit AXI-Stream @ 156.25 MHz  (= 10 Gb/s)
           ┌──────────────────────┐   ┌──────────────┐   ┌───────────────────┐
UDP payload│ moldudp64_deframer   │──>│ itch_parser  │──>│ order_book_tob    │──> BBO update
(MoldUDP64)│ strip header, split  │   │ decode fields│   │ order table +     │    {bid, ask}
──────────>│ msgs, re-align bytes │   │ -> struct    │   │ price levels      │
           └──────────┬───────────┘   └──────────────┘   └───────────────────┘
                      │ seq gap / dup counters
                      ▼
                 stats / status
```

Between stages: skid buffers (`axis_skid_buffer`) for timing and back-pressure. `feed_handler_top` wires everything and exposes all counters plus a free-running `cycle_count[63:0]` for latency measurement in simulation.

### 5.1 Shared conventions

| Item | Rule |
|---|---|
| Language | SystemVerilog-2017, synthesizable subset only in `rtl/` |
| Clock / reset | Single `clk` (156.25 MHz target), synchronous active-high `rst` |
| Streams | AXI-Stream: `tdata[63:0]`, `tkeep[7:0]`, `tvalid`, `tready`, `tlast` |
| Byte order | ITCH and MoldUDP64 are big-endian; byte 0 of a message sits in `tdata[7:0]` of the first beat |
| Naming | `snake_case`; ports `s_axis_*` (input), `m_axis_*` (output); `_q` registered, `_d` next-state |
| Parameters | Widths and depths from `itch_pkg.sv`, never hard-coded |
| Prices | 32-bit unsigned, 4 implied decimals (price x 10,000) |
| Counters | Every block exposes drop and error counters (32-bit, saturating) |

### 5.2 `itch_pkg.sv` (shared types)

[`rtl/pkg/itch_pkg.sv`](../rtl/pkg/itch_pkg.sv) is the source of truth; this section only summarises it. The package has no ports and no logic.

| Item | Names |
|---|---|
| Widths in bits | `LOCATE_W` 16, `TS_W` 48, `ORDER_REF_W` 64, `SHARE_W` 32, `PRICE_W` 32, `AXIS_DATA_W` 64, `AXIS_KEEP_W` = `AXIS_DATA_W / 8` |
| Message lengths in bytes | `LEN_SYS_EVENT` 12, `LEN_STOCK_DIR` 39, `LEN_ORDER_ADD` 36, `LEN_ADD_MPID` 40, `LEN_EXEC` 31, `LEN_EXEC_PX` 36, `LEN_CANCEL` 23, `LEN_DELETE` 19, `LEN_REPLACE` 35 |
| Maximums | `MAX_MSG_LEN` 40, `MAX_BEATS` = ceil(`MAX_MSG_LEN` / `AXIS_KEEP_W`) = 5 |
| `msg_type_e` | 8-bit enum of the ASCII type bytes: `MSG_SYS_EVENT` (S), `MSG_STOCK_DIR` (R), `MSG_ORDER_ADD` (A), `MSG_ADD_MPID` (F), `MSG_EXEC` (E), `MSG_EXEC_PX` (C), `MSG_CANCEL` (X), `MSG_DELETE` (D), `MSG_REPLACE` (U) |
| `side_e` | 1-bit enum: `SIDE_SELL` 0, `SIDE_BUY` 1 (the wire carries ASCII `B` / `S`; the parser converts) |
| `itch_msg_t` | Packed struct, 265 bits: `msg_type`, `stock_locate`, `timestamp`, `order_ref`, `new_order_ref` (U only), `side`, `shares`, `price`. Layout and per-type validity in [`interface_spec.md`](interface_spec.md) |
| `bbo_t` | Packed struct, 146 bits: `stock_locate`, `bid_px`, `bid_qty`, `ask_px`, `ask_qty`, `bid_valid`, `ask_valid` |
| `msg_len(t)` | Function: type byte to expected length, 0 for an unsupported type |

`itch_msg_t` does not carry the execution price of a C message (the book uses the order's stored price) and does not carry the stock symbol (the filter works on the stock locate).

### 5.3 `moldudp64_deframer.sv`

Takes one UDP payload per AXI-Stream packet, strips the 20-byte header, splits the message blocks and outputs **one ITCH message per packet, re-aligned so byte 0 is in lane 0**.

| Port | Dir | Description |
|---|---|---|
| `s_axis_*` | in | MoldUDP64 packet |
| `m_axis_*` | out | One ITCH message per packet, `tkeep` marks valid bytes on the last beat |
| `expected_seq[63:0]` | out | Next expected sequence number |
| `gap_count`, `dup_count`, `err_count`, `session_err_count` | out | Counters. `dup_count` counts stale messages dropped; `session_err_count` counts packets dropped for a session id mismatch |

Design points: messages start at arbitrary byte offsets, so `byte_realign` (8-lane barrel shifter plus carry register) is needed; heartbeats (count = 0) and end-of-session packets (count = `0xFFFF`) forward nothing but are checked against `expected_seq` for gaps; stale messages are dropped (this feeds A/B arbitration in v2); zero-length messages are consumed without forwarding anything. The full receive rules are in section 3.1. Retransmission requests are out of scope for v1.

### 5.4 `itch_parser.sv`

Decodes one ITCH message per AXI-Stream packet into `itch_msg_t`. Ports, behaviour and timing are specified in [`interface_spec.md`](interface_spec.md) section 3.

**Baseline (implemented):** beats before `tlast` are stored in a 5-slot buffer; the `tlast` beat is read live, so the buffer is free for the next message on the next cycle and input never stalls while the downstream is ready. A combinational view lays the message out byte by byte, the decode picks fields at the offsets of `docs/itch_field_map.md` (big-endian), and at `tlast` the type and the length (`8 x stored beats + popcount(tkeep)`) are checked. Good messages are loaded into an output register; unsupported types and wrong lengths are dropped and counted (`unknown_count`, `len_err_count`). Latency from the last accepted beat to a visible message is one cycle.

**Not built:** a cut-through parser that decodes each field in the beat it arrives would save cycles; it is a possible later change.

The parser does not filter by stock: it forwards every supported message. A separate block, `symbol_filter.sv`, sits between the parser and the book and passes only the messages of the stocks on a configured watchlist.

### 5.5 `order_book_tob.sv`

Keeps the book for the stocks on a configured watchlist (one or several) and emits a BBO update when a best bid or ask changes.

| Message | order_table | price_levels |
|---|---|---|
| `A` / `F` | insert | += shares |
| `E` / `C` | shares -= executed (delete if 0) | -= executed |
| `X` | shares -= cancelled | -= cancelled |
| `D` | delete | -= remaining shares |
| `U` | delete old ref, insert new ref (same side, new price and shares) | -= old, += new |

| Structure | v1 size | Notes |
|---|---|---|
| `order_table` | 16K entries: 2^13 sets of 2 ways, the set from the low bits of `order_ref` | `table_full_count` if both ways of a set are taken |
| `price_levels` | Per stock (16 in v1) and side: 1,024 ticks of $0.01 in a fixed window whose start is set per stock (`cfg_base`). Prices between ticks go to the tick below | `outside_count` for prices outside the window |
| Best-price search | Two-level bitmap: a 32-bit summary in flip-flops over bitmap words in RAM, so no 1,024-bit priority encoder | 16 cycles per price-level request, measured in simulation |

The controller handles one message at a time, so back-to-back messages cannot collide on the same order. The cost is time: 26 cycles for an add, delete or execute and 51 for a Replace, measured in simulation, during which the parser is back-pressured. Other cases to handle: table set collisions and a top level that empties. Full rules: `docs/design_order_book.md`.

### 5.6 Simulation versus timing

| | Tells you | Tool | When |
|---|---|---|---|
| Simulation | Is it correct, and how many cycles per message | Verilator / Icarus + cocotb | Every change (`make test`) |
| Synthesis + implementation | Does it close timing at 156.25 MHz, and how much of the device it uses | Vivado, batch (`scripts/synth.tcl`) | Vivado on Windows or Linux, see `docs/vivado_windows.md` |

Simulation cannot close timing. Nanoseconds are quoted only as cycles x 6.4 ns once Vivado confirms timing.

---

## 6. Repository layout

```
fpga-itch-feed/
├── README.md              overview, results, how to run
├── CONTRIBUTING.md        branches, commits, code conventions
├── Makefile               lint / sim / test / formal / fast-driver targets
├── requirements.txt       cocotb, pytest
├── config/                profile files (fit, full, full_small) and the counter map
├── constraints/           system_top.xdc (clock for synthesis)
├── rtl/                   SystemVerilog sources (rtl/pkg: shared types)
├── tb/                    cocotb tests, and tb/fast: the Verilator C++ replay driver
├── formal/                SymbiYosys proofs of the parser
├── model/                 Python golden model, ITCH reader, frame builder
├── scripts/               sample data, replay and measurement scripts, Vivado Tcl
├── docs/                  this file, interface spec, field map, design documents
└── results/               measured results; every number in the README comes from here
```

## 7. Verification

| Level | Where | Passing means |
|---|---|---|
| Block | `tb/test_*.py` (cocotb), one file per block | Each block's outputs and counters equal a Python model or reference, with random gaps, back-pressure and faults |
| Block | `tb/tb_byte_realign_rand.sv`, `tb/tb_moldudp64_deframer.sv` | Self-checking benches for the realigner and the deframer's receive rules |
| Formal | `make formal` | Parser proofs with SymbiYosys: the output equals an independent field-map decode for all inputs, nothing is lost or changed under back-pressure, counters move exactly once per dropped message |
| Mutation | `scripts/mutate_table.py`, `scripts/mutate_book.py` | Every deliberate break of the order table or the book controller fails a test |
| System | `tb/test_system_top.py`, `tb/test_top.py` | Ethernet frames in, BBO frames out, equal to the golden model, in both profiles |
| Real data | `scripts/sys_replay.py` with `tb/fast/sys_driver.cpp` | A whole NASDAQ day with injected faults and back-pressure: zero BBO mismatches, every counter equal (`results/system_replay.md`) |
| Latency | `scripts/latency_report.py` | Cycles from the input frame to the BBO frame, per message type (`results/latency_report.md`) |

The golden book (`model/golden_book.py`) implements the same algorithm as the RTL, including the same window limits, so a mismatch is a real bug and not a model difference.

### 7.1 Running the checks

```bash
make lint            # Verilator lint, must print nothing
make sim             # cocotb tests, Icarus (SEED=<n> reproduces a random run)
make sim-verilator   # same tests, Verilator, about 1000x faster
make test            # lint + sim
make formal          # sv2v + SymbiYosys: bounded proof, unbounded proof, covers
```

Tools: Python 3.12 with `pip install -r requirements.txt`; Verilator; Icarus Verilog; for `make formal` also `yosys`, `sby`, `z3` and `sv2v` (`brew install yosys sby z3 sv2v`).

**How the parser tests work.** `model/itch_messages.py` builds messages from field values and decodes them straight from `docs/itch_field_map.md`; it shares no code with the RTL. `tb/common/parser_harness.py` drives beats with random gaps (and junk on the bus while `tvalid` is low), applies random back-pressure, and checks that `m_msg_valid` and `m_msg` stay stable until accepted. One test also checks that the lengths and enum letters in `itch_pkg.sv` equal the model's. The counter-saturation test forces a register value and is skipped under Verilator.

**How the formal proofs work.** Yosys cannot read our SystemVerilog directly (package imports, `return`), so `sv2v -E Assert` converts the RTL and `formal/itch_parser_formal.sv` to Verilog first. The wrapper drives the parser with free inputs that obey the AXI-Stream rules, and a shadow model collects every message from the accepted beats and computes, with the lengths and byte offsets written out again independently, what the parser must output one cycle after `tlast`. Three tasks run: `bmc` checks the first 20 clock cycles from reset (about 3 minutes, ABC bounded model checker); `prove` is an unbounded proof (ABC PDR, about 40 seconds) that every property holds for all time, including the counter saturation boundary that the bounded run cannot reach; `cover` shows the scenarios below are reachable. The proofs assume a reset at the start and the input rules of `docs/interface_spec.md` section 2 (held beats, full beats before the last, `tkeep` contiguous from lane 0).

Two checks that a proof is not empty: `cover` reaches all 13 scenarios (every message type, an unknown type, a wrong length, back-pressure, back-to-back messages), and nine injected RTL bugs each produce a counterexample (BMC, depth 10). Note: sv2v removes assertions unless run with `-E Assert`; without it the proof passes with nothing checked.

---

## 8. Glossary

| Term | Meaning |
|---|---|
| BBO / top of book | Best bid and best ask |
| Bid / ask / spread | Highest buy price / lowest sell price / the gap between them |
| Cut-through | Processing data before the whole packet has arrived |
| Feed handler | Hardware or software that turns raw market data into a usable book |
| ITCH | NASDAQ's market data message protocol |
| MoldUDP64 | NASDAQ's UDP framing that adds sequence numbers |
| OUCH / SoupBinTCP | NASDAQ's order entry protocol and its TCP session layer (not built here) |
| A/B feeds | Two identical copies of a feed on separate network paths |
| Wire-to-BBO | First bit of a packet at the port to an updated best bid/ask |
| Golden model | Reference implementation in Python that the RTL is checked against |
| AXI-Stream | Streaming handshake with `tvalid`, `tready`, `tlast`, `tkeep` |
| Skid buffer | One-entry register slice that decouples stages for timing and back-pressure |
