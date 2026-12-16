"""cocotb tests for rtl/order_book_tob.sv (docs/design_order_book.md, section 6).

The expected behaviour comes from a Python model of the whole book: an order table
with sets of two ways, the levels model of test_price_levels.py, and the rules per
message of section 6.2. Messages are sent as itch_msg_t, the way the parser gives
them; the bbo_t outputs are compared one by one, and so are the counters.
Set SEED=<n> to reproduce a random run; N_SYMBOLS, WINDOW_LOG2 and SETS_LOG2
(Makefile) change the sizes.
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from model.itch_messages import pack_struct
from test_price_levels import (ADD, BUY, EMPTY, N_SYMBOLS, SELL, SUB, TICK, WINDOW,
                               Model as LevelsModel, base_of, px)

SEED = int(os.environ.get("SEED", "1"))
SETS_LOG2 = int(os.environ.get("SETS_LOG2", "4"))
WAYS = int(os.environ.get("WAYS", "2"))
HASHED = int(os.environ.get("HASHED", "0"))
NSETS = 1 << SETS_LOG2
REFN = max(64, NSETS * WAYS * 2)      # random order references: enough to fill sets and overflow
LOCATE0 = 100          # stock locate of watchlist entry 0; entry n has LOCATE0 + n


def new_rng(name):
    rng = random.Random(f"{SEED}-{name}")
    cocotb.log.info(f"{name}: SEED={SEED} N_SYMBOLS={N_SYMBOLS} SETS_LOG2={SETS_LOG2}")
    return rng


def same_set_refs(n, start=3):
    """n different order references that map to one set of the order table."""
    def set_of(ref):
        if HASHED:
            ref = ref ^ (ref >> SETS_LOG2) ^ (ref >> (2 * SETS_LOG2))
        return ref & (NSETS - 1)
    out, k = [start], 1
    while len(out) < n:
        cand = start + k * NSETS
        k += 1
        if set_of(cand) == set_of(start):
            out.append(cand)
    return out


class BookModel:
    def __init__(self):
        self.sets = {}                  # set index -> {ref: (side, price, shares)}
        self.lv = LevelsModel()
        self.miss = self.full = self.dup = self.tbl_under = 0

    # order_table
    def _set(self, ref):
        if HASHED:
            ref = ref ^ (ref >> SETS_LOG2) ^ (ref >> (2 * SETS_LOG2))
        return self.sets.setdefault(ref & (NSETS - 1), {})

    def insert(self, ref, side, price, shares):
        s = self._set(ref)
        if ref in s:
            old = s[ref]
            s[ref] = (side, price, shares)
            self.dup += 1
            return "dup", old
        if len(s) >= WAYS:
            self.full += 1
            return "full", None
        s[ref] = (side, price, shares)
        return "ok", None

    def delete(self, ref):
        return self._set(ref).pop(ref, None)

    def reduce(self, ref, shares):
        s = self._set(ref)
        e = s.get(ref)
        if e is None:
            return None
        side, price, have = e
        if shares >= have:
            if shares > have:
                self.tbl_under += 1
            del s[ref]
            return side, price, have, 0
        s[ref] = (side, price, have - shares)
        return side, price, have, have - shares

    # the rules of section 6.2; returns the expected bbo_t, or None
    def process(self, t, sym, ref=0, nref=0, side=0, price=0, shares=0):
        chg = False

        def lvl(op, side_, price_, shares_):
            nonlocal chg
            r = self.lv.op(op, sym, side_, price_, shares_)
            chg = chg or bool(r.changed)
            return r

        def add_new(ins_ref, side_):
            st, old = self.insert(ins_ref, side_, price, shares)
            if st == "full":
                return
            if st == "dup":
                lvl(SUB, old[0], old[1], old[2])
            if lvl(ADD, side_, price, shares).rejected:
                self.delete(ins_ref)

        if t in "AF":
            add_new(ref, side)
        elif t == "D":
            e = self.delete(ref)
            if e is None:
                self.miss += 1
                return None
            lvl(SUB, e[0], e[1], e[2])
        elif t in "ECX":
            e = self.reduce(ref, shares)
            if e is None:
                self.miss += 1
                return None
            lvl(SUB, e[0], e[1], e[2] - e[3])
        elif t == "U":
            e = self.delete(ref)
            if e is None:
                self.miss += 1
                return None
            lvl(SUB, e[0], e[1], e[2])
            add_new(nref, e[0])
        else:
            return None
        if not chg:
            return None
        best = self.lv.best
        return (LOCATE0 + sym, best.get((sym, BUY), EMPTY), best.get((sym, SELL), EMPTY))

    def counters(self):
        o, s, u = self.lv.outside, self.lv.subtick, self.lv.underflow
        return (self.miss, self.full, self.dup, self.tbl_under, o, s, u)


def unpack_bbo(v):
    return ((v >> 130) & 0xFFFF,
            ((v >> 1) & 1, (v >> 98) & 0xFFFFFFFF, (v >> 66) & 0xFFFFFFFF),
            (v & 1, (v >> 34) & 0xFFFFFFFF, (v >> 2) & 0xFFFFFFFF))


class Bench:
    """Sends one message at a time and collects the bbo_t outputs."""

    def __init__(self, dut, seed_name="bench"):
        self.dut = dut
        self.ticks = 0
        self.got = []
        self.stall = False
        self.hold = False       # m_bbo_ready held low
        self.rng = random.Random(f"{SEED}-{seed_name}-ready")

    async def start(self):
        d = self.dut
        d.clear.value = 0
        d.rst.value = 1
        d.s_msg_valid.value = 0
        d.s_msg.value = 0
        d.s_sym.value = 0
        d.m_bbo_ready.value = 0
        d.cfg_base.value = sum(base_of(n) << (32 * n) for n in range(N_SYMBOLS))
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await self.tick()
        d.rst.value = 0
        await self.tick()
        cocotb.start_soon(self.monitor())

    async def tick(self):
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")
        self.ticks += 1

    async def monitor(self):
        d = self.dut
        while True:
            await RisingEdge(d.clk)
            await Timer(1, unit="ns")
            ready = 0 if (self.hold or (self.stall and self.rng.random() < 0.7)) else 1
            d.m_bbo_ready.value = ready
            if int(d.m_bbo_valid.value) and ready:
                self.got.append(unpack_bbo(int(d.m_bbo.value)))

    async def send(self, t, sym, ref=0, nref=0, side=0, price=0, shares=0):
        """Send one message; return the cycles the controller needed for it."""
        d = self.dut
        d.s_msg.value = pack_struct(dict(msg_type=ord(t), stock_locate=LOCATE0 + sym,
                                         order_ref=ref, new_order_ref=nref, side=side,
                                         shares=shares, price=price))
        d.s_sym.value = sym
        d.s_msg_valid.value = 1
        while True:
            ready = int(d.s_msg_ready.value)
            await self.tick()
            if ready:
                break
        d.s_msg_valid.value = 0
        t0 = self.ticks
        while int(d.s_msg_ready.value) != 1:
            await self.tick()
        return self.ticks - t0

    def counters(self):
        d = self.dut
        return tuple(int(x.value) for x in (d.miss_count, d.table_full_count, d.dup_count,
                                            d.tbl_underflow_count, d.outside_count,
                                            d.subtick_count, d.lvl_underflow_count))


class Run:
    """A bench with its model; every message is checked as it goes."""

    def __init__(self, bench):
        self.b = bench
        self.m = BookModel()
        self.expected = []

    async def send(self, t, sym, **kw):
        exp = self.m.process(t, sym, **kw)
        if exp is not None:
            self.expected.append(exp)
        return await self.b.send(t, sym, **kw)

    async def finish(self):
        self.b.stall = False
        for _ in range(10):
            await self.b.tick()
        assert self.b.got == self.expected, (
            f"bbo outputs differ: got {len(self.b.got)}, expected {len(self.expected)}\n"
            f" first mismatch at {next((i for i, (g, e) in enumerate(zip(self.b.got, self.expected)) if g != e), None)}\n"
            f" got {self.b.got[-3:]}\n exp {self.expected[-3:]}")
        assert self.b.counters() == self.m.counters(), (
            f"counters differ: got {self.b.counters()}, expected {self.m.counters()}")


async def setup(dut, name="bench"):
    b = Bench(dut, name)
    await b.start()
    return Run(b)


# ---------------------------------------------------------------------- tests
@cocotb.test()
async def test_worked_example(dut):
    """The sequence of docs/design_order_book.md, section 7, through the whole book."""
    r = await setup(dut)
    await r.send("A", 0, ref=7001, side=BUY, price=100000, shares=500)
    await r.send("A", 0, ref=7002, side=BUY, price=100000, shares=300)
    await r.send("A", 0, ref=7003, side=BUY, price=99900, shares=200)       # no change
    await r.send("E", 0, ref=7002, shares=100)
    await r.send("D", 0, ref=7001)
    await r.send("X", 0, ref=7002, shares=200)                              # best moves down
    await r.send("A", 0, ref=7004, side=SELL, price=100500, shares=300)
    await r.send("A", 0, ref=7005, side=BUY, price=100050, shares=50)       # sub-tick
    await r.finish()
    assert r.b.got[0] == (LOCATE0, (1, 100000, 500), EMPTY)
    assert r.b.got[1] == (LOCATE0, (1, 100000, 800), EMPTY)
    assert r.b.got[2] == (LOCATE0, (1, 100000, 700), EMPTY)                 # message 3 gave none
    assert r.b.got[3] == (LOCATE0, (1, 100000, 200), EMPTY)
    assert r.b.got[4] == (LOCATE0, (1, 99900, 200), EMPTY)
    assert r.b.got[5] == (LOCATE0, (1, 99900, 200), (1, 100500, 300))
    assert r.b.got[6] == (LOCATE0, (1, 100000, 50), (1, 100500, 300))
    assert len(r.b.got) == 7 and r.b.counters() == (0, 0, 0, 0, 0, 1, 0)


@cocotb.test()
async def test_execution_with_price_uses_order_price(dut):
    """C removes shares at the order's own price; the trade price of the message is not used."""
    r = await setup(dut)
    await r.send("A", 0, ref=1, side=SELL, price=px(0, 10), shares=100)
    await r.send("C", 0, ref=1, price=px(0, 30), shares=40)                 # traded elsewhere
    await r.finish()
    assert r.b.got[-1] == (LOCATE0, EMPTY, (1, px(0, 10), 60))


