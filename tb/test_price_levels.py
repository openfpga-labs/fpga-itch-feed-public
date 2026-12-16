"""cocotb tests for rtl/price_levels.sv (docs/design_order_book.md, section 5).

The expected behaviour comes from a small Python model: per stock and side a
dictionary of totals per tick, best bid = highest tick, best ask = lowest tick,
the window and sub-tick rules of the design document. The caller gives the base
(price of tick 0) with every request; the tests use one fixed base per stock.
Set SEED=<n> to reproduce a random run; WINDOW_LOG2=<n> and N_SYMBOLS=<n>
(Makefile) change the window size and the number of stocks.
"""
import os
import random
from dataclasses import dataclass

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

SEED = int(os.environ.get("SEED", "1"))
WINDOW_LOG2 = int(os.environ.get("WINDOW_LOG2", "6"))
N_SYMBOLS = int(os.environ.get("N_SYMBOLS", "4"))
TICK = int(os.environ.get("TICK", "100"))
WINDOW = 1 << WINDOW_LOG2
SYM_W = max(1, (N_SYMBOLS - 1).bit_length())
SWEEP = 1 << (SYM_W + 1 + WINDOW_LOG2 - 5)
ADD, SUB = 0, 1
SELL, BUY = 0, 1
MAX32 = 0xFFFFFFFF
LAT_ACCEPTED, LAT_REJECTED = 16, 5
EMPTY = (0, 0, 0)


def new_rng(name):
    rng = random.Random(f"{SEED}-{name}")
    cocotb.log.info(f"{name}: SEED={SEED} WINDOW_LOG2={WINDOW_LOG2} N_SYMBOLS={N_SYMBOLS}")
    return rng


def base_of(sym):
    """Price of tick 0 of a stock. Stock 0 gets 99_600, so tick 4 is $10.00."""
    return 99_600 + sym * 40_000


def px(sym, off):
    return base_of(sym) + off * TICK


@dataclass
class Result:
    rejected: int
    subtick: int
    changed: int
    bid: tuple          # (valid, px, qty)
    ask: tuple
    counters: tuple     # (outside, subtick, underflow)


class Model:
    def __init__(self):
        self.levels = {}    # (sym, side) -> {tick: total}
        self.best = {}      # (sym, side) -> (valid, px, qty)
        self.outside = self.subtick = self.underflow = 0

    def op(self, op, sym, side, price, shares):
        base = base_of(sym)
        if price < base or (price - base) // TICK >= WINDOW:
            self.outside += 1
            return self._result(sym, 1, 0, 0)
        tick = (price - base) // TICK
        sub = int((price - base) % TICK != 0)
        lv = self.levels.setdefault((sym, side), {})
        cur = lv.get(tick, 0)
        if op == ADD:
            new = min(cur + shares, MAX32)
            self.subtick += sub
        elif shares >= cur:
            if shares > cur:
                self.underflow += 1
            new = 0
        else:
            new = cur - shares
        if new:
            lv[tick] = new
        else:
            lv.pop(tick, None)
        if lv:
            t = max(lv) if side == BUY else min(lv)
            best = (1, base + t * TICK, lv[t])
        else:
            best = EMPTY
        changed = int(best != self.best.get((sym, side), EMPTY))
        self.best[(sym, side)] = best
        return self._result(sym, 0, sub, changed)

    def _result(self, sym, rejected, sub, changed):
        return Result(rejected, sub, changed,
                      self.best.get((sym, BUY), EMPTY), self.best.get((sym, SELL), EMPTY),
                      (self.outside, self.subtick, self.underflow))


class Driver:
    """One request at a time. Signals are read just after each clock edge."""

    def __init__(self, dut):
        self.dut = dut
        self.ticks = 0

    async def start(self):
        d = self.dut
        d.clear.value = 0
        d.rst.value = 1
        d.req_valid.value = 0
        d.req_op.value = 0
        d.req_sym.value = 0
        d.req_side.value = 0
        d.req_price.value = 0
        d.req_shares.value = 0
        d.req_base.value = 0
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await self.tick()
        d.rst.value = 0
        await self.tick()

    async def reset(self):
        d = self.dut
        d.clear.value = 0
        d.rst.value = 1
        for _ in range(3):
            await self.tick()
        d.rst.value = 0
        await self.tick()

    async def tick(self):
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")
        self.ticks += 1

    async def request(self, op, sym, side, price, shares):
        d = self.dut
        while int(d.req_ready.value) != 1:
            await self.tick()
        d.req_valid.value = 1
        d.req_op.value = op
        d.req_sym.value = sym
        d.req_side.value = side
        d.req_price.value = price
        d.req_shares.value = shares
        d.req_base.value = base_of(sym)
        t0 = self.ticks
        await self.tick()
        d.req_valid.value = 0
        while int(d.rsp_valid.value) != 1:
            await self.tick()
        return self.snapshot(), self.ticks - t0

    def snapshot(self):
        d = self.dut
        return Result(
            int(d.rsp_rejected.value), int(d.rsp_subtick.value), int(d.rsp_bbo_changed.value),
            (int(d.rsp_bid_valid.value), int(d.rsp_bid_px.value), int(d.rsp_bid_qty.value)),
            (int(d.rsp_ask_valid.value), int(d.rsp_ask_px.value), int(d.rsp_ask_qty.value)),
            (int(d.outside_count.value), int(d.subtick_count.value), int(d.underflow_count.value)))


