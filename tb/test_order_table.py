"""cocotb tests for rtl/order_table.sv.

The expected behaviour comes from a small Python model of a 2-way table with the
same policy as the RTL: an insert needs a free way in the set, a duplicate
reference is overwritten and counted, a reduce by too many shares removes the
order and counts an underflow. Set SEED=<n> to reproduce a random run;
SETS_LOG2, WAYS and HASHED (Makefile) change the table size, the ways per set
and the set index (docs/design_order_book.md section 4.1).
"""
import os
import random
from dataclasses import dataclass

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

SEED = int(os.environ.get("SEED", "1"))
SETS_LOG2 = int(os.environ.get("SETS_LOG2", "4"))
WAYS = int(os.environ.get("WAYS", "2"))
HASHED = int(os.environ.get("HASHED", "0"))
NSETS = 1 << SETS_LOG2
LOOKUP, INSERT, DELETE, REDUCE = 0, 1, 2, 3
SIDE_SELL, SIDE_BUY = 0, 1
MASK32 = 0xFFFFFFFF


def new_rng(name):
    rng = random.Random(f"{SEED}-{name}")
    cocotb.log.info(f"{name}: SEED={SEED} SETS_LOG2={SETS_LOG2} WAYS={WAYS} HASHED={HASHED}")
    return rng


def set_of(ref):
    """The set a reference maps to (design document section 4.1)."""
    h = ref ^ (ref >> SETS_LOG2) ^ (ref >> (2 * SETS_LOG2)) if HASHED else ref
    return h & (NSETS - 1)


def same_set(n, start=5):
    """n different references that map to the same set as `start`."""
    out, k = [start], 1
    while len(out) < n:
        cand = start + k * NSETS
        k += 1
        if set_of(cand) == set_of(start):
            out.append(cand)
    return out


@dataclass
class Rsp:
    found: int = 0
    overflow: int = 0
    side: int = 0
    price: int = 0
    shares: int = 0
    shares_new: int = 0
    dup: int = 0


class Model:
    """Reference behaviour: NSETS sets of up to WAYS orders, keyed by reference."""

    def __init__(self):
        self.sets = {}
        self.overflow = self.dup = self.underflow = 0

    def _set(self, ref):
        return self.sets.setdefault(set_of(ref), {})

    def op(self, op, ref, side=0, price=0, shares=0):
        s = self._set(ref)
        e = s.get(ref)
        r = Rsp()
        if e:
            r.side, r.price, r.shares = e
        if op == LOOKUP:
            r.found, r.shares_new = int(e is not None), r.shares
        elif op == INSERT:
            if e is not None:
                self.dup += 1
                s[ref] = (side, price, shares)
                r.found, r.shares_new, r.dup = 1, shares, 1
            elif len(s) < WAYS:
                s[ref] = (side, price, shares)
                r.found, r.shares_new = 1, shares
            else:
                self.overflow += 1
                r.overflow = 1
        elif op == DELETE:
            r.found = int(e is not None)
            s.pop(ref, None)
        elif op == REDUCE:
            r.found = int(e is not None)
            if e is not None:
                if shares >= e[2]:
                    if shares > e[2]:
                        self.underflow += 1
                    del s[ref]
                    r.shares_new = 0
                else:
                    s[ref] = (e[0], e[1], e[2] - shares)
                    r.shares_new = e[2] - shares
        return r


class Driver:
    """Issues one request at a time. Signals are sampled just after each clock
    edge, so what is read is what the DUT shows during that cycle."""

    def __init__(self, dut):
        self.dut = dut
        self.ticks = 0

    async def start(self):
        d = self.dut
        d.clear.value = 0
        d.rst.value = 1
        d.req_valid.value = 0
        d.req_op.value = 0
        d.req_ref.value = 0
        d.req_side.value = 0
        d.req_price.value = 0
        d.req_shares.value = 0
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await self.tick()
        d.rst.value = 0
        await self.tick()

    async def tick(self):
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")
        self.ticks += 1

    async def wait_ready(self):
        while int(self.dut.req_ready.value) != 1:
            await self.tick()

    async def request(self, op, ref, side=0, price=0, shares=0):
        """Drive one request and return (response, ticks from drive to response)."""
        d = self.dut
        await self.wait_ready()
        d.req_valid.value = 1
        d.req_op.value = op
        d.req_ref.value = ref
        d.req_side.value = side
        d.req_price.value = price
        d.req_shares.value = shares
        t0 = self.ticks
        await self.tick()               # accepted at this edge
        d.req_valid.value = 0
        while int(d.rsp_valid.value) != 1:
            await self.tick()
        rsp = Rsp(int(d.rsp_found.value), int(d.rsp_overflow.value), int(d.rsp_side.value),
                  int(d.rsp_price.value), int(d.rsp_shares.value), int(d.rsp_shares_new.value),
                  int(d.rsp_dup.value))
        return rsp, self.ticks - t0

    def counters(self):
        d = self.dut
        return int(d.overflow_count.value), int(d.dup_count.value), int(d.underflow_count.value)


