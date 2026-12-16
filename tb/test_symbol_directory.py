"""cocotb tests for rtl/symbol_directory.sv (docs/design_frontend.md, section 6.2).

The directory reads the events of deframer_tap (ev_valid, ev_type, ev_locate, ev_ticker) and
fills the filter: in the fit profile (cfg_watch_all = 0) it enables the watch entry whose ticker
appears in an R message; in the full profile (cfg_watch_all = 1) it gives each R message the
next free index and writes the lookup RAM and cfg_base.

A Python model, DirModel, says what every output must be in every cycle. It is written from the
rules of the design document and the behaviour fixed in the header of rtl/symbol_directory.sv
(timing: an R seen in cycle t shows on cfg_enable / cfg_locate / lut_wr_* in cycle t+1, base_rd_px
is answered one cycle after the read and base_wr_* follows in t+3). One coroutine (Bench) drives
the inputs and compares all outputs and counters with the model on every clock edge; it also
plays the part of cfg_regs by answering base_rd_locate with a price that depends on the locate.
While ev_valid is low the event fields carry random junk, which must be ignored.
Set SEED=<n> to reproduce a random run, N_SYMBOLS=<n> and N_WATCH=<n> (Makefile) for the size.
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

SEED = int(os.environ.get("SEED", "1"))
N_SYMBOLS = int(os.environ.get("N_SYMBOLS", "4"))
N_WATCH = int(os.environ.get("N_WATCH", str(N_SYMBOLS)))
SYM_W = max(1, (N_SYMBOLS - 1).bit_length())
MASK32 = 0xFFFFFFFF
R, A, F, S, E, D = (ord(c) for c in "RAFSED")
OTHER_TYPES = [ord(c) for c in "SAFECXDU"]


def ticker(name):
    """The 64-bit ev_ticker of an R message with this stock name (8 ASCII bytes, space padded,
    first byte in the top byte)."""
    return int.from_bytes(name.encode().ljust(8, b" "), "big")


def px_of(locate):
    """Base price cfg_regs holds for a locate in these tests."""
    return (locate * 2654435761 + 12345) & MASK32


def _rd(sig):
    try:
        return int(sig.value)
    except ValueError:
        return None


class DirModel:
    """What symbol_directory must do, cycle by cycle. step() takes the inputs of one cycle."""

    def __init__(self):
        self.cycle = 0
        self.sched = {}                 # cycle -> {"lut": (locate, idx), "base": (idx, px)}
        self.full_reset()
        self.full_count = self.dup_count = self.missing_count = 0
        self.pend_dup = self.pend_full = 0   # events counted one cycle later

    def full_reset(self):
        self.enable = [False] * N_SYMBOLS
        self.locate = [0] * N_SYMBOLS
        self.add_seen = False
        self.k = 0
        self.seen = set()
        self.sched = {c: v for c, v in self.sched.items() if c <= self.cycle}

    def out_lut(self):
        return self.sched.get(self.cycle, {}).get("lut")

    def out_base(self):
        return self.sched.get(self.cycle, {}).get("base")

    def step(self, inp):
        """inp: dict rst, clear, ev_valid, ev_type, ev_locate, ev_ticker, watch_all,
        watch_tickers (list), watch_valid (list). Moves to the next cycle."""
        c = self.cycle
        # the counters add last cycle's events now (the DUT registers each event first)
        if not inp["rst"]:
            self.dup_count = min(self.dup_count + self.pend_dup, MASK32)
            self.full_count = min(self.full_count + self.pend_full, MASK32)
        self.pend_dup = self.pend_full = 0
        if inp["rst"]:
            self.full_reset()
            self.full_count = self.dup_count = self.missing_count = 0
        elif inp["clear"]:
            self.full_reset()
        elif inp["ev_valid"]:
            t, loc, tick = inp["ev_type"], inp["ev_locate"], inp["ev_ticker"]
            if t == R and not inp["watch_all"]:
                self.fit_r(inp, loc, tick)
            elif t == R:
                self.full_r(loc, c)
            elif t in (A, F) and not self.add_seen:
                self.add_seen = True
                if not inp["watch_all"]:
                    self.missing_count = sum(
                        1 for i in range(N_WATCH)
                        if inp["watch_valid"][i] and not self.enable[i])
            elif t in (A, F):
                self.add_seen = True
        self.cycle += 1

    def fit_r(self, inp, loc, tick):
        match = [i for i in range(N_WATCH)
                 if inp["watch_valid"][i] and inp["watch_tickers"][i] == tick]
        new = [i for i in match if not self.enable[i]]
        loc_used = any(self.enable[i] and self.locate[i] == loc for i in range(N_SYMBOLS))
        if loc_used or (match and not new):
            self.pend_dup = 1
        for i in new:                       # the locate is stored on every hit,
            self.locate[i] = loc            # the entry is enabled only if no other has it
            if not loc_used:
                self.enable[i] = True

    def full_r(self, loc, c):
        if loc in self.seen:
            self.pend_dup = 1
        elif self.k >= N_SYMBOLS:
            self.pend_full = 1
        else:
            idx = self.k
            self.k += 1
            self.seen.add(loc)
            self.sched.setdefault(c + 1, {})["lut"] = (loc, idx)
            self.sched.setdefault(c + 3, {})["base"] = (idx, px_of(loc))


class Bench:
    def __init__(self, dut, rng, watch_all=0, tickers=None, valid=None):
        self.dut, self.rng = dut, rng
        self.model = DirModel()
        self.watch_all = watch_all
        self.tickers = list(tickers) if tickers else [ticker(f"W{i}") for i in range(N_WATCH)]
        self.valid = list(valid) if valid else [True] * N_WATCH
        self.q = []                     # per-cycle items: ("ev", type, locate, ticker) or ("clear",) or None
        self.errors = []
        self.log = []                   # (cycle, ev) for debugging
        self.rd_prev = 0
        self.cycle = 0
        self.lut_seen = []              # (cycle, locate, idx) observed
        self.base_seen = []             # (cycle, idx, px)
        self.checking = False
        self._drv = None
        self.junk_cfg = False

    # ---- driving
    def ev(self, t, locate, tick=0):
        self.q.append(("ev", t if isinstance(t, int) else ord(t), locate, tick))

    def r(self, name, locate):
        self.ev(R, locate, ticker(name))

    def idle(self, n=1):
        self.q.extend([None] * n)

    def clr(self, n=2):
        self.q.extend([("clear",)] * n)

    async def start(self):
        d = self.dut
        d.rst.value = 1
        d.clear.value = 0
        d.ev_valid.value = 0
        d.ev_type.value = 0
        d.ev_locate.value = 0
        d.ev_ticker.value = 0
        d.ev_code.value = 0
        d.base_rd_px.value = 0
        self.apply_cfg()
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        self._drv = dict(rst=1, clear=0, ev_valid=0, ev_type=0, ev_locate=0, ev_ticker=0)
        self.checking = True
        # the model sees the reset pulse the same way as the block
        cocotb.start_soon(self._loop())
        for _ in range(3):
            await RisingEdge(d.clk)
        self._rst_next = 0

    def apply_cfg(self):
        d = self.dut
        d.cfg_watch_all.value = self.watch_all
        d.cfg_watch_ticker.value = sum(t << (64 * i) for i, t in enumerate(self.tickers))
        d.cfg_watch_valid.value = sum(int(v) << i for i, v in enumerate(self.valid))

    def set_cfg(self, watch_all=None, tickers=None, valid=None):
        if watch_all is not None:
            self.watch_all = watch_all
        if tickers is not None:
            self.tickers = list(tickers)
        if valid is not None:
            self.valid = list(valid)
        self.apply_cfg()

    _rst_next = 1
    _rst_req = 0

    async def reset(self):
        """Reset pulse of 2 cycles with the queue empty."""
        await self.drain()
        self._rst_req = 2
        await self.drain()

    async def drain(self, extra=6):
        while self.q or self._rst_req:
            await RisingEdge(self.dut.clk)
        for _ in range(extra):
            await RisingEdge(self.dut.clk)

    def _inp(self):
        return dict(self._drv, watch_all=self.watch_all, watch_tickers=self.tickers,
                    watch_valid=self.valid)

    async def _loop(self):
        d, m, rng = self.dut, self.model, self.rng
        first = True
        while True:
            await RisingEdge(d.clk)     # values read now are those of the cycle that ended
            self.cycle += 1
            # price answer: one cycle after the read
            if not first:
                self.compare()
                m.step(self._inp())
            first = False
            # next cycle's inputs
            rst = 0
            if self._rst_next:
                rst = 1
            elif self._rst_req:
                rst = 1
                self._rst_req -= 1
            item = self.q.pop(0) if (self.q and not rst) else None
            drv = dict(rst=rst, clear=0, ev_valid=0, ev_type=rng.choice(OTHER_TYPES + [R]),
                       ev_locate=rng.getrandbits(16), ev_ticker=rng.getrandbits(64))
            if item is not None and item[0] == "ev":
                drv.update(ev_valid=1, ev_type=item[1], ev_locate=item[2], ev_ticker=item[3])
            elif item is not None and item[0] == "clear":
                drv["clear"] = 1
            elif item is not None and item[0] == "clear_r":
                drv.update(clear=1, ev_valid=1, ev_type=R, ev_locate=item[1], ev_ticker=item[2])
            self._drv = drv
            d.rst.value = drv["rst"]
            d.clear.value = drv["clear"]
            d.ev_valid.value = drv["ev_valid"]
            d.ev_type.value = drv["ev_type"]
            d.ev_locate.value = drv["ev_locate"]
            d.ev_ticker.value = drv["ev_ticker"]
            d.ev_code.value = rng.getrandbits(8)
            # cfg_regs: the price of the locate read in the cycle that just ended
            loc = _rd(d.base_rd_locate)
            d.base_rd_px.value = px_of(loc) if loc is not None else 0
            if self._rst_next and self.cycle >= 3:
                self._rst_next = 0

    def compare(self):
        d, m = self.dut, self.model
        c = m.cycle
        if not self.checking or c < 4:
            return
        err = self.errors.append
        en = _rd(d.cfg_enable)
        lo = _rd(d.cfg_locate)
        exp_en = sum(int(v) << i for i, v in enumerate(m.enable))
        exp_lo = sum(v << (16 * i) for i, v in enumerate(m.locate))
        if en != exp_en:
            err(f"cycle {c}: cfg_enable {en} expected {exp_en}")
        if lo != exp_lo:
            err(f"cycle {c}: cfg_locate {lo} expected {exp_lo}")
        lut = m.out_lut()
        lv = _rd(d.lut_wr_valid)
        if lv != (1 if lut else 0):
            err(f"cycle {c}: lut_wr_valid {lv} expected {1 if lut else 0}")
        elif lut:
            got = (_rd(d.lut_wr_locate), _rd(d.lut_wr_idx))
            self.lut_seen.append((c,) + got)
            if got != lut:
                err(f"cycle {c}: lut write {got} expected {lut}")
            if _rd(d.base_rd_locate) != lut[0]:
                err(f"cycle {c}: base_rd_locate {_rd(d.base_rd_locate)} expected {lut[0]}")
        base = m.out_base()
        bv = _rd(d.base_wr_valid)
        if bv != (1 if base else 0):
            err(f"cycle {c}: base_wr_valid {bv} expected {1 if base else 0}")
        elif base:
            got = (_rd(d.base_wr_idx), _rd(d.base_wr_px))
            self.base_seen.append((c,) + got)
            if got != base:
                err(f"cycle {c}: base write {got} expected {base}")
        for name, exp in (("dir_full_count", m.full_count), ("dir_dup_count", m.dup_count),
                          ("dir_missing_count", m.missing_count)):
            got = _rd(getattr(d, name))
            if got != exp:
                err(f"cycle {c}: {name} {got} expected {exp}")

    def check(self):
        assert not self.errors, "\n".join(self.errors[:10])


async def setup(dut, name, **kw):
    rng = random.Random(f"{SEED}-{name}")
    cocotb.log.info(f"{name}: SEED={SEED} N_SYMBOLS={N_SYMBOLS} N_WATCH={N_WATCH}")
    b = Bench(dut, rng, **kw)
    await b.start()
    for _ in range(3):
        await RisingEdge(dut.clk)
    return b


# ------------------------------------------------------------------------------- fit profile

@cocotb.test()
async def test_fit_each_entry(dut):
    """An R message for each watch ticker enables exactly that entry, with its locate."""
    b = await setup(dut, "fit_each")
    locs = [100 + 7 * i for i in range(N_WATCH)]
    order = list(range(N_WATCH))
    b.rng.shuffle(order)
    for i in order:
        b.r(f"W{i}", locs[i])
        b.r(f"X{i}", 5000 + i)          # not watched: nothing changes
        b.idle(b.rng.randrange(0, 3))
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) == (1 << N_WATCH) - 1 | 0
    for i in range(N_WATCH):
        assert (int(dut.cfg_locate.value) >> (16 * i)) & 0xFFFF == locs[i]
    assert int(dut.dir_dup_count.value) == 0 and int(dut.dir_missing_count.value) == 0
    assert not b.lut_seen and not b.base_seen           # the full-profile ports stay quiet


@cocotb.test()
async def test_fit_ticker_compare_is_exact(dut):
    """All 64 bits of the ticker are compared, including the padding."""
    b = await setup(dut, "fit_exact")
    base = ticker("AAPL")
    b.set_cfg(tickers=[base] + [ticker(f"W{i}") for i in range(1, N_WATCH)])
    for bit in range(64):
        b.ev(R, 900 + bit, base ^ (1 << bit))
    b.idle(2)
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) == 0
    b.ev(R, 77, base)
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) & 1 == 1


@cocotb.test()
async def test_fit_missing_count_on_first_add(dut):
    """A ticker that never appears stays disabled; the first A sets dir_missing_count."""
    if N_WATCH < 2:
        return
    b = await setup(dut, "fit_missing")
    for i in range(N_WATCH - 1):                        # the last ticker never appears
        b.r(f"W{i}", 10 + i)
    b.idle(3)
    b.ev(E, 10)                                         # not an Add: no count yet
    b.idle(2)
    await b.drain()
    assert int(dut.dir_missing_count.value) == 0
    b.ev(A, 10)
    await b.drain()
    b.check()
    assert int(dut.dir_missing_count.value) == 1
    assert int(dut.cfg_enable.value) == (1 << (N_WATCH - 1)) - 1
    # a late R enables the entry but the count was set once
    b.r(f"W{N_WATCH - 1}", 999)
    b.ev(F, 10)
    await b.drain()
    b.check()
    assert int(dut.dir_missing_count.value) == 1
    assert int(dut.cfg_enable.value) == (1 << N_WATCH) - 1


@cocotb.test()
async def test_fit_first_add_is_f_and_invalid_entries(dut):
    """F counts as an Add. An entry with cfg_watch_valid = 0 is not a watch entry: it is not
    enabled by its ticker and not counted as missing."""
    if N_WATCH < 2:
        return
    valid = [True] * N_WATCH
    valid[0] = False
    b = await setup(dut, "fit_valid", valid=valid)
    b.r("W0", 31)                                       # entry 0 is not valid
    b.r("W1", 32)
    b.ev(F, 32)
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) & 1 == 0
    assert int(dut.cfg_enable.value) >> 1 & 1 == 1
    assert int(dut.dir_missing_count.value) == N_WATCH - 2


@cocotb.test()
async def test_fit_duplicates(dut):
    """A second R for the same locate or the same ticker keeps the first entry and counts."""
    b = await setup(dut, "fit_dup")
    b.r("W0", 200)
    b.r("W0", 200)                                      # same locate again
    b.r("W0", 201)                                      # same ticker, another locate
    b.r("Z9", 200)                                      # a locate that is in use, other ticker
    b.idle(3)
    await b.drain()
    b.check()
    assert int(dut.dir_dup_count.value) == 3
    assert int(dut.cfg_locate.value) & 0xFFFF == 200
    assert int(dut.cfg_enable.value) == 1


@cocotb.test()
async def test_fit_two_entries_same_ticker(dut):
    """Two valid entries with the same ticker are both enabled by one R message."""
    if N_WATCH < 2:
        return
    tk = [ticker("SAME"), ticker("SAME")] + [ticker(f"W{i}") for i in range(2, N_WATCH)]
    b = await setup(dut, "fit_same", tickers=tk)
    b.r("SAME", 55)
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) & 3 == 3


@cocotb.test()
async def test_fit_r_in_the_middle_of_a_stream(dut):
    """R messages among other messages, back to back, are handled; others are ignored."""
    b = await setup(dut, "fit_mid")
    types = [A, E, F, S, D]
    for n in range(60):
        b.ev(b.rng.choice(types), b.rng.getrandbits(16), b.rng.getrandbits(64))
        if n % 7 == 3 and n // 7 < N_WATCH:
            b.r(f"W{n // 7}", 300 + n)
        if b.rng.random() < 0.3:
            b.idle(b.rng.randrange(1, 4))
    await b.drain()
    b.check()
    n_r = min(N_WATCH, (60 - 4) // 7 + 1)       # R messages sent: n = 3, 10, 17, ...
    assert int(dut.cfg_enable.value) == (1 << n_r) - 1


@cocotb.test()
async def test_fit_clear_and_refill(dut):
    """A clear forgets every entry and the first-Add flag; the same tickers can be refilled
    with other locates; the watch list is untouched; counters keep running."""
    b = await setup(dut, "fit_clear")
    for i in range(N_WATCH):
        b.r(f"W{i}", 40 + i)
    b.idle(2)
    b.ev(A, 40)
    b.r("W0", 40)                                       # a duplicate: counter is 1
    await b.drain()
    b.check()
    assert int(dut.dir_dup_count.value) == 1
    b.clr(2)
    b.idle(3)
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) == 0 and int(dut.cfg_locate.value) == 0
    assert int(dut.dir_dup_count.value) == 1
    n_back = max(1, N_WATCH - 1)
    for i in range(n_back):
        b.r(f"W{i}", 800 + i)
    b.ev(A, 800)                                        # the first Add of the new day
    await b.drain()
    b.check()
    assert int(dut.dir_missing_count.value) == N_WATCH - n_back
    assert int(dut.cfg_locate.value) & 0xFFFF == 800
    b.clr(1)                                            # a 1-cycle clear also clears
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) == 0


@cocotb.test()
async def test_clear_in_the_cycle_of_an_r_message(dut):
    """When clear and an R message are in the same cycle the R message is ignored."""
    b = await setup(dut, "clear_with_r")
    b.r("W0", 61)
    await b.drain()
    assert int(dut.cfg_enable.value) == 1
    b.q.append(("clear_r", 62, ticker("W0")))
    await b.drain()
    b.check()
    assert int(dut.cfg_enable.value) == 0 and int(dut.dir_dup_count.value) == 0
    b.set_cfg(watch_all=1)
    b.q.append(("clear_r", 63, ticker("W0")))
    b.idle(1)
    b.r("W0", 63)                                   # the ignored R left no trace: index 0
    await b.drain()
    b.check()
    assert b.lut_seen[-1][1:] == (63, 0)


# ------------------------------------------------------------------------------ full profile

@cocotb.test()
async def test_full_each_r_gets_the_next_index(dut):
    """R messages get indices 0, 1, 2, ...; lut and cfg_base writes follow the timing."""
    b = await setup(dut, "full_basic", watch_all=1)
    n = N_SYMBOLS if N_SYMBOLS < 40 else 40
    locs = b.rng.sample(range(1, 65536), n)
    for loc in locs:
        b.r(f"S{loc}", loc)
        b.idle(b.rng.randrange(0, 4))
    await b.drain()
    b.check()
    assert [(l, i) for (_, l, i) in b.lut_seen] == [(loc, i) for i, loc in enumerate(locs)]
    assert [(i, p) for (_, i, p) in b.base_seen] == [(i, px_of(loc)) for i, loc in enumerate(locs)]
    for (cl, _, _), (cb, _, _) in zip(b.lut_seen, b.base_seen):
        assert cb == cl + 2
    assert int(dut.cfg_enable.value) == 0               # the fit outputs stay quiet
    assert int(dut.dir_full_count.value) == 0 and int(dut.dir_dup_count.value) == 0
    assert int(dut.dir_missing_count.value) == 0


@cocotb.test()
async def test_full_back_to_back(dut):
    """One R message per cycle: the pipeline takes them all."""
    b = await setup(dut, "full_b2b", watch_all=1)
    n = min(N_SYMBOLS, 30)
    locs = b.rng.sample(range(1, 65536), n)
    for loc in locs:
        b.r(f"S{loc}", loc)
    await b.drain()
    b.check()
    assert len(b.lut_seen) == n and len(b.base_seen) == n


@cocotb.test()
async def test_full_duplicate_locate(dut):
    """A second R for a locate keeps the first index and counts in dir_dup_count; no write."""
    b = await setup(dut, "full_dup", watch_all=1)
    b.r("AAA", 1000)
    b.r("BBB", 1000)
    b.r("AAA", 1000)
    b.idle(1)
    b.r("CCC", 1001)
    b.r("CCC", 1001)
    await b.drain()
    b.check()
    if N_SYMBOLS >= 2:
        assert int(dut.dir_dup_count.value) == 3
    else:                                               # CCC finds the table full, twice
        assert int(dut.dir_dup_count.value) == 2 and int(dut.dir_full_count.value) == 2
    assert [(l, i) for (_, l, i) in b.lut_seen][:1] == [(1000, 0)]
    assert len(b.lut_seen) == (2 if N_SYMBOLS >= 2 else 1)


@cocotb.test()
async def test_full_more_r_than_symbols(dut):
    """When k reaches N_SYMBOLS the stock is not added and dir_full_count goes up; the stock
    that was refused counts as full again on a second R (it was never recorded)."""
    b = await setup(dut, "full_over", watch_all=1)
    locs = list(range(2000, 2000 + N_SYMBOLS + 5))
    for loc in locs:
        b.r("X", loc)
    b.r("X", locs[-1])
    b.r("X", locs[0])                                   # a real duplicate
    await b.drain()
    b.check()
    assert int(dut.dir_full_count.value) == 6
    assert int(dut.dir_dup_count.value) == 1
    assert len(b.lut_seen) == N_SYMBOLS
    assert max(i for (_, _, i) in b.lut_seen) == N_SYMBOLS - 1


@cocotb.test()
async def test_full_r_in_the_middle_of_a_stream(dut):
    """R messages among Add messages; the first Add does not set the missing count."""
    b = await setup(dut, "full_mid", watch_all=1)
    n = 0
    for k in range(80):
        b.ev(b.rng.choice([A, F, E, D]), b.rng.getrandbits(16), b.rng.getrandbits(64))
        if k % 5 == 2 and n < N_SYMBOLS:
            b.r("M", 3000 + n)
            n += 1
    await b.drain()
    b.check()
    assert int(dut.dir_missing_count.value) == 0


@cocotb.test()
async def test_full_clear_and_refill(dut):
    """A clear restarts k at 0 and forgets the seen locates; the same locates come back with
    new indices; writes that were still in the pipeline are not made."""
    b = await setup(dut, "full_clear", watch_all=1)
    for loc in (11, 12, 13):
        b.r("A", loc)
    b.idle(1)
    await b.drain()
    b.check()
    first = len(b.lut_seen)
    b.clr(2)
    b.idle(2)
    for loc in (13, 12, 11):
        b.r("A", loc)
    await b.drain()
    b.check()
    assert [(l, i) for (_, l, i) in b.lut_seen[first:]] == [(13, 0), (12, 1), (11, 2)][:len(b.lut_seen) - first]
    assert int(dut.dir_dup_count.value) == 0
    # a clear two cycles after an R: the lut write is made (cycle t+1), the cfg_base write not
    b.clr(2)
    b.idle(1)
    b.r("A", 21)
    b.idle(1)
    b.clr(1)
    await b.drain()
    b.check()
    b.r("A", 21)                                        # forgotten: new index 0 again
    await b.drain()
    b.check()
    assert b.lut_seen[-1][1:] == (21, 0)


@cocotb.test()
async def test_reset_clears_counters_and_state(dut):
    """Reset zeroes the counters, k and the seen set; a clear leaves the counters alone."""
    b = await setup(dut, "reset", watch_all=1)
    for loc in range(1, N_SYMBOLS + 3):
        b.r("A", loc)
    b.r("A", 1)
    await b.drain()
    b.check()
    assert int(dut.dir_full_count.value) == 2 and int(dut.dir_dup_count.value) == 1
    b.clr(2)
    await b.drain()
    b.check()
    assert int(dut.dir_full_count.value) == 2
    await b.reset()
    b.check()
    assert int(dut.dir_full_count.value) == 0 and int(dut.dir_dup_count.value) == 0
    b.r("A", 1)
    await b.drain()
    b.check()
    assert b.lut_seen[-1][1:] == (1, 0)


@cocotb.test(skip=cocotb.SIM_NAME.lower().startswith("verilator"))
async def test_counters_saturate(dut):
    """The counters stop at 0xFFFFFFFF. Forces values into them: Icarus only."""
    b = await setup(dut, "saturate", watch_all=1)
    for loc in range(1, N_SYMBOLS + 1):
        b.r("A", loc)
    await b.drain()
    b.checking = False
    dut.dir_full_count.value = MASK32 - 1
    dut.dir_dup_count.value = MASK32 - 1
    await RisingEdge(dut.clk)
    await RisingEdge(dut.clk)
    b.model.full_count = b.model.dup_count = MASK32 - 1
    b.checking = True
    for _ in range(3):
        b.r("A", 60000)             # a full table: full count
        b.r("A", 1)                 # a duplicate
    await b.drain()
    b.check()
    assert int(dut.dir_full_count.value) == MASK32
    assert int(dut.dir_dup_count.value) == MASK32


# ------------------------------------------------------------------------------------ random

async def random_run(dut, name, watch_all, cycles=3000):
    rng = random.Random(f"{SEED}-{name}")
    tick = [ticker(f"T{i}") for i in range(N_WATCH)]
    valid = [rng.random() < 0.8 for _ in range(N_WATCH)]
    b = await setup(dut, name, watch_all=watch_all, tickers=tick, valid=valid)
    locs = rng.sample(range(1, 65536), N_SYMBOLS * 2 + 4)
    for n in range(cycles):
        p = rng.random()
        if p < 0.08:
            b.clr(rng.choice([1, 2, 2]))
        elif p < 0.35:
            name_ = rng.choice([f"T{rng.randrange(N_WATCH)}", "OTHER"])
            b.r(name_, rng.choice(locs))
        elif p < 0.7:
            b.ev(rng.choice(OTHER_TYPES), rng.choice(locs), rng.getrandbits(64))
        else:
            b.idle(rng.randrange(1, 3))
        if n % 700 == 699:
            await b.drain()
            await b.reset()
    await b.drain()
    b.check()


@cocotb.test()
async def test_random_fit(dut):
    """Random events, clears and resets against the model, fit profile."""
    await random_run(dut, "rand_fit", 0)


@cocotb.test()
async def test_random_full(dut):
    """Random events, clears and resets against the model, full profile."""
    await random_run(dut, "rand_full", 1)