async def setup(dut):
    drv = Driver(dut)
    await drv.start()
    return drv


async def check(drv, model, op, sym, side, price, shares):
    exp = model.op(op, sym, side, price, shares)
    got, ticks = await drv.request(op, sym, side, price, shares)
    assert got == exp, (f"op={op} sym={sym} side={side} price={price} shares={shares}:\n"
                        f" got {got}\n exp {exp}")
    want = LAT_REJECTED if exp.rejected else LAT_ACCEPTED
    assert ticks == want, f"latency {ticks} cycles, expected {want}"
    return got


# ---------------------------------------------------------------------- tests
@cocotb.test()
async def test_reset_and_sweep(dut):
    """After reset: not ready during the sweep, then no best prices and zero counters."""
    drv = await setup(dut)
    await drv.reset()
    assert int(dut.req_ready.value) == 0, "ready during the sweep"
    t0 = drv.ticks
    while int(dut.req_ready.value) != 1:
        await drv.tick()
        assert drv.ticks - t0 <= SWEEP + 3, "sweep did not finish"
    s = drv.snapshot()
    assert s.bid == EMPTY and s.ask == EMPTY and s.counters == (0, 0, 0)


@cocotb.test()
async def test_worked_example(dut):
    """The bid and ask sequence of docs/design_order_book.md, section 7 (levels only)."""
    drv = await setup(dut)
    m = Model()
    r = await check(drv, m, ADD, 0, BUY, 100000, 500)
    assert r.bid == (1, 100000, 500) and r.ask == EMPTY and r.changed == 1
    r = await check(drv, m, ADD, 0, BUY, 100000, 300)
    assert r.bid == (1, 100000, 800) and r.changed == 1
    r = await check(drv, m, ADD, 0, BUY, 99900, 200)
    assert r.bid == (1, 100000, 800) and r.changed == 0
    r = await check(drv, m, SUB, 0, BUY, 100000, 100)
    assert r.bid == (1, 100000, 700) and r.changed == 1
    r = await check(drv, m, SUB, 0, BUY, 100000, 500)
    assert r.bid == (1, 100000, 200) and r.changed == 1
    r = await check(drv, m, SUB, 0, BUY, 100000, 200)
    assert r.bid == (1, 99900, 200) and r.changed == 1
    r = await check(drv, m, ADD, 0, SELL, 100500, 300)
    assert r.ask == (1, 100500, 300) and r.changed == 1
    r = await check(drv, m, ADD, 0, BUY, 100050, 50)
    assert r.subtick == 1 and r.bid == (1, 100000, 50) and r.changed == 1
    assert r.counters == (0, 1, 0)


@cocotb.test()
async def test_best_prices_and_changes(dut):
    """Best bid is the highest buy price, best ask the lowest sell price."""
    drv = await setup(dut)
    m = Model()
    r = await check(drv, m, ADD, 0, BUY, px(0, 10), 100)
    assert r.bid == (1, px(0, 10), 100) and r.ask == EMPTY and r.changed == 1
    r = await check(drv, m, ADD, 0, SELL, px(0, 12), 50)
    assert r.ask == (1, px(0, 12), 50) and r.changed == 1
    r = await check(drv, m, ADD, 0, BUY, px(0, 11), 30)                 # better bid
    assert r.bid == (1, px(0, 11), 30) and r.changed == 1
    r = await check(drv, m, ADD, 0, BUY, px(0, 9), 70)                  # worse bid: no change
    assert r.bid == (1, px(0, 11), 30) and r.changed == 0
    r = await check(drv, m, ADD, 0, SELL, px(0, 13), 10)                # worse ask: no change
    assert r.changed == 0
    r = await check(drv, m, ADD, 0, SELL, px(0, 11), 5)                 # better ask, crosses the bid
    assert r.ask == (1, px(0, 11), 5) and r.changed == 1


