# Latency of the whole pipeline (simulation)

Cycles from an Ethernet frame with one ITCH message to the first beat of the BBO frame, measured
on `system_top`, fit profile, one message at a time into an empty pipeline. Run on 2026-12-16,
Verilator 5.052, RTL commit `2c4f508`, the commit of the Vivado result (timing met at 156.25 MHz,
`vivado_fit.md`).

```
make fast-driver PROFILE=fit
python scripts/latency_report.py --gap 3000 --rounds 8 --out results/latency_report.md
```

Each probe is one MoldUDP64 packet with one message in one frame (SPY, 8 rounds of 9 messages: add
a best bid, add a best ask, add at the best bid, execute, replace, cancel, three deletes). 3,000
idle cycles follow every frame, so nothing else is in the pipeline. The driver checks the output
frames against the golden model too (64 of 64 equal). `tb/fast/sys_driver.cpp --trace` logs the
cycle of the first and the last accepted input beat and of the first output beat.

Only probes that change the best bid or ask are listed, because only those produce a frame (the
cancel probe changes neither side's best). Nanoseconds are cycles x 6.4 ns.

| Message | Probes | Last input beat to first output beat (cycles) | ns | First input beat to first output beat (cycles) | ns |
|---|---|---|---|---|---|
| A new best bid | 8 | 49 to 49 | 313.6 to 313.6 | 62 to 62 | 396.8 to 396.8 |
| A new best ask | 8 | 49 to 49 | 313.6 to 313.6 | 62 to 62 | 396.8 to 396.8 |
| A at the best bid | 8 | 49 to 49 | 313.6 to 313.6 | 62 to 62 | 396.8 to 396.8 |
| E execute | 8 | 48 to 48 | 307.2 to 307.2 | 60 to 60 | 384.0 to 384.0 |
| U replace | 8 | 74 to 74 | 473.6 to 473.6 | 87 to 87 | 556.8 to 556.8 |
| D delete best bid | 8 | 47 to 47 | 300.8 to 300.8 | 58 to 58 | 371.2 to 371.2 |
| D delete (bid gone) | 8 | 47 to 47 | 300.8 to 300.8 | 58 to 58 | 371.2 to 371.2 |
| D delete (ask gone) | 8 | 47 to 47 | 300.8 to 300.8 | 58 to 58 | 371.2 to 371.2 |
| all | 64 | 47 to 74 (median 48) | | 58 to 87 | |

- **Last input beat to first output beat** is the processing latency of the design. The deframer
  stores a whole packet before it releases a message, so receiving the frame is not part of it.
- **First input beat to first output beat** adds the time to receive the frame: 11 to 13 beats for these
  frames (8 bytes per beat, 10 Gb/s at 156.25 MHz).
- Every probe of one type gave the same number: the latency is deterministic when the pipeline is
  empty. The first run with a short gap showed larger numbers for the first messages: the order
  book sweeps its RAMs for about 2,048 cycles after reset, and a frame that arrives during the
  sweep waits. Not a steady-state number.
- The book alone is 26 cycles for an add, delete or execute and 51 for a replace
  (`vivado_fit.md`, `tb/test_order_book.py`). The rest, 21 to 23 cycles, is the other blocks
  (Ethernet receiver, deframer, parser, filter) and the BBO transmitter's first beat. This is a
  difference of two measurements, not a per-block probe.
- Full-profile numbers are not measured here. This is the fit profile, the one implemented in
  Vivado.
- Under load the latency is larger: the book takes one message at a time, so a message waits for
  the ones before it. See `message_rate.md`.
