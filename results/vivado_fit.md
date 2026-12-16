# Vivado result: fit profile on XC7A100T-1

Timing is met at 156.25 MHz (6.4 ns) after place and route. Every number below comes from the
report files in this folder.

| | |
|---|---|
| Tool | Vivado v2022.2 (win64), Windows |
| Part | `xc7a100tcsg324-1` (speed grade -1, free-edition part) |
| Top | `system_top`, out of context (no I/O constraints) |
| Profile | fit: `FULL=0 N_SYMBOLS=4 N_WATCH=4 SETS_LOG2=11 WAYS=16 WINDOW_LOG2=10` (`config/fit.mk`) |
| Clock | one clock `clk`, period 6.400 ns, 156.25 MHz (`results/vivado_clocks.txt`) |
| RTL | commit `2c4f508` (branch `fix/cfg-regs-sim-speed`) |
| Design state | Routed |
| Run | 2026-12-16 |

## Timing

From `vivado_timing_summary.txt` ("Design Timing Summary"):

| Check | Worst slack | Total negative slack | Failing / total endpoints |
|---|---|---|---|
| Setup (WNS, TNS) | +0.092 ns | 0.000 ns | 0 / 21,495 |
| Hold (WHS, THS) | +0.065 ns | 0.000 ns | 0 / 21,495 |
| Pulse width (WPWS, TPWS) | +1.950 ns | 0.000 ns | 0 / 7,443 |

"All user specified timing constraints are met." is in the report.

Worst setup path (`vivado_worst_path.txt`): `u_dfr/cmd_len_q[8]` to the clock enable of
`u_dfr/u_realign/prev_data_q[0]`, data path 5.817 ns (logic 1.298 ns, route 4.519 ns), 5 logic
levels (1 LUT2, 1 LUT3, 1 LUT4, 2 LUT6), clock skew -0.049 ns, uncertainty 0.035 ns.

The margin is 92 ps. A different seed, a different Vivado version or a later RTL change can move
the worst slack by a few tens of picoseconds either way; this is one run.

### What the timing result does not cover

`vivado_check_timing.txt` reports 150 input ports with no input delay and 170 output ports with no
output delay. `system_top` was implemented on its own, so its ports are not tied to a board. The
result is for every register-to-register path inside the design, with real placement and routing
delay. Timing of the I/O to a board (MAC, PHY, pins) belongs to v2.

## Utilisation

From `vivado_utilization.txt` (routed):

| Resource | Used | Available | Util % |
|---|---|---|---|
| Slice LUTs | 6,660 | 63,400 | 10.50 |
| of which LUT as logic | 6,092 | 63,400 | 9.61 |
| of which LUT as distributed RAM | 568 | 19,000 | 2.99 |
| Slice registers (flip-flops) | 6,640 | 126,800 | 5.24 |
| F7 muxes | 384 | 31,700 | 1.21 |
| F8 muxes | 136 | 15,850 | 0.86 |
| Block RAM tiles (all RAMB36E1) | 120 | 135 | 88.89 |
| DSP48E1 | 3 | 240 | 1.25 |
| Slices | 3,269 | 15,850 | 20.62 |
| Bonded IOB | 0 | 210 | 0.00 |

Block RAM is the limit of this profile: 88.9% of the part. Growing the order table or the price
levels needs a bigger part or the full profile's approach (v2).

## How the timing was closed

The clock was kept at 156.25 MHz throughout. Each round: run implementation, read the real path
report of each failing group, shorten that path, run lint, `make test`, `make formal` and the
replay, push, repeat. The commit message of the later fixes names the WNS it was fixing; the
first six rows are matched to the commits in order.

| Fix commit | WNS before it (ns) |
|---|---|
| `72a62f6` pipeline the order table compare into four register stages | -11.854 |
| `5f22582` price level offset gets its own register stage | -9.407 |
| `2b572cb` new level total in its own `price_levels` stage | -5.474 |
| `6adf008` message length checked in its own deframer state | -4.941 |
| `44c7b37` tick division replaced by a multiply, zero test moved | -3.018 |
| `24e327a` deframer sequence check split into two stages | -2.163 |
| `c1b5abe` five more setup paths | -1.909 |
| `ff87485` eight setup paths | -1.253 |
| `be1a165` paths at WNS -0.60 ns | -0.601 |
| `02b7b25` paths at WNS -0.41 ns | -0.406 |
| `77ad21d` last three paths | -0.147 |
| `2c4f508` `cfg_regs` base prices written by index (not a timing fix) | +0.038 |
| (final) | **+0.092** |

