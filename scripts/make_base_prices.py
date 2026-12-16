"""Per-stock base prices (price of tick 0 of the window) for a whole NASDAQ ITCH 5.0 day.

    python scripts/make_base_prices.py data/raw/07302019.full.gz [out.json] [--limit N]

One streaming pass over the file. For every stock it keeps a histogram of the prices of its Add
(A, F) and Replace (U) messages in ticks of $0.01, and sets the base the same way as
model.itch_reader.suggest_base: the median price, centred in the window of 1,024 ticks. It also
records the lowest and highest add price, so the report shows which stocks have a price range
wider than the window (those lose orders whatever the base is). The output is a JSON list sorted
by stock locate: ticker, locate, base (price x 10,000), adds, lo, hi (ticks), span (ticks).
About five minutes on the full day; the output is under data/ and is not committed.
"""
import argparse
import collections
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from model.itch_reader import read_messages                              # noqa: E402

TICK = 100            # price units per tick ($0.01)
WINDOW = 1024


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out", nargs="?", default="data/replay_all/base_prices.json")
    ap.add_argument("--limit", type=int, default=None, help="stop after this many messages")
    a = ap.parse_args()

    hist = collections.defaultdict(collections.Counter)   # locate -> {tick number: adds}
    name = {}                                             # locate -> ticker, from the R messages
    n = 0
    t0 = time.time()
    for m in read_messages(a.src, limit=a.limit):
        n += 1
        t = m[0]
        if t == 0x41 or t == 0x46:                        # A, F: price at bytes 32-35
            hist[(m[1] << 8) | m[2]][int.from_bytes(m[32:36], "big") // TICK] += 1
        elif t == 0x55:                                   # U: new price at bytes 31-34
            hist[(m[1] << 8) | m[2]][int.from_bytes(m[31:35], "big") // TICK] += 1
        elif t == 0x52 and len(m) >= 19:                  # R: ticker at bytes 11-18
            name[(m[1] << 8) | m[2]] = m[11:19].decode("ascii").strip()
        if n % 20_000_000 == 0:
            print(n, "messages", round(time.time() - t0), "s", flush=True)

    out = []
    for loc in sorted(name):
        h = hist.get(loc)
        if not h:
            out.append({"ticker": name[loc], "locate": loc, "base": 0, "adds": 0, "lo": 0, "hi": 0, "span": 0})
            continue
        total = sum(h.values())
        half, acc, median = total // 2, 0, 0
        for tick in sorted(h):                            # the element at index total // 2 of the sorted prices
            acc += h[tick]
            if acc > half:
                median = tick
                break
        lo, hi = min(h), max(h)
        out.append({"ticker": name[loc], "locate": loc, "base": max(0, median - WINDOW // 2) * TICK,
                    "adds": total, "lo": lo, "hi": hi, "span": hi - lo + 1})
    p = pathlib.Path(a.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=0))

    traded = [s for s in out if s["adds"]]
    wide = [s for s in traded if s["span"] > WINDOW]
    print(f"{n} messages, {len(out)} stocks in the directory, {len(traded)} with orders, wrote {p}")
    print(f"price range wider than the {WINDOW}-tick window: {len(wide)} stocks "
          f"({sum(s['adds'] for s in wide) / max(1, sum(s['adds'] for s in traded)):.2%} of all adds)")
    for s in sorted(wide, key=lambda s: -s["adds"])[:10]:
        print(f"  {s['ticker']:8} adds {s['adds']:>9}  ${s['lo'] / 100:.2f} to ${s['hi'] / 100:.2f}  ({s['span']} ticks)")


if __name__ == "__main__":
    main()