@cocotb.test()
async def test_quantity_changes_at_best(dut):
    """Shares added or removed at the best price change the reported quantity."""
    drv = await setup(dut)
    m = Model()
    await check(drv, m, ADD, 0, BUY, px(0, 10), 100)
    r = await check(drv, m, ADD, 0, BUY, px(0, 10), 50)                 # same tick: total 150
    assert r.bid == (1, px(0, 10), 150) and r.changed == 1
    r = await check(drv, m, SUB, 0, BUY, px(0, 10), 40)
    assert r.bid == (1, px(0, 10), 110) and r.changed == 1
    r = await check(drv, m, SUB, 0, BUY, px(0, 10), 110)                # tick empty, side empty
    assert r.bid == EMPTY and r.changed == 1


@cocotb.test()
async def test_best_moves_when_tick_empties(dut):
    """When the best tick empties, the next best tick takes over."""
    drv = await setup(dut)
    m = Model()
    for off, q in [(10, 10), (12, 20), (11, 30), (8, 40)]:
        await check(drv, m, ADD, 0, BUY, px(0, off), q)
        await check(drv, m, ADD, 0, SELL, px(0, off + 4), q)
    r = await check(drv, m, SUB, 0, BUY, px(0, 12), 20)                 # best bid empties
    assert r.bid == (1, px(0, 11), 30)
    r = await check(drv, m, SUB, 0, BUY, px(0, 11), 30)
    assert r.bid == (1, px(0, 10), 10)
    r = await check(drv, m, SUB, 0, SELL, px(0, 12), 40)                # best ask empties
    assert r.ask == (1, px(0, 14), 10)
    for off in (10, 8):
        r = await check(drv, m, SUB, 0, BUY, px(0, off), 999)           # remove everything else
    assert r.bid == EMPTY


@cocotb.test()
async def test_word_boundaries(dut):
    """The best price moves between bitmap words of 32 ticks."""
    drv = await setup(dut)
    m = Model()
    for off in (5, 31, 32, WINDOW - 1):
        await check(drv, m, ADD, 0, BUY, px(0, off), off + 1)
        await check(drv, m, ADD, 0, SELL, px(0, off), off + 1)
    for off in (WINDOW - 1, 32, 31, 5):                                 # bid falls word to word
        r = await check(drv, m, SUB, 0, BUY, px(0, off), WINDOW + 1)
    assert r.bid == EMPTY
    for off in (5, 31, 32, WINDOW - 1):                                 # ask rises word to word
        r = await check(drv, m, SUB, 0, SELL, px(0, off), WINDOW + 1)
    assert r.ask == EMPTY


@cocotb.test()
async def test_window_edges(dut):
    """Ticks 0 and WINDOW-1 are accepted; one tick below or beyond is rejected and counted."""
    drv = await setup(dut)
    m = Model()
    r = await check(drv, m, ADD, 0, BUY, px(0, 0), 5)
    assert r.rejected == 0
    r = await check(drv, m, ADD, 0, SELL, px(0, WINDOW - 1), 5)
    assert r.rejected == 0
    r = await check(drv, m, ADD, 0, SELL, px(0, WINDOW), 5)
    assert r.rejected == 1 and r.counters == (1, 0, 0)
    r = await check(drv, m, ADD, 0, BUY, px(0, -1), 5)
    assert r.rejected == 1
    r = await check(drv, m, ADD, 0, BUY, 0, 5)                          # far below the base
    assert r.rejected == 1
    r = await check(drv, m, ADD, 0, BUY, MAX32, 5)                      # far above the window
    assert r.rejected == 1
    r = await check(drv, m, SUB, 0, SELL, px(0, WINDOW), 5)             # SUB is checked the same way
    assert r.rejected == 1 and r.counters[0] == 5
    assert r.bid == (1, px(0, 0), 5) and r.ask == (1, px(0, WINDOW - 1), 5)   # nothing changed


@cocotb.test()
async def test_subtick(dut):
    """A price between two ticks is added to the tick below, and reported at that tick."""
    drv = await setup(dut)
    m = Model()
    r = await check(drv, m, ADD, 0, BUY, px(0, 10) + 50, 20)
    assert r.subtick == 1 and r.bid == (1, px(0, 10), 20) and r.counters == (0, 1, 0)
    r = await check(drv, m, ADD, 0, BUY, px(0, 10), 5)                  # exact tick: same total
    assert r.subtick == 0 and r.bid == (1, px(0, 10), 25)
    r = await check(drv, m, SUB, 0, BUY, px(0, 10) + 99, 20)            # a SUB at a sub-tick price
    assert r.subtick == 1 and r.bid == (1, px(0, 10), 5) and r.counters == (0, 1, 0)


@cocotb.test()
async def test_underflow(dut):
    """Removing more shares than a tick holds empties it and is counted."""
    drv = await setup(dut)
    m = Model()
    await check(drv, m, ADD, 0, BUY, px(0, 10), 10)
    r = await check(drv, m, SUB, 0, BUY, px(0, 10), 25)
    assert r.counters[2] == 1 and r.bid == EMPTY
    r = await check(drv, m, SUB, 0, BUY, px(0, 11), 5)                  # tick never existed
    assert r.counters[2] == 2 and r.changed == 0


