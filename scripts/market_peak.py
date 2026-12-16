"""Peak number of live orders in a NASDAQ ITCH 5.0 sample file, per stock and for the whole market.

    python scripts/market_peak.py data/raw/07302019.full.gz [out.json]

An order is live from its Add (A, F) until a Delete, or until Executed / Cancel / Execute-with-price
take its last share, or a Replace (U) swaps its reference. Used to size the order table
(docs/design_order_book.md section 4.1). One pass; takes about five minutes on the full day.
"""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from model.itch_reader import read_messages
live = {}                       # ref -> [locate, shares]
cnt = [0] * 65536; peak = [0] * 65536
total = 0; total_peak = 0; n = 0; t0 = time.time()
tick = {}                       # locate -> ticker
for m in read_messages(sys.argv[1]):
    n += 1
    t = m[0]
    if t == 0x41 or t == 0x46:                               # A, F
        loc = (m[1] << 8) | m[2]
        live[int.from_bytes(m[11:19], "big")] = [loc, int.from_bytes(m[20:24], "big")]
        cnt[loc] += 1; total += 1
        if cnt[loc] > peak[loc]: peak[loc] = cnt[loc]
        if total > total_peak: total_peak = total
    elif t == 0x44:                                          # D
        e = live.pop(int.from_bytes(m[11:19], "big"), None)
        if e: cnt[e[0]] -= 1; total -= 1
    elif t == 0x45 or t == 0x43 or t == 0x58:                # E, C, X
        r = int.from_bytes(m[11:19], "big"); e = live.get(r)
        if e:
            e[1] -= int.from_bytes(m[19:23], "big")
            if e[1] <= 0: del live[r]; cnt[e[0]] -= 1; total -= 1
    elif t == 0x55:                                          # U
        e = live.pop(int.from_bytes(m[11:19], "big"), None)
        if e:
            live[int.from_bytes(m[19:27], "big")] = [e[0], int.from_bytes(m[27:31], "big")]
    elif t == 0x52 and len(m) >= 19:                         # R
        tick[(m[1] << 8) | m[2]] = m[11:19].decode("ascii").strip()
    if n % 20_000_000 == 0: print(n, "msgs", round(time.time() - t0), "s, live", total, "peak", total_peak, flush=True)
ps = sorted(((peak[l], l) for l in range(65536) if peak[l]), reverse=True)
json.dump({"messages": n, "total_peak_concurrent": total_peak, "stocks_with_orders": len(ps),
           "sum_of_stock_peaks": sum(p for p, _ in ps),
           "top": [(tick.get(l, str(l)), p) for p, l in ps[:15]],
           "peaks_sorted": [p for p, _ in ps]}, open(sys.argv[2] if len(sys.argv) > 2 else "market_peak.json", "w"))
print("done", n, "msgs; total peak concurrent", total_peak, "stocks", len(ps))