`2c4f508` changes only how `cfg_regs` writes its base-price table: one indexed write per source
instead of copying the whole table every cycle. It was made to speed up simulation of the full
profile (9,216 entries). In the fit profile it removed 232 flip-flops and 19 LUTs, and the worst
slack went from +0.038 ns to +0.092 ns. The replays give the same output before and after.

The kinds of change. None changes what the book outputs (the replay is equal to the golden model
before and after); several add cycles:

- long carry chains and compares split over register stages, or replaced by equivalent algebra
  (`x > 8 ? x - 8 : 0` instead of `x - min(8, x)`; tail compares without a 16-bit carry chain);
- RAM outputs registered before they fan out, and RAM address registers kept as plain registers
  (`order_table` `idx_q`, deframer `rd_addr_a/b`);
- events registered and counted one cycle later (Ethernet counters, parser counters,
  `symbol_directory` events);
- `(* max_fanout *)` on high-fan-out state registers so Vivado replicates them;
- `(* extract_reset = "no" *)` on `rem_bytes_q` so Vivado keeps its zero case in the D logic and
  not on the register's reset pin (the reset pin needs 0.52 ns of setup, a D pin 0.03 ns);
- a two-entry skid buffer in the deframer so the realigner's ready does not feed the deframer's
  next-state logic.

The cost is latency in cycles. It is listed next.

## Cycles per message, book only (simulation)

Measured by `tb/test_order_book.py` (`test_latency`: one message at a time, output always ready,
cycles from the controller accepting the message to the `bbo_t`). The nanosecond column is
cycles x 6.4 ns, valid because timing is met at 6.4 ns (above). It is the book alone, not
wire to BBO: the whole pipeline is measured in `latency_report.md` (47 to 49 cycles, 301 to 314 ns
from the last input beat to the first output beat for add, execute and delete; 74 cycles, 474 ns for
replace).

| Message | Cycles | At 156.25 MHz |
|---|---|---|
| Add (A, F), Execute (E, C, X), Delete (D) | 26 | 166.4 ns |
| Replace (U) | 51 | 326.4 ns |
| Message for an order not in the table | 8 | 51.2 ns |

Per block (same test files): `price_levels` 16 cycles for an accepted request and 5 for a rejected
one; `order_table` 7 cycles.

Cost on a long run: the full-profile replay of the first 5,000,000 messages of the 30 Jul 2019 file
(1% faulty frames, 30% output back-pressure, `sys_replay.py --profile full`) takes 143,581,650
cycles after the timing work. The same run before it took 89,528,782 cycles. The output is the same:
2,192,437 `bbo_t` frames, 0 mismatches against the golden model, no counter mismatch.

Because the book handles one message at a time, its cycles per message are also its cap on message
rate: one add every 26 cycles is 6.0 million adds per second at 156.25 MHz. The real-data replay
passes with output back-pressure and the book never drops a message silently.

## Reproduce

With Vivado 2022.2, in the Tcl console, from a clone of the repository at commit `2c4f508`
(see also [`docs/vivado_windows.md`](../docs/vivado_windows.md)):

```tcl
cd C:/path/to/fpga-itch-feed
set argv {xc7a100tcsg324-1}
set argc 1
source scripts/create_project.tcl
set_property AUTO_INCREMENTAL_CHECKPOINT 0 [get_runs synth_1]
# Run Implementation, then:
report_timing_summary -delay_type min_max -report_unconstrained -max_paths 10 -file results/vivado_timing_summary.txt
report_utilization -file results/vivado_utilization.txt
report_clocks -file results/vivado_clocks.txt
check_timing -file results/vivado_check_timing.txt
report_timing -max_paths 1 -path_type full -file results/vivado_worst_path.txt
```

## Files

| File | Content |
|---|---|
| `vivado_timing_summary.txt` | `report_timing_summary`, setup and hold, 10 paths per group (about 220 KB) |
| `vivado_worst_path.txt` | the worst setup path in full |
| `vivado_utilization.txt` | `report_utilization`, routed |
| `vivado_clocks.txt` | `report_clocks` |
| `vivado_check_timing.txt` | `check_timing` (the unconstrained I/O ports are listed here) |