async def setup(dut):
    drv = Driver(dut)
    await drv.start()
    return drv


async def check(drv, model, op, ref, side=0, price=0, shares=0):
    exp = model.op(op, ref, side, price, shares)
    got, ticks = await drv.request(op, ref, side, price, shares)
    assert got == exp, f"op={op} ref={ref:#x}: got {got}, expected {exp}"
    assert ticks == 7, f"response latency {ticks} cycles, expected 7"
    assert drv.counters() == (model.overflow, model.dup, model.underflow)
    return got


# ---------------------------------------------------------------------- tests
@cocotb.test()
async def test_reset_sweep(dut):
    """After reset the table is cleared by a sweep: busy, then empty."""
    drv = Driver(dut)
    dut.clear.value = 0
    dut.rst.value = 1
    dut.req_valid.value = 0
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    for _ in range(3):
        await drv.tick()
    dut.rst.value = 0
    await drv.tick()
    busy_cycles = 0
    while int(dut.busy.value) == 1:
        assert int(dut.req_ready.value) == 0
        busy_cycles += 1
        await drv.tick()
    assert busy_cycles >= NSETS - 2, f"sweep took {busy_cycles} cycles for {NSETS} sets"
    assert busy_cycles <= NSETS + 2
    m = Model()
    for ref in range(NSETS * 3):
        await check(drv, m, LOOKUP, ref)
    assert drv.counters() == (0, 0, 0)


@cocotb.test()
async def test_basic_operations(dut):
    """Insert, lookup, reduce, delete on one order."""
    drv = await setup(dut)
    m = Model()
    ref = 0x1A4C7
    await check(drv, m, LOOKUP, ref)                                    # not found
    await check(drv, m, INSERT, ref, SIDE_BUY, 1502500, 100)
    r = await check(drv, m, LOOKUP, ref)
    assert (r.found, r.side, r.price, r.shares) == (1, SIDE_BUY, 1502500, 100)
    r = await check(drv, m, REDUCE, ref, shares=40)
    assert (r.shares, r.shares_new) == (100, 60)
    r = await check(drv, m, REDUCE, ref, shares=60)                     # exactly all
    assert (r.shares, r.shares_new) == (60, 0)
    await check(drv, m, LOOKUP, ref)                                    # gone
    await check(drv, m, INSERT, ref, SIDE_SELL, 99, 5)
    r = await check(drv, m, DELETE, ref)
    assert (r.found, r.side, r.price, r.shares) == (1, SIDE_SELL, 99, 5)
    await check(drv, m, DELETE, ref)                                    # already gone
    assert drv.counters() == (0, 0, 0)


@cocotb.test()
async def test_same_set_fills_every_way_and_overflows(dut):
    """WAYS orders fit in one set, the next one overflows, deleting frees a way."""
    drv = await setup(dut)
    m = Model()
    refs = same_set(WAYS + 1)
    for i, ref in enumerate(refs[:WAYS]):
        r = await check(drv, m, INSERT, ref, SIDE_BUY if i % 2 == 0 else SIDE_SELL, 10 * (i + 1), i + 1)
        assert (r.found, r.overflow) == (1, 0)
    extra = refs[WAYS]
    r = await check(drv, m, INSERT, extra, SIDE_BUY, 999, 3)
    assert (r.found, r.overflow) == (0, 1)
    await check(drv, m, LOOKUP, extra)                                  # was not stored
    for i, ref in enumerate(refs[:WAYS]):
        assert (await check(drv, m, LOOKUP, ref)).price == 10 * (i + 1)
    await check(drv, m, DELETE, refs[0])
    r = await check(drv, m, INSERT, extra, SIDE_BUY, 999, 3)
    assert (r.found, r.overflow) == (1, 0)
    assert (await check(drv, m, LOOKUP, extra)).price == 999
    for i in range(1, WAYS):                                            # the others are untouched
        assert (await check(drv, m, LOOKUP, refs[i])).price == 10 * (i + 1)
    assert drv.counters()[0] == 1


@cocotb.test()
async def test_duplicate_and_underflow(dut):
    """Duplicate insert overwrites and is counted; over-reduce removes and is counted."""
    drv = await setup(dut)
    m = Model()
    await check(drv, m, INSERT, 7, SIDE_BUY, 10, 100)
    r = await check(drv, m, INSERT, 7, SIDE_SELL, 20, 50)               # duplicate
    assert (r.found, r.side, r.price, r.shares, r.dup) == (1, SIDE_BUY, 10, 100, 1)   # old entry, flagged
    r = await check(drv, m, LOOKUP, 7)
    assert (r.side, r.price, r.shares) == (SIDE_SELL, 20, 50)                # new entry kept
    r = await check(drv, m, REDUCE, 7, shares=80)                       # more than held
    assert (r.shares, r.shares_new) == (50, 0)
    await check(drv, m, LOOKUP, 7)
    assert drv.counters() == (0, 1, 1)


