"""Whole-market accuracy of the order book model against an exact book.

    python scripts/market_accuracy.py data/raw/07302019.full.gz data/replay_all/base_prices.json \
        [--sets-log2 18] [--ways 16] [--window-log2 10] [--low-bit] [--limit N] [--out result.json]

Streams the file once. Every stock in the base price file with orders is watched, with its base
price. Two books run side by side: the golden model of the design (model.golden_book, order
table of 2^sets_log2 sets of `ways` ways, price window of 2^window_log2 ticks) and an exact
book (no table limit, no price window). After every book message of a watched stock the best bid
and ask of the two are compared, as in scripts/replay_model.py. Reports:

  - how often the best bid and ask are identical, in total and for the worst stocks,
  - the model counters (table full, price outside the window, unknown order, ...),
  - the peak number of live orders of the whole market (sampled every 2,000,000 messages),
  - which stocks lose most orders to the price window.

Python speed is about 0.1 to 0.2 million messages a second, so the full day takes hours; run it
in the background and watch the progress lines. Output is under data/ or the path given, and is
not committed.
"""
import argparse
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from model.golden_book import BUY, EMPTY, SELL, GoldenBook, GoldenFeed   # noqa: E402
from model.itch_messages import decode                                    # noqa: E402
from model.itch_reader import read_messages                               # noqa: E402


class ExactBook(GoldenBook):
    """GoldenBook with no table limit that forgets a set when its last order leaves, so memory
    follows the live orders and not every order of the day."""

    def _drop_empty(self, ref):
        k = ref % self.nsets
        s = self.sets.get(k)
        if s is not None and not s:
            del self.sets[k]

    def _delete(self, ref):
        e = super()._delete(ref)
        self._drop_empty(ref)
        return e

    def _reduce(self, ref, shares):
        e = super()._reduce(ref, shares)
        self._drop_empty(ref)
        return e

    def live(self):
        return sum(len(s) for s in self.sets.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("bases")
    ap.add_argument("--sets-log2", type=int, default=18)
    ap.add_argument("--ways", type=int, default=16)
    ap.add_argument("--window-log2", type=int, default=10)
    ap.add_argument("--low-bit", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--out", default="data/replay_all/market_accuracy.json")
    a = ap.parse_args()

    stocks = [s for s in json.loads(pathlib.Path(a.bases).read_text()) if s["adds"]]
    feed = GoldenFeed([(s["locate"], s["base"]) for s in stocks], sets_log2=a.sets_log2,
                      window_log2=a.window_log2, ways=a.ways, hashed=not a.low_bit)
    n_stocks = len(stocks)
    exact = ExactBook([0] * n_stocks, sets_log2=40, window_log2=32, tick=1, ways=1 << 30, hashed=False)
    entry = {s["locate"]: n for n, s in enumerate(stocks)}
    seen_by = [0] * n_stocks
    diff_by = [0] * n_stocks
    outside_by = [0] * n_stocks
    full_by = [0] * n_stocks
    subtick_by = [0] * n_stocks
    book = feed.book
    seen = same = bid_diff = ask_diff = outputs = 0
    live_peak = 0
    n = 0
    t0 = time.time()
    for m in read_messages(a.src, limit=a.limit):
        n += 1
        o0, f0, s0 = book.outside, book.table_full, book.subtick
        if feed.process_bytes(m) is not None:
            outputs += 1
        t = m[0]
        if t in b"AFEXCDU" and len(m) >= 3:
            e = entry.get((m[1] << 8) | m[2])
            if e is not None:
                st, dm = decode(m)
                if st == "ok":
                    exact.process(e, dm)
                    wb, wa = book.best.get((e, BUY), EMPTY), book.best.get((e, SELL), EMPTY)
                    eb, ea = exact.best.get((e, BUY), EMPTY), exact.best.get((e, SELL), EMPTY)
                    seen += 1
                    seen_by[e] += 1
                    outside_by[e] += book.outside - o0
                    full_by[e] += book.table_full - f0
                    subtick_by[e] += book.subtick - s0
                    d =(wb != eb) or (wa != ea)
                    bid_diff += wb != eb
                    ask_diff += wa != ea
                    same += not d
                    diff_by[e] += d
        if n % 2_000_000 == 0:
            live_peak = max(live_peak, exact.live())
        if n % 10_000_000 == 0:
            el = time.time() - t0
            print(f"{n:>11} msgs  {el:6.0f} s  {n / el / 1e6:.2f} M msg/s  book msgs {seen}  "
                  f"identical {same / max(1, seen):.4%}  live {exact.live()} peak {live_peak}", flush=True)
    live_peak = max(live_peak, exact.live())

    names = "unknown len_err filtered miss table_full dup tbl_underflow outside subtick lvl_underflow".split()
    counters = dict(zip(names, feed.counters()))
    worst = sorted(range(n_stocks), key=lambda e: -diff_by[e])[:15]
    res = {
        "messages": n, "stocks_watched": n_stocks, "book_messages": seen,
        "order_table": f"2^{a.sets_log2} sets x {a.ways} ways, {'low-bit' if a.low_bit else 'hashed'}",
        "window_ticks": 1 << a.window_log2,
        "identical_pct": 100 * same / max(1, seen), "bid_differs_pct": 100 * bid_diff / max(1, seen),
        "ask_differs_pct": 100 * ask_diff / max(1, seen), "bbo_outputs": outputs,
        "counters": counters, "peak_live_orders_sampled": live_peak, "live_at_end": exact.live(),
        "seconds": round(time.time() - t0),
        "worst_stocks": [{"ticker": stocks[e]["ticker"], "book_msgs": seen_by[e], "differ": diff_by[e],
                          "outside_window": outside_by[e], "sub_tick_adds": subtick_by[e],
                          "table_full": full_by[e],
                          "span_ticks": stocks[e]["span"]} for e in worst],
        "stocks_with_a_difference": sum(1 for e in range(n_stocks) if diff_by[e]),
    }
    p = pathlib.Path(a.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