@cocotb.test()
async def test_replace(dut):
    """U removes the old order and adds the new one on the same side."""
    r = await setup(dut)
    await r.send("A", 0, ref=10, side=BUY, price=px(0, 10), shares=100)
    await r.send("U", 0, ref=10, nref=11, price=px(0, 12), shares=70)
    await r.send("D", 0, ref=10)                                            # the old one is gone
    await r.send("D", 0, ref=11)
    await r.finish()
    assert r.b.got[1] == (LOCATE0, (1, px(0, 12), 70), EMPTY)
    assert r.b.got[-1] == (LOCATE0, EMPTY, EMPTY)
    assert r.b.counters()[0] == 1


@cocotb.test()
async def test_unknown_orders(dut):
    """D, E, C, X and U for an order that is not in the table are counted and change nothing."""
    r = await setup(dut)
    for t in "DECXU":
        await r.send(t, 0, ref=500, nref=501, price=px(0, 5), shares=10)
    await r.finish()
    assert r.b.got == [] and r.b.counters()[0] == 5


@cocotb.test()
async def test_ignored_types(dut):
    """Types the book does not use (S, R) are taken and ignored."""
    r = await setup(dut)
    for t in "SR":
        cycles = await r.send(t, 0)
        assert cycles == 0
    await r.finish()
    assert r.b.got == [] and r.b.counters() == (0,) * 7


