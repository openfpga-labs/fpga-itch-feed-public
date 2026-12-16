"""Run the golden model over a replay slice and compare it with an unbounded reference book.

    python scripts/replay_model.py [data/replay] [--sets-log2 N] [--window-log2 N]

Prints the number of bbo_t outputs and the counters the RTL must reproduce, and how often the
best bid and ask of the windowed book (1024 ticks of $0.01 per stock, sub-tick prices merged
into the tick below) differ from the best bid and ask of an exact book without a window. The
exact book is GoldenBook with a window of 2^32 units of 1/10000 dollar and one set per order.
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from model.golden_book import BUY, EMPTY, SELL, GoldenBook, GoldenFeed   # noqa: E402
from model.itch_messages import decode                                    # noqa: E402
from model.itch_reader import locate_of, read_messages                    # noqa: E402


def load(d):
    d = pathlib.Path(d)
    watch = json.loads((d / "watch.json").read_text())
    return watch, list(read_messages(d / "slice.itch"))


def main(d="data/replay", sets_log2=11, window_log2=10, ways=16, hashed=True):
    watch, msgs = load(d)
    feed = GoldenFeed([(w["locate"], w["base"]) for w in watch], sets_log2=sets_log2,
                      window_log2=window_log2, ways=ways, hashed=hashed)
    exact = GoldenBook([0] * len(watch), sets_log2=40, window_log2=32, tick=1, ways=1 << 30, hashed=False)
    entry = {w["locate"]: n for n, w in enumerate(watch)}
    outputs = 0
    seen = same = bid_diff = ask_diff = 0
    live_peak = 0                                     # most live orders seen, sampled every 50,000
    price_lo = {n: None for n in range(len(watch))}   # range of the exact best bid over the run
    price_hi = dict(price_lo)
    for m in msgs:
        if feed.process_bytes(m) is not None:
            outputs += 1
        st, dm = decode(m)
        if st != "ok" or chr(dm["msg_type"]) not in "AFEXCDU" or dm["stock_locate"] not in entry:
            continue
        n = entry[dm["stock_locate"]]
        exact.process(n, dm)
        wb, wa = feed.book.best.get((n, BUY), EMPTY), feed.book.best.get((n, SELL), EMPTY)
        eb, ea = exact.best.get((n, BUY), EMPTY), exact.best.get((n, SELL), EMPTY)
        seen += 1
        if seen % 50_000 == 0:
            live_peak = max(live_peak, sum(len(x) for x in exact.sets.values()))
        bid_diff += wb != eb
        ask_diff += wa != ea
        same += wb == eb and wa == ea
        if eb[0]:
            price_lo[n] = eb[1] if price_lo[n] is None else min(price_lo[n], eb[1])
            price_hi[n] = eb[1] if price_hi[n] is None else max(price_hi[n], eb[1])
    live = sum(len(x) for x in exact.sets.values())
    for n, w in enumerate(watch):
        if price_lo[n] is not None:
            span = (price_hi[n] - price_lo[n]) / 100
            print(f"  {w['ticker']}: best bid ${price_lo[n] / 1e4:.2f} to ${price_hi[n] / 1e4:.2f} "
                  f"(range {span:.0f} ticks of $0.01; the window holds 2^{window_log2})")
    print(f"order table 2^{sets_log2} sets x {ways} ways, {'hashed' if hashed else 'low-bit'} index, window 2^{window_log2} ticks")
    print(f"{len(msgs)} messages in the slice, {seen} book messages of the watched stocks")
    print(f"bbo_t outputs expected: {outputs}")
    names = "unknown len_err filtered miss table_full dup tbl_underflow outside subtick lvl_underflow".split()
    print("counters:", dict(zip(names, feed.counters())))
    print(f"orders live in the exact book: {live} at the end, peak {max(live, live_peak)} (sampled)")
    print(f"windowed book vs exact book, after each book message: identical best bid and ask "
          f"{same / seen:.2%}; best bid differs {bid_diff / seen:.2%}, best ask differs {ask_diff / seen:.2%}")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("dir", nargs="?", default="data/replay")
    ap.add_argument("--sets-log2", type=int, default=11)
    ap.add_argument("--window-log2", type=int, default=10)
    ap.add_argument("--ways", type=int, default=16)
    ap.add_argument("--low-bit", action="store_true", help="set index from the low bits instead of the hash (design document 4.1)")
    a = ap.parse_args()
    main(a.dir, a.sets_log2, a.window_log2, a.ways, not a.low_bit)