@cocotb.test()
async def test_both_sides_independent(dut):
    """The same price on both sides keeps separate totals."""
    drv = await setup(dut)
    m = Model()
    await check(drv, m, ADD, 0, BUY, px(0, 10), 10)
    await check(drv, m, ADD, 0, SELL, px(0, 10), 20)
    r = await check(drv, m, SUB, 0, BUY, px(0, 10), 4)
    assert r.bid == (1, px(0, 10), 6) and r.ask == (1, px(0, 10), 20)


@cocotb.test()
async def test_saturating_quantity(dut):
    """A tick total stops at 0xFFFFFFFF instead of wrapping."""
    drv = await setup(dut)
    m = Model()
    await check(drv, m, ADD, 0, BUY, px(0, 10), MAX32 - 5)
    r = await check(drv, m, ADD, 0, BUY, px(0, 10), 100)
    assert r.bid == (1, px(0, 10), MAX32)


@cocotb.test()
async def test_symbols_independent(dut):
    """Stocks do not see each other's levels, windows or best prices."""
    if N_SYMBOLS < 2:
        return
    drv = await setup(dut)
    m = Model()
    await check(drv, m, ADD, 0, BUY, px(0, 10), 100)
    await check(drv, m, ADD, 1, BUY, px(1, 10), 7)
    await check(drv, m, ADD, 1, SELL, px(1, 12), 9)
    r = await check(drv, m, SUB, 0, BUY, px(0, 10), 100)                # stock 0 empties
    assert r.bid == EMPTY and r.ask == EMPTY
    r = await check(drv, m, ADD, 1, BUY, px(1, 11), 3)                  # stock 1 untouched by it
    assert r.bid == (1, px(1, 11), 3) and r.ask == (1, px(1, 12), 9)
    r = await check(drv, m, ADD, 1, BUY, px(0, 10), 3)                  # stock 0's price is below stock 1's base
    assert r.rejected == 1


@cocotb.test()
async def test_random_against_model(dut):
    """Random operations on all stocks, including rejected and sub-tick prices."""
    rng = new_rng("random")
    drv = await setup(dut)
    m = Model()
    saw = dict(reject=0, move=0, under=0, sub=0, empty=0)
    for i in range(6000):
        sym = rng.randrange(N_SYMBOLS)
        side = rng.choice([BUY, SELL])
        op = ADD if rng.random() < 0.55 else SUB
        live = list(m.levels.get((sym, side), {}))
        kind = rng.random()
        if op == SUB and live and kind < 0.7:
            off = rng.choice(live)                                       # remove from a live tick
        elif kind < 0.9:
            off = rng.choice([3, 4, 5, 6, 7]) + 8 * rng.randrange(WINDOW // 8)   # a few busy ticks
        elif kind < 0.97:
            off = rng.randrange(WINDOW)
        else:
            off = rng.choice([-2, -1, WINDOW, WINDOW + 1])               # outside the window
        price = px(sym, off)
        if rng.random() < 0.05 and price >= base_of(sym):
            price += rng.randint(1, TICK - 1)
        shares = rng.randint(1, 100)
        r = await check(drv, m, op, sym, side, price, shares)
        saw["reject"] += r.rejected
        saw["move"] += r.changed
        saw["sub"] += r.subtick
        saw["empty"] += int(r.bid == EMPTY or r.ask == EMPTY)
    saw["under"] = m.underflow
    cocotb.log.info(f"random coverage: {saw}")
    assert all(saw.values()), saw


@cocotb.test()
async def test_reset_clears_levels(dut):
    """Reset forgets every level, including totals still sitting in the quantity RAM."""
    drv = await setup(dut)
    m = Model()
    await check(drv, m, ADD, 0, BUY, px(0, 10), 777)
    await check(drv, m, ADD, 0, SELL, px(0, 13), 888)
    await check(drv, m, ADD, 0, BUY, px(0, 3) + 3, 10)                  # sub-tick, counted
    await check(drv, m, ADD, 0, BUY, px(0, WINDOW), 10)                 # rejected, counted
    await drv.reset()
    while int(dut.req_ready.value) != 1:
        await drv.tick()
    m = Model()
    s = drv.snapshot()
    assert s.bid == EMPTY and s.ask == EMPTY and s.counters == (0, 0, 0)
    r = await check(drv, m, ADD, 0, BUY, px(0, 10), 5)                  # must not see the old 777
    assert r.bid == (1, px(0, 10), 5)
    r = await check(drv, m, ADD, 0, SELL, px(0, 13), 6)
    assert r.ask == (1, px(0, 13), 6)
