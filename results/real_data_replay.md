# Real-data replay (simulation)

> Earlier run (1 Dec 2026) with the first, small order table and the book alone. The final
> results of the whole system are in [`system_replay.md`](system_replay.md).

Real NASDAQ TotalView-ITCH 5.0 messages go through the whole RTL path (MoldUDP64 deframer,
parser, symbol filter, order book) and every `bbo_t` and every counter is compared with
`model/golden_book.py`. Run on 2026-12-01, Verilator 5.052, cocotb 2.1.0.

## Data

| | |
|---|---|
| Source | NASDAQ sample file `07302019.NASDAQ_ITCH50.gz` (30 Jul 2019), https://emi.nasdaq.com/ITCH/Nasdaq%20ITCH/ |
| Part used | the first 209,715,200 bytes of the 3,662,140,094-byte gz (a range download), 16,565,464 messages, 8,849 stocks |
| Time covered | 03:02 to 09:34 ET: the pre-market and the first four minutes after the open |
| Slice | `scripts/make_replay_slice.py data/raw/07302019.part.gz AAPL MSFT SPY`: every book message (A F E C X D U) of AAPL, MSFT and SPY, the S and R messages of those stocks, and one message in 200 of everything else |
| Slice size | 313,089 messages (231,458 book messages of the three stocks), 7,327 MoldUDP64 packets of up to 1,400 bytes |
| Stock locates and tick 0 | AAPL 14, $204.09; MSFT 5289, $134.69; SPY 7397, $294.85 (window of 1,024 ticks of $0.01, centred on the median add price) |
| Committed? | No. `data/` is git-ignored. The slice is about 10 MB; the NASDAQ terms for redistribution have not been checked |

## Result: RTL against the golden model

`make -C tb BLOCK=replay SIM=verilator` (`SETS_LOG2`, `STALL=1` as shown). Zero mismatches in all three runs.

| Run | `bbo_t` outputs expected / got | First mismatch | Counters equal | Deframer gaps / dups / errors |
|---|---|---|---|---|
| order table 2^13 sets (as built) | 81,189 / 81,189 | none | yes | 0 / 0 / 0 |
| same, random back-pressure on `m_bbo` (50% ready) | 81,189 / 81,189 | none | yes | 0 / 0 / 0 |
| order table 2^17 sets | 87,055 / 87,055 | none | yes | 0 / 0 / 0 |

Counters of the as-built run: unknown type 6,818 (types H Y L P V Q I that the design does not
decode), wrong length 0, filtered 74,813, unknown order 14,438, table full 28,860, duplicate 0,
table underflow 0, price outside window 20,048, sub-tick 0, level underflow 0.

"Equal to the golden model" means the RTL does what `docs/design_order_book.md` says. It does not
by itself mean the output equals the real NASDAQ book. The next section measures that.

## What the design limits cost on this data

`python scripts/replay_model.py [--sets-log2 N]`: after each book message of the three stocks, the
best bid and best ask of the golden model are compared with an exact book (no window, no table
limit, exact prices).

| Order table | Best bid and ask identical to the exact book | Best bid differs | Best ask differs | Table full | Price outside window |
|---|---|---|---|---|---|
| 2^13 sets x 2 ways = 16,384 orders (as built) | 65.78% | 22.38% | 22.27% | 28,860 | 20,048 |
| 2^17 sets x 2 ways = 262,144 orders | 99.70% | 0.17% | 0.13% | 382 | 38,825 |

By the end of the slice the exact book holds 46,193 live orders for the three stocks, which is
more than the 16,384 the as-built table can hold. The order table size is the limit that matters
on this data; the 1,024-tick window matters little once the table is large enough. Not yet
checked: whether a table of that size fits the block RAM of the target device.


# Full day, three stocks, hashed 16-way order table

The sections above are the first run: a partial file (the first 200 MB) and the first order table
(2^13 sets of 2 ways, set from the low bits). This section is the whole 30 Jul 2019 file and the
table of `docs/design_order_book.md` section 4.1. Run on 2026-12-02, Verilator 5.052, cocotb 2.1.0.

## Why the first table failed

On this file the order references of the watched stocks are never 2 or 3 modulo 4, so with the set
taken from the low bits half of the sets are never used. Peak live orders (`scripts/market_peak.py`,
exact, over the whole day): SPY 2,447, AMD 13,362, ZION 645; AAPL 32,854, TSLA 24,458, MSFT 19,113.
The whole market peaks at 1,964,977 live orders at once, over 8,841 stocks; the median stock peaks at
123.

## Data

| | |
|---|---|
| Source | `07302019.NASDAQ_ITCH50.gz`, the whole file: 3,662,140,094 bytes, 282,229,684 messages |
| Slice | `scripts/make_replay_slice.py data/raw/07302019.full.gz SPY AMD ZION --others 1000 --out data/replay_fit`: every book message of the three stocks and one message in 1,000 of everything else |
| Slice size | 3,678,341 messages, 81,467 MoldUDP64 packets |
| Stock locates and tick 0 | SPY 7397, $295.43; AMD 337, $28.29; ZION 8813, $39.96 (window of 1,024 ticks of $0.01) |

## Result: RTL against the golden model

`REPLAY_DIR=data/replay_fit N_SYMBOLS=3 make -C tb SIM=verilator BLOCK=replay` (the defaults are
`SETS_LOG2=11 WAYS=16 HASHED=1`; `STALL=1` for the second row). Zero mismatches in both runs.

| Run | `bbo_t` outputs expected / got | First mismatch | Counters equal | Deframer gaps / dups / errors | Cycles | Wall time |
|---|---|---|---|---|---|---|
| 2^11 sets x 16 ways, hashed | 1,975,835 / 1,975,835 | none | yes | 0 / 0 / 0 | 64,368,950 | 624 s |
| same, random back-pressure on `m_bbo` | 1,975,835 / 1,975,835 | none | yes | 0 / 0 / 0 | 64,369,017 | 632 s |

Counters: unknown type 5,406, wrong length 0, filtered 273,424, unknown order 41,810, table full 3,
duplicate 0, table underflow 0, price outside window 7,146, sub-tick 0, level underflow 0. The 41,810
unknown-order messages have not been broken down by cause.

The back-pressure run adds only 67 cycles: there are 1.98 million outputs in 64 million cycles, so
the output is rarely blocked.

## What the table choice costs on this data (golden model, `scripts/replay_model.py`)

Best bid and ask identical to an exact book (no window, no table limit) after each book message:

| Order table | Entries | Set index | Identical | Table full |
|---|---|---|---|---|
| 2^13 sets x 2 ways (first design) | 16,384 | low bits | 21.95% | 425,886 |
| 2^14 sets x 2 ways | 32,768 | low bits | 46.08% | 235,275 |
| 2^13 sets x 4 ways | 32,768 | hash | 76.20% | 25,423 |
| 2^12 sets x 8 ways | 32,768 | hash | 99.03% | not recorded |
| 2^11 sets x 16 ways (default) | 32,768 | hash | 100.00% | 3 (RTL run) |

The 100% holds for these three stocks on this day. It says nothing about other stocks: AAPL alone
peaks at 32,854 live orders and does not fit a table of 32,768.

## Checks on the table itself

`make test` passes, `tb/test_order_table.py` passes at 8 settings of `SETS_LOG2`, `WAYS` and `HASHED`
(including 1 and 3 ways), and `python scripts/mutate_table.py <dir>` kills 19 of 19 mutants of
`rtl/order_table.sv`. Block RAM and timing of the table in the fit profile are in [`vivado_fit.md`](vivado_fit.md).
