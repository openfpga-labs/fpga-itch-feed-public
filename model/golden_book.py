"""Golden model of the feed handler: what the RTL must output for a stream of messages.

Written from docs/design_order_book.md (sections 4 to 6 and the contract of section 8), not from
the RTL. It models the parser's drop rules, the symbol filter, the order table (sets of `ways`
ways, set index from the low bits or the hash of section 4.1, so it can run full) and the price levels (a fixed window per stock, sub-tick prices merged
into the tick below), and the rules per message of the controller. It does not model cycle
timing.

    feed = GoldenFeed(watch=[(locate, base), ...])
    bbo = feed.process_bytes(wire_bytes)     # None, or (locate, bid, ask)
    feed.counters()                          # same order as the RTL counters

A bbo is (stock_locate, (valid, price, qty) of the bid, (valid, price, qty) of the ask), the
fields of bbo_t. An empty side is (0, 0, 0).
"""
from model.itch_messages import decode

MAX32 = 0xFFFFFFFF
BUY, SELL = 1, 0
EMPTY = (0, 0, 0)


class GoldenBook:
    """The order book for the watchlist entries 0 .. len(bases) - 1."""

    def __init__(self, bases, sets_log2=11, window_log2=10, tick=100, ways=16, hashed=True):
        self.ways = ways                # orders per set (RTL parameter WAYS)
        self.hashed = hashed            # set index: False low bits, True hash (RTL parameter HASHED)
        self.sets_log2 = sets_log2
        self.bases = list(bases)        # price of tick 0 of each entry
        self.nsets = 1 << sets_log2
        self.window = 1 << window_log2
        self.tick = tick
        self.sets = {}                  # set index -> {order ref: (side, price, shares)}
        self.levels = {}                # (entry, side) -> {tick number: total shares}
        self.best = {}                  # (entry, side) -> (valid, price, qty)
        self.miss = self.table_full = self.dup = self.tbl_underflow = 0
        self.outside = self.subtick = self.lvl_underflow = 0

    # ---- order table -------------------------------------------------------------------
    def _set(self, ref):
        b = self.sets_log2
        if self.hashed:                 # docs/design_order_book.md section 4.1
            ref = ref ^ (ref >> b) ^ (ref >> (2 * b))
        return self.sets.setdefault(ref % self.nsets, {})

    def _insert(self, ref, side, price, shares):
        """Returns ('ok' | 'dup' | 'full', old entry or None)."""
        s = self._set(ref)
        if ref in s:
            old = s[ref]
            s[ref] = (side, price, shares)
            self.dup += 1
            return "dup", old
        if len(s) >= self.ways:
            self.table_full += 1
            return "full", None
        s[ref] = (side, price, shares)
        return "ok", None

    def _delete(self, ref):
        return self._set(ref).pop(ref, None)

    def _reduce(self, ref, shares):
        """Returns (side, price, shares before, shares after), or None for an unknown order."""
        s = self._set(ref)
        e = s.get(ref)
        if e is None:
            return None
        side, price, have = e
        if shares >= have:
            if shares > have:
                self.tbl_underflow += 1
            del s[ref]
            return side, price, have, 0
        s[ref] = (side, price, have - shares)
        return side, price, have, have - shares

    # ---- price levels ------------------------------------------------------------------
    def _level(self, entry, op, side, price, shares):
        """Add or remove shares at a price. Returns (rejected, best of this side changed)."""
        base = self.bases[entry]
        if price < base or (price - base) // self.tick >= self.window:
            self.outside += 1
            return True, False
        n = (price - base) // self.tick
        lv = self.levels.setdefault((entry, side), {})
        cur = lv.get(n, 0)
        if op == "add":
            new = min(cur + shares, MAX32)
            if (price - base) % self.tick:
                self.subtick += 1
        elif shares >= cur:
            if shares > cur:
                self.lvl_underflow += 1
            new = 0
        else:
            new = cur - shares
        if new:
            lv[n] = new
        else:
            lv.pop(n, None)
        if lv:
            t = max(lv) if side == BUY else min(lv)
            best = (1, base + t * self.tick, lv[t])
        else:
            best = EMPTY
        changed = best != self.best.get((entry, side), EMPTY)
        self.best[(entry, side)] = best
        return False, changed

    # ---- one message -------------------------------------------------------------------
    def process(self, entry, m):
        """m is a decoded message (model.itch_messages.decode). Returns a bbo or None."""
        t = chr(m["msg_type"])
        changed = False

        def level(op, side, price, shares):
            nonlocal changed
            rejected, ch = self._level(entry, op, side, price, shares)
            changed = changed or ch
            return rejected

        def add_new(ref, side):
            """Insert the order of the message under `ref`, then add its shares."""
            status, old = self._insert(ref, side, m["price"], m["shares"])
            if status == "full":
                return
            if status == "dup":
                level("sub", old[0], old[1], old[2])
            if level("add", side, m["price"], m["shares"]):
                self._delete(ref)           # price outside the window: undo the insert

        if t in "AF":
            add_new(m["order_ref"], BUY if m["side"] else SELL)
        elif t == "D":
            e = self._delete(m["order_ref"])
            if e is None:
                self.miss += 1
                return None
            level("sub", e[0], e[1], e[2])
        elif t in "ECX":
            e = self._reduce(m["order_ref"], m["shares"])
            if e is None:
                self.miss += 1
                return None
            level("sub", e[0], e[1], e[2] - e[3])
        elif t == "U":
            e = self._delete(m["order_ref"])
            if e is None:
                self.miss += 1
                return None
            level("sub", e[0], e[1], e[2])
            add_new(m["new_order_ref"], e[0])
        else:
            return None
        if not changed:
            return None
        return (m["stock_locate"], self.best.get((entry, BUY), EMPTY),
                self.best.get((entry, SELL), EMPTY))

    def counters(self):
        return (self.miss, self.table_full, self.dup, self.tbl_underflow,
                self.outside, self.subtick, self.lvl_underflow)


class GoldenFeed:
    """Parser drop rules and the symbol filter in front of a GoldenBook."""

    def __init__(self, watch, **book_args):
        """watch: [(stock locate, price of tick 0), ...]; entry n is watch[n]."""
        self.entry = {}
        for n, (locate, _) in enumerate(watch):
            self.entry.setdefault(locate, n)        # the lowest index wins
        self.book = GoldenBook([b for _, b in watch], **book_args)
        self.unknown = self.len_err = self.filtered = 0

    def process_bytes(self, data):
        status, m = decode(data)
        if status == "unknown":
            self.unknown += 1
            return None
        if status == "len_err":
            self.len_err += 1
            return None
        if chr(m["msg_type"]) in "SR" or m["stock_locate"] not in self.entry:
            self.filtered += 1
            return None
        return self.book.process(self.entry[m["stock_locate"]], m)

    def counters(self):
        """unknown, len_err, filtered, then the seven book counters (the RTL order)."""
        return (self.unknown, self.len_err, self.filtered) + self.book.counters()
