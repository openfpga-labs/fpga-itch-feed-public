"""Peak message rate of a NASDAQ ITCH 5.0 sample file, from the timestamps of the messages.

    python scripts/message_rate.py data/raw/07302019.full.gz [out.json] [LOCATE ...]

For three streams (all messages, book messages of the whole market, book messages of the given
stock locates) it finds the busiest window of 1 s, 1 ms and 100 us: the largest number of messages
whose timestamps fall in one window of that size, with windows aligned to multiples of the size.
Book messages are the types A F E C X D U. The default locates are SPY, AMD and ZION of the
30 Jul 2019 file (the fit profile of the replay). Reads the file once; the timestamp is the 6 bytes
at offset 5 of every message (nanoseconds since midnight). Used to compare the peak rate with what
the book can accept (one message per 26 cycles at 156.25 MHz, results/vivado_fit.md).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from model.itch_reader import read_messages  # noqa: E402

WINDOWS = [("1 s", 1_000_000_000), ("1 ms", 1_000_000), ("100 us", 100_000)]
BOOK = frozenset(b"AFECXDU")
STREAMS = ["all messages", "book messages, whole market", "book messages, watched stocks"]


def main():
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].isdigit() else "message_rate.json"
    rest = [a for a in sys.argv[2:] if a.isdigit()]
    watched = frozenset(int(a) for a in rest) or frozenset((7397, 337, 8813))
    nw = len(WINDOWS)
    cur = [[-1] * nw for _ in STREAMS]
    cnt = [[0] * nw for _ in STREAMS]
    peak = [[0] * nw for _ in STREAMS]
    total = [0, 0, 0]
    n = 0
    t0 = time.time()
    for m in read_messages(src):
        n += 1
        t = m[0]
        ts = int.from_bytes(m[5:11], "big")
        in_book = t in BOOK
        in_watch = in_book and ((m[1] << 8) | m[2]) in watched
        for s, take in ((0, True), (1, in_book), (2, in_watch)):
            if not take:
                continue
            total[s] += 1
            c, k, p = cur[s], cnt[s], peak[s]
            for w in range(nw):
                b = ts // WINDOWS[w][1]
                if b == c[w]:
                    k[w] += 1
                else:
                    c[w] = b
                    k[w] = 1
                if k[w] > p[w]:
                    p[w] = k[w]
        if n % 20_000_000 == 0:
            print(n, "msgs", round(time.time() - t0), "s", flush=True)
    res = {"file": os.path.basename(src), "messages": n, "watched_locates": sorted(watched), "streams": {}}
    for s, name in enumerate(STREAMS):
        res["streams"][name] = {"total": total[s],
                                "peak": {WINDOWS[w][0]: peak[s][w] for w in range(nw)},
                                "peak_per_second": {WINDOWS[w][0]: round(peak[s][w] * 1e9 / WINDOWS[w][1])
                                                    for w in range(nw)}}
    json.dump(res, open(out, "w"), indent=1)
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
