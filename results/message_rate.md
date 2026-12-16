# Message rate of the real day (30 Jul 2019) against what the book accepts

`python scripts/message_rate.py data/raw/07302019.full.gz data/message_rate.json`: one pass over
the whole file (282,229,684 messages). For each stream it finds the busiest window of 1 s,
1 ms and 100 us: the largest number of messages whose timestamps fall in one window (windows aligned
to multiples of the size; the timestamp is the 6 bytes at offset 5 of every message). Book
messages are the types A F E C X D U. Watched stocks are the fit profile of the replay: SPY, AMD and
ZION (locates 7397, 337 and 8813).

| Stream | Messages | Busiest 1 s | Busiest 1 ms | Busiest 100 us |
|---|---|---|---|---|
| all messages | 282,229,684 | 982,255 | 2,004 (2.00 M/s) | 327 (3.27 M/s) |
| book messages, whole market | 276,789,789 | 972,242 | 2,000 (2.00 M/s) | 327 (3.27 M/s) |
| book messages, watched stocks | 3,399,511 | 11,511 | 662 (0.66 M/s) | 203 (2.03 M/s) |

## What the book accepts

The book handles one message at a time (`vivado_fit.md`):

| Message | Cycles | Messages per second at 156.25 MHz |
|---|---|---|
| Add, delete, execute | 26 | 6.01 million |
| Replace | 51 | 3.06 million |
| Order not in the table | 8 | 19.5 million |

## Reading the two tables together

- The three fit-profile stocks peak at 662 book messages in one millisecond (0.66 million per
  second) and 203 in 100 us (2.03 million per second), below the 3.06 million per second the book
  accepts even if every message were a replace.
- The whole market peaks at 2.00 million per second over 1 ms and 3.27 million per second over
  100 us. That is below the 6.01 million per second for adds, deletes and executes and above the
  3.06 million per second for replaces. A 100 us burst of that size is a mix, so whether the book
  keeps up depends on the share of replaces. This was not simulated with the burst timing: the replay
  runs the messages back to back, not at the recorded times.
- v1 has no FIFO between the blocks. In simulation the book back-pressures the input and
  nothing is lost. A wire cannot be back-pressured, so a real 10G system needs a buffer in front of
  the deframer, sized from these bursts. That is a v2 item.
- Only the whole-day numbers above are measured. The full profile (all stocks) is not implemented
  in Vivado; its peaks apply only to the simulation.