@cocotb.test()
async def test_table_full_and_rejected_price(dut):
    """A full set drops the order; a rejected price removes the order from the table again."""
    r = await setup(dut)
    refs = same_set_refs(WAYS + 1)                                          # all in one set
    for ref in refs:
        await r.send("A", 0, ref=ref, side=BUY, price=px(0, 10), shares=10)
    await r.send("D", 0, ref=refs[-1])                                      # was dropped: a miss
    await r.send("A", 0, ref=20, side=BUY, price=px(0, WINDOW + 5), shares=10)   # outside the window
    await r.send("D", 0, ref=20)                                            # was removed again: a miss
    await r.finish()
    assert r.b.counters() == (2, 1, 0, 0, 1, 0, 0)


@cocotb.test()
async def test_duplicate_reference(dut):
    """The same reference again replaces the order and its shares leave the old price."""
    r = await setup(dut)
    await r.send("A", 0, ref=77, side=BUY, price=px(0, 10), shares=100)
    await r.send("A", 0, ref=77, side=SELL, price=px(0, 20), shares=30)
    await r.finish()
    assert r.b.got[-1] == (LOCATE0, EMPTY, (1, px(0, 20), 30))
    assert r.b.counters()[2] == 1


@cocotb.test()
async def test_stocks_independent(dut):
    """Each stock has its own window and best prices; the bbo_t carries its locate."""
    if N_SYMBOLS < 2:
        return
    r = await setup(dut)
    await r.send("A", 0, ref=1, side=BUY, price=px(0, 10), shares=5)
    await r.send("A", 1, ref=2, side=BUY, price=px(1, 10), shares=7)
    await r.send("A", 1, ref=3, side=SELL, price=px(1, 12), shares=9)
    await r.send("D", 0, ref=1)
    await r.finish()
    assert [g[0] for g in r.b.got] == [LOCATE0, LOCATE0 + 1, LOCATE0 + 1, LOCATE0]