@cocotb.test()
async def test_both_ways_independent(dut):
    """Operations on one way do not disturb another way of the same set."""
    if WAYS < 2:
        return                                  # needs two orders in one set
    drv = await setup(dut)
    m = Model()
    a, b = same_set(2, start=3)
    await check(drv, m, INSERT, a, SIDE_BUY, 1, 11)
    await check(drv, m, INSERT, b, SIDE_SELL, 2, 22)
    await check(drv, m, REDUCE, a, shares=1)
    await check(drv, m, DELETE, b)
    r = await check(drv, m, LOOKUP, a)
    assert (r.found, r.shares) == (1, 10)
    await check(drv, m, INSERT, b, SIDE_BUY, 3, 33)
    assert (await check(drv, m, LOOKUP, b)).shares == 33


@cocotb.test()
async def test_full_width_fields(dut):
    """Large references, prices and share counts survive intact."""
    drv = await setup(dut)
    m = Model()
    ref = 0xFEDCBA9876543210
    await check(drv, m, INSERT, ref, SIDE_BUY, MASK32, MASK32)
    r = await check(drv, m, LOOKUP, ref)
    assert (r.price, r.shares) == (MASK32, MASK32)
    # A reference that differs only in the top bit must not match.
    await check(drv, m, LOOKUP, ref ^ (1 << 63))
    await check(drv, m, REDUCE, ref, shares=MASK32 - 1)
    assert (await check(drv, m, LOOKUP, ref)).shares == 1


@cocotb.test()
async def test_back_to_back_requests(dut):
    """The next request can be issued in the cycle the response appears."""
    drv = await setup(dut)
    m = Model()
    for i in range(50):
        await check(drv, m, INSERT, i, SIDE_BUY, i, i + 1)
    for i in range(50):
        await check(drv, m, REDUCE, i, shares=1)
        await check(drv, m, LOOKUP, i)


@cocotb.test()
async def test_random_against_model(dut):
    """Random operations on a small table: collisions and overflows are common."""
    rng = new_rng("random")
    # A pool of references that all fall into 4 sets, 3 x WAYS per set: collisions and
    # overflows are common whatever the set index is.
    pool = []
    while len(pool) < 12 * WAYS:
        cand = rng.getrandbits(SETS_LOG2 + 12)
        if set_of(cand) < 4:
            pool.append(cand)
    drv = await setup(dut)
    m = Model()
    live = []
    for _ in range(6000):
        r = rng.random()
        if r < 0.40 or not live:
            ref = rng.choice(pool)
            op = INSERT
        else:
            ref = rng.choice(live) if rng.random() < 0.8 else rng.choice(pool)
            op = rng.choice([LOOKUP, LOOKUP, DELETE, REDUCE, REDUCE])
        side = rng.choice([SIDE_SELL, SIDE_BUY])
        price = rng.getrandbits(32)
        shares = rng.randint(1, 120) if op == INSERT else rng.randint(1, 60)
        await check(drv, m, op, ref, side, price, shares)
        if op == INSERT:
            live.append(ref)
    assert m.overflow > 0, "the random test should have caused overflows"


@cocotb.test()
async def test_reset_clears_table(dut):
    """A reset empties the table and the counters."""
    drv = await setup(dut)
    m = Model()
    for ref in range(NSETS):
        await check(drv, m, INSERT, ref, SIDE_BUY, 1, 1)
    await check(drv, m, INSERT, 0, SIDE_SELL, 1, 1)         # duplicate, counted
    assert drv.counters()[1] == 1
    dut.clear.value = 0
    dut.rst.value = 1
    for _ in range(3):
        await drv.tick()
    dut.rst.value = 0
    while True:
        await drv.tick()
        if int(dut.busy.value) == 0 and int(dut.req_ready.value) == 1:
            break
    m = Model()
    for ref in range(NSETS):
        await check(drv, m, LOOKUP, ref)
    assert drv.counters() == (0, 0, 0)


@cocotb.test()
async def test_strided_references_spread_over_sets(dut):
    """References that are never 2 or 3 modulo 4 (as in the real file) must not
    crowd into a few sets when the hash is on."""
    drv = await setup(dut)
    m = Model()
    n = NSETS * WAYS // 2
    for i in range(n):
        await check(drv, m, INSERT, 4 * i + (i & 1), SIDE_BUY, i, 1)
    if HASHED:
        assert m.overflow <= n // 4, f"{m.overflow} of {n} inserts overflowed"
