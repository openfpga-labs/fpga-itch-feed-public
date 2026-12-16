# System replay: frames in, BBO frames out (simulation)

Real NASDAQ TotalView-ITCH 5.0 messages of 30 Jul 2019 are turned into MoldUDP64 packets and
then into UDP/IP/Ethernet frames (`model/frames.py`), streamed into `system_top` by a Verilator
C++ driver (`tb/fast/sys_driver.cpp`), and every output frame and every counter is compared with
`model/golden_book.py`. Run on 16 Dec 2026 with Verilator 5.052, RTL commit `2c4f508`, the same
commit as the Vivado result in [`vivado_fit.md`](vivado_fit.md). The data files are not
committed (`data/` is git-ignored).

```
make fast-driver PROFILE=fit            # or PROFILE=full
python scripts/sys_replay.py <itch file> --profile fit|full ...   # generates the frames and the expected output, runs the driver, compares
```

## Fit profile (the profile that goes to Vivado)

4 book entries, order table 2^11 sets x 16 ways, 1,024-tick price window.

| | |
|---|---|
| Stocks | SPY, AMD, ZION (the whole day of 30 Jul 2019) |
| Messages into the design | 3,678,341 |
| Injected faults | 2% of frames (loss, duplicates, wrong MAC, port, checksum, length) |
| Output back-pressure | 50% of cycles not ready |
| BBO frames out, expected / got | 1,975,835 / 1,975,835 |
| Mismatches | 0 |
| Counters equal to the model | 29 of 29 |

## Full profile, whole market, whole day (simulation only)

9,216 book entries, order table 2^18 sets x 16 ways, 16 watched stocks at a time, the stock
directory fills the watchlist.

```
python scripts/sys_replay.py data/raw/07302019.full.gz --profile full \
    --bases data/replay_all/base_prices.json --faults 0.002 --stall 30 --workdir data/sys_full_day
```

| | |
|---|---|
| Messages into the design | 282,229,684 (the whole market, whole day) |
| MoldUDP64 packets | 6,350,640 |
| Frames into the design | 6,363,346 (12,706 of them faulty) |
| Output back-pressure | 30% of cycles not ready |
| BBO frames out, expected / got | 130,970,187 / 130,970,187 |
| Mismatches | 0 |
| Counters equal to the model | 29 of 29 |
| System event `O` day clear | 1 (the counters survive it) |
| Simulated clock cycles | 8,313,245,271 |
| Run time of the driver | 2,097 s on a Mac (frame generation 1,828 s more) |

Counters of the whole day: unknown order (`miss`) 5,091,173; table full 142; price outside the
window 1,405,921; sub-tick 496,477; unknown message type 5,431,040; good frames 6,350,640.

The run time depends on `rtl/cfg_regs.sv`: before `2c4f508` it copied its 9,216-entry base-price
table every cycle in the full profile, which made 3 million cycles take 12.4 s to simulate; with
indexed writes they take 0.82 s.

## Checks of the check

- A corrupted or truncated expected-output file makes the driver fail.
- Every counter of `config/counters.txt` is compared, not only the output frames.

"Equal to the golden model" means the RTL implements the rules of
`docs/design_order_book.md`. How close those rules are to the real book is measured in
[`market_accuracy.md`](market_accuracy.md).