@cocotb.test()
async def test_latency(dut):
    """Cycles the controller needs per message with the output always ready."""
    r = await setup(dut)
    for _ in range(40):                                                      # let the sweeps finish
        await r.b.tick()
    lat = {}
    lat["A"] = await r.send("A", 0, ref=1, side=BUY, price=px(0, 10), shares=100)
    lat["E"] = await r.send("E", 0, ref=1, shares=10)
    lat["U"] = await r.send("U", 0, ref=1, nref=2, price=px(0, 11), shares=50)
    lat["D"] = await r.send("D", 0, ref=2)
    lat["miss"] = await r.send("D", 0, ref=99)
    await r.finish()
    cocotb.log.info(f"cycles per message: {lat}")
    assert lat == EXPECTED_LATENCY, lat


EXPECTED_LATENCY = {"A": 26, "E": 26, "U": 51, "D": 26, "miss": 8}


@cocotb.test()
async def test_output_not_overwritten_while_waiting(dut):
    """A second change must wait while the first bbo_t has not been taken."""
    r = await setup(dut)
    b = r.b
    b.hold = True
    await r.send("A", 0, ref=1, side=BUY, price=px(0, 10), shares=100)     # output waits
    first = int(dut.m_bbo.value)
    task = cocotb.start_soon(r.send("A", 0, ref=2, side=BUY, price=px(0, 20), shares=50))
    for _ in range(60):
        await b.tick()
    assert int(dut.m_bbo_valid.value) == 1 and int(dut.m_bbo.value) == first, "waiting output changed"
    assert int(dut.s_msg_ready.value) == 0, "controller took the next message while blocked"
    assert len(b.got) == 0
    b.hold = False
    await task
    await r.finish()
    assert len(b.got) == 2 and b.got[0][1] == (1, px(0, 10), 100) and b.got[1][1] == (1, px(0, 20), 50)


@cocotb.test()
async def test_random_against_model(dut):
    """Random messages on all stocks, with output back-pressure, against the model."""
    rng = new_rng("random")
    r = await setup(dut, "random")
    r.b.stall = True
    live = []
    cover = dict(miss=0, full=0, dup=0, tunder=0, outside=0, sub=0)
    for i in range(3000):
        t = rng.choices("AFDECXUSR", [28, 5, 12, 12, 5, 12, 14, 4, 4])[0]
        if live and rng.random() < 0.6:
            ref, sym = rng.choice(live)             # an order seen before, of its own stock
        else:
            ref, sym = rng.randrange(1, REFN), rng.randrange(N_SYMBOLS)
        nref = rng.randrange(1, REFN)
        side = rng.choice([BUY, SELL])
        kind = rng.random()
        if kind < 0.85:
            off = rng.choice([3, 4, 5, 6, 7]) + 8 * rng.randrange(WINDOW // 8)
        elif kind < 0.95:
            off = rng.randrange(WINDOW)
        else:
            off = rng.choice([-2, WINDOW + 1])
        price = px(sym, off)
        if rng.random() < 0.05 and price >= base_of(sym):
            price += rng.randint(1, TICK - 1)
        shares = rng.randint(1, 120)
        await r.send(t, sym, ref=ref, nref=nref, side=side, price=price, shares=shares)
        if t in "AFU":
            live.append((nref if t == "U" else ref, sym))
            live = live[-30:]
    await r.finish()
    m = r.m
    cover.update(miss=m.miss, full=m.full, dup=m.dup, tunder=m.tbl_under,
                 outside=m.lv.outside, sub=m.lv.subtick)
    cocotb.log.info(f"random coverage: {cover}, {len(r.expected)} bbo outputs")
    if WAYS > 4:
        cover.pop("full")        # a wide table rarely fills here; order_table tests and the directed test cover it
    assert all(cover.values()), cover
    assert len(r.expected) > 100
