"""Trim a NASDAQ ITCH 5.0 sample file into a replay slice (data/replay/).

    python scripts/make_replay_slice.py data/raw/07302019.part.gz AAPL MSFT SPY

Writes data/replay/slice.itch (sample-file format) and data/replay/watch.json. The slice holds
every book message (A F E C X D U) of the chosen stocks, and the S and R messages, plus about
one message in `--others` (default 200) of everything else, so the parser and the symbol filter
see unwatched stocks and message types the design ignores. The price of tick 0 of each stock
is the median of its add prices, centred in the window (model.itch_reader.suggest_base). The
output is under data/ and is not committed.
"""
import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from model.itch_messages import decode                                    # noqa: E402
from model.itch_reader import locate_of, read_messages, stock_directory, suggest_base, write_messages  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("tickers", nargs="+")
    ap.add_argument("--others", type=int, default=200, help="keep one message in N of other stocks")
    ap.add_argument("--max", type=int, default=None, help="stop after this many messages read")
    ap.add_argument("--out", default="data/replay")
    a = ap.parse_args()

    # one streaming pass: a full day is ~300 million messages, so nothing is held but the slice.
    # The R (stock directory) messages come first in the file, before any order message.
    want = set(a.tickers)
    by_locate = {}                            # stock locate -> ticker, filled from the R messages
    keep, prices = [], {t: [] for t in a.tickers}
    other = total = 0
    for m in read_messages(a.src, limit=a.max):
        total += 1
        t0 = m[0]
        if t0 == 0x52 and len(m) >= 19:                       # R
            tk = m[11:19].decode("ascii").strip()
            if tk in want:
                by_locate[locate_of(m)] = tk
                keep.append(m)
            continue
        if t0 == 0x53:                                        # S
            keep.append(m)
        elif len(m) >= 3 and locate_of(m) in by_locate and t0 in b"AFEXCDU":
            keep.append(m)
            if t0 in b"AFU":
                _, d = decode(m)
                prices[by_locate[locate_of(m)]].append(d["price"])
        else:
            other += 1
            if other % a.others == 0:
                keep.append(m)
    locates = {v: k for k, v in by_locate.items()}
    missing = want - set(locates)
    if missing:
        sys.exit(f"stock(s) not in the file: {sorted(missing)}")
    msgs = range(total)
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    write_messages(out / "slice.itch", keep)
    watch = [{"ticker": t, "locate": locates[t], "base": suggest_base(prices[t])} for t in a.tickers]
    (out / "watch.json").write_text(json.dumps(watch, indent=1))
    print(f"read {len(msgs)} messages, wrote {len(keep)} to {out / 'slice.itch'}")
    for w in watch:
        print(w, len(prices[w['ticker']]), "adds")


if __name__ == "__main__":
    main()
