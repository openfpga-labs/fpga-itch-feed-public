# Whole-market accuracy of the order book model

Date of the run: Dec 3, 2026. Data: NASDAQ TotalView-ITCH 5.0, 30 Jul 2019, the whole file (282,229,684 messages, 8,841 stocks with orders). Nothing here comes from RTL: this is the golden model (`model/golden_book.py`), which the RTL matches message for message on the stocks replayed in `real_data_replay.md`.

## How it was measured

```
python scripts/make_base_prices.py data/raw/07302019.full.gz data/replay_all/base_prices.json
python scripts/market_accuracy.py  data/raw/07302019.full.gz data/replay_all/base_prices.json
python scripts/market_peak.py      data/raw/07302019.full.gz
```

- `make_base_prices.py`: one pass; per stock the base price is the median add price centred in the 1,024-tick window ($0.01 per tick).
- `market_accuracy.py`: every stock is watched. The design model (order table 2^18 sets x 16 ways, hashed; price window 1,024 ticks of $0.01) runs next to an exact book (no table limit, no price window, tick of one price unit). After every book message the best bid and best ask of the two are compared.
- `market_peak.py`: peak number of live orders of the whole market.

## Result

| Measure | Value |
|---|---|
| Book messages compared | 276,789,789 |
| Best bid and ask identical to the exact book | **98.97%** |
| Best bid differs / best ask differs | 0.84% / 0.80% |
| Stocks with at least one difference | 6,682 of 8,841 |
| Table full (order dropped) | 142 |
| Add rejected, price outside the window | 1,405,921 |
| Add merged by the $0.01 tick (sub-penny price) | 496,477 |
| Unknown-order messages (E, C, X, D, U for an order not held) | 5,091,173 misses |
| Peak live orders, whole market | 1,964,977 (table has 4,194,304 slots) |
| Model run time | 3,896 s |

## What causes the 1.03%

- **The order table is not the limit.** 142 drops in 282 million messages; the peak of 1.96 million live orders is under half of the slots.
- **Price window.** Many stocks carry placeholder quotes at $0.00 and $199,999.99, so the add range of 8,270 of 8,841 stocks is wider than the window (98.8% of all adds). The median base price keeps the real market inside the window; the quotes far outside it are rejected, and the replaces and executions that refer to them then miss. Worst by differing messages: DRIP, BYND, FBGX, AMZN.
- **Sub-penny prices.** Stocks under $1 trade at prices below the $0.01 tick. The tick merges them, so the best price differs from the exact one. Worst: KTOV, TRQ, JCP, SLS (nearly every message differs, almost no window rejects).

## What this does not say

The 98.97% compares best bid and ask against an exact book, not against NASDAQ's own book. The v1 design keeps the fixed window and the $0.01 tick. A window that follows the price, or a finer tick for cheap stocks, would remove most of the difference and changes the book; it is a v2 item (design doc `docs/design_frontend.md`, open items).
