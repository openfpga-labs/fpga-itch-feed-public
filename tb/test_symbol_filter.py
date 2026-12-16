"""cocotb tests for rtl/symbol_filter.sv (docs/design_order_book.md, section 6.0).

The expected behaviour comes from a small Python model of the watchlist: a message is kept
when its stock locate equals the locate of an enabled entry (the lowest such index is its
stock index) and it is not S or R; every other message is dropped and counted. Messages go
in as itch_msg_t, the way the parser gives them.

One coroutine drives and checks both sides every clock edge (the style of
tb/common/parser_harness.py): it records every input and output transfer, checks the
valid/ready rules on the output and the ready rule s_msg_ready = !m_msg_valid || m_msg_ready,
and drives random gaps on the input and random back-pressure on the output.
Set SEED=<n> to reproduce a random run and N_SYMBOLS=<n> (Makefile) to change the size.
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

from model.itch_messages import STRUCT_BITS, pack_struct

SEED = int(os.environ.get("SEED", "1"))
N_SYMBOLS = int(os.environ.get("N_SYMBOLS", "4"))
MASK32 = 0xFFFFFFFF
ALL = (1 << N_SYMBOLS) - 1                      # every watchlist entry enabled
ORDER_TYPES = "AFECXDU"                         # the types the book uses
SYS_TYPES = "SR"                                # always dropped
LOCATE0 = 100                                   # default watchlist: entry n has LOCATE0 + n
UNWATCHED = 999                                 # not on the default watchlist


def new_rng(name):
    rng = random.Random(f"{SEED}-{name}")
    cocotb.log.info(f"{name}: SEED={SEED} N_SYMBOLS={N_SYMBOLS}")
    return rng


def _rd(sig):
    """Integer value of a signal, or None while it is X/Z."""
    try:
        return int(sig.value)
    except ValueError:
        return None


def make_msg(rng, t, locate):
    """A random itch_msg_t (as an integer) of type t for stock locate `locate`."""
    return pack_struct({
        "msg_type": ord(t),
        "stock_locate": locate,
        "timestamp": rng.getrandbits(48),
        "order_ref": rng.getrandbits(64),
        "new_order_ref": rng.getrandbits(64) if t == "U" else 0,
        "side": rng.getrandbits(1) if t in "AF" else 0,
        "shares": rng.getrandbits(32) if t != "D" else 0,
        "price": rng.getrandbits(32) if t in "AFU" else 0,
    })


def msg_type(msg):
    return chr((msg >> (STRUCT_BITS - 8)) & 0xFF)


def msg_locate(msg):
    return (msg >> (STRUCT_BITS - 24)) & 0xFFFF


class Watchlist:
    """Reference behaviour of the filter for one configuration."""

    def __init__(self, enable, locates):
        assert len(locates) == N_SYMBOLS
        self.enable = enable
        self.locates = list(locates)

    def index(self, msg):
        """Stock index the filter must give, or None if the message is dropped."""
        if msg_type(msg) in SYS_TYPES:
            return None
        loc = msg_locate(msg)
        for i in range(N_SYMBOLS):
            if (self.enable >> i) & 1 and self.locates[i] == loc:
                return i
        return None

    def cfg_locate(self):
        return sum(loc << (16 * i) for i, loc in enumerate(self.locates))


def default_watchlist(enable=ALL):
    return Watchlist(enable, [LOCATE0 + n for n in range(N_SYMBOLS)])


class Harness:
    """Drives s_msg (with random gaps) and m_msg_ready (random back-pressure), records
    every transfer and checks the handshake rules, once per clock edge."""

    def __init__(self, dut, rng, p_gap=0.0, p_ready=1.0):
        self.dut = dut
        self.rng = rng
        self.p_gap = p_gap          # chance of an idle cycle before each message
        self.p_ready = p_ready      # chance m_msg_ready is high in a cycle
        self.tx = []                # messages waiting to be sent
        self.cur = None             # message on the bus, held until accepted
        self.accepted = []          # (cycle, msg) per input transfer
        self.rx = []                # (cycle, msg, sym) per output transfer
        self.errors = []
        self.cycle = 0
        self.hold = True
        self._ready_drv = 0
        self._pending = None        # (msg, sym) that must stay stable until taken

    async def start(self, wl):
        d = self.dut
        d.rst.value = 1
        d.s_msg_valid.value = 0
        d.s_msg.value = 0
        d.m_msg_ready.value = 0
        self.configure(wl)
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        self.hold = False
        cocotb.start_soon(self._loop())

    def configure(self, wl):
        self.dut.cfg_enable.value = wl.enable
        self.dut.cfg_locate.value = wl.cfg_locate()

    async def reset(self, wl=None):
        """Drop everything in flight, pulse reset and, if given, load a new watchlist."""
        d = self.dut
        self.hold = True
        self.tx.clear()
        self.cur = None
        self._pending = None
        d.s_msg_valid.value = 0
        d.m_msg_ready.value = 0
        self._ready_drv = 0
        await RisingEdge(d.clk)
        d.rst.value = 1
        if wl is not None:
            self.configure(wl)
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        await RisingEdge(d.clk)
        self.accepted.clear()
        self.rx.clear()
        self.hold = False

    def send(self, msg):
        self.tx.append(msg)

    async def drain(self, max_cycles=200000):
        """Wait until everything is sent and the output has gone quiet."""
        idle = 0
        for _ in range(max_cycles):
            await RisingEdge(self.dut.clk)
            busy = bool(self.tx) or self.cur is not None or _rd(self.dut.m_msg_valid) != 0
            idle = 0 if busy else idle + 1
            if idle >= 5:
                return
        raise TimeoutError("harness did not drain")

    async def _loop(self):
        d = self.dut
        while True:
            await RisingEdge(d.clk)     # the values read here are those of the cycle just ended
            self.cycle += 1
            if self.hold:
                continue

            in_ready = _rd(d.s_msg_ready)
            out_valid = _rd(d.m_msg_valid)

            # the ready rule of docs/design_order_book.md section 6.0
            if out_valid is None or in_ready is None:
                self.errors.append(f"cycle {self.cycle}: s_msg_ready or m_msg_valid is X")
            elif in_ready != int((not out_valid) or self._ready_drv):
                self.errors.append(f"cycle {self.cycle}: s_msg_ready={in_ready} with "
                                   f"m_msg_valid={out_valid} m_msg_ready={self._ready_drv}")

            # input side
            if self.cur is not None and in_ready == 1:
                self.accepted.append((self.cycle, self.cur))
                self.cur = None

            # output side: record transfers, check that valid and data hold until taken
            word = None
            if out_valid == 1:
                word = (_rd(d.m_msg), _rd(d.m_sym))
                if None in word:
                    self.errors.append(f"cycle {self.cycle}: m_msg or m_sym is X while valid")
            if self._pending is not None:
                if out_valid != 1:
                    self.errors.append(f"cycle {self.cycle}: m_msg_valid dropped before accept")
                elif word != self._pending:
                    self.errors.append(f"cycle {self.cycle}: m_msg or m_sym changed while "
                                       f"waiting for ready")
            if out_valid == 1 and self._ready_drv:
                self.rx.append((self.cycle, word[0], word[1]))
                self._pending = None
            elif out_valid == 1:
                self._pending = word
            else:
                self._pending = None

            # next cycle: a message on the bus is held until accepted; a gap only comes
            # between messages
            if self.cur is None and self.tx and self.rng.random() >= self.p_gap:
                self.cur = self.tx.pop(0)
            if self.cur is not None:
                d.s_msg_valid.value = 1
                d.s_msg.value = self.cur
            else:
                # junk while s_msg_valid is low: the filter must neither forward nor count it
                d.s_msg_valid.value = 0
                d.s_msg.value = self.rng.getrandbits(STRUCT_BITS)
            self._ready_drv = int(self.rng.random() < self.p_ready)
            d.m_msg_ready.value = self._ready_drv


async def setup(dut, rng, wl=None, p_gap=0.0, p_ready=1.0):
    h = Harness(dut, rng, p_gap, p_ready)
    await h.start(wl or default_watchlist())
    return h


def check(h, wl, expect_kept=None, expect_dropped=None):
    """Compare every output transfer and the counter with the model of `wl`."""
    assert not h.errors, "\n".join(h.errors[:10])
    exp = []
    dropped = 0
    for _, msg in h.accepted:
        idx = wl.index(msg)
        if idx is None:
            dropped += 1
        else:
            exp.append((msg, idx))
    got = [(m, s) for _, m, s in h.rx]
    assert len(got) == len(exp), f"{len(got)} messages out, expected {len(exp)}"
    for n, (g, e) in enumerate(zip(got, exp)):
        assert g == e, (f"output {n}: got sym {g[1]} locate {msg_locate(g[0])} type "
                        f"{msg_type(g[0])}, expected sym {e[1]} locate {msg_locate(e[0])} "
                        f"type {msg_type(e[0])}")
    assert int(h.dut.filtered_count.value) == dropped, \
        f"filtered_count {int(h.dut.filtered_count.value)}, expected {dropped}"
    if expect_kept is not None:
        assert len(exp) == expect_kept
    if expect_dropped is not None:
        assert dropped == expect_dropped
    return exp, dropped


# ---------------------------------------------------------------------- tests
@cocotb.test()
async def test_each_entry_matches(dut):
    """A message for each watchlist entry comes out with that entry's index, intact."""
    rng = new_rng("each_entry")
    wl = default_watchlist()
    h = await setup(dut, rng, wl)
    for n in range(N_SYMBOLS):
        for t in ORDER_TYPES:
            h.send(make_msg(rng, t, LOCATE0 + n))
    await h.drain()
    exp, _ = check(h, wl, expect_kept=N_SYMBOLS * len(ORDER_TYPES), expect_dropped=0)
    assert [s for _, s in exp] == [n for n in range(N_SYMBOLS) for _ in ORDER_TYPES]


@cocotb.test()
async def test_unlisted_locate_dropped(dut):
    """Stocks that are not on the watchlist are dropped and counted."""
    rng = new_rng("unlisted")
    wl = default_watchlist()
    h = await setup(dut, rng, wl)
    for loc in (UNWATCHED, 0, LOCATE0 - 1, LOCATE0 + N_SYMBOLS, 0xFFFF):
        h.send(make_msg(rng, rng.choice(ORDER_TYPES), loc))
    h.send(make_msg(rng, "A", LOCATE0))                     # the next watched one still passes
    await h.drain()
    check(h, wl, expect_kept=1, expect_dropped=5)


@cocotb.test()
async def test_disabled_entry(dut):
    """A disabled entry never matches, even for locate 0 against a zeroed entry."""
    rng = new_rng("disabled")
    enable = 0b0101 & ALL if N_SYMBOLS > 1 else 0          # entries 0 and 2 on (one stock: none)
    locates = [LOCATE0 + n if (enable >> n) & 1 else 0 for n in range(N_SYMBOLS)]
    wl = Watchlist(enable, locates)
    h = await setup(dut, rng, wl)
    for n in range(N_SYMBOLS):
        h.send(make_msg(rng, "A", LOCATE0 + n))
    h.send(make_msg(rng, "A", 0))                           # matches the disabled zero entries?
    await h.drain()
    kept = bin(enable).count("1")
    check(h, wl, expect_kept=kept, expect_dropped=N_SYMBOLS - kept + 1)

    # nothing enabled: everything is dropped
    wl = Watchlist(0, [LOCATE0 + n for n in range(N_SYMBOLS)])
    await h.reset(wl)
    for n in range(N_SYMBOLS):
        h.send(make_msg(rng, "A", LOCATE0 + n))
    await h.drain()
    check(h, wl, expect_kept=0, expect_dropped=N_SYMBOLS)


@cocotb.test(skip=N_SYMBOLS < 2)
async def test_duplicate_locate_lowest_index(dut):
    """Two enabled entries with the same locate: the lower index wins; disable it and
    the higher one takes over."""
    rng = new_rng("duplicate")
    hi = N_SYMBOLS - 1
    locates = [LOCATE0 + n for n in range(N_SYMBOLS)]
    locates[hi] = locates[0] = 555
    if N_SYMBOLS > 2:
        locates[1] = 555                                    # three entries share it
    wl = Watchlist(ALL, locates)
    h = await setup(dut, rng, wl)
    for _ in range(4):
        h.send(make_msg(rng, rng.choice(ORDER_TYPES), 555))
    await h.drain()
    exp, _ = check(h, wl, expect_kept=4, expect_dropped=0)
    assert all(s == 0 for _, s in exp)

    wl = Watchlist(ALL & ~1, locates)                       # entry 0 off
    await h.reset(wl)
    for _ in range(4):
        h.send(make_msg(rng, rng.choice(ORDER_TYPES), 555))
    await h.drain()
    exp, _ = check(h, wl, expect_kept=4, expect_dropped=0)
    assert all(s == (1 if N_SYMBOLS > 2 else hi) for _, s in exp)


@cocotb.test()
async def test_system_messages_dropped(dut):
    """S and R are dropped and counted even when their stock locate is watched."""
    rng = new_rng("system")
    wl = default_watchlist()
    h = await setup(dut, rng, wl)
    for n in range(N_SYMBOLS):
        h.send(make_msg(rng, "S", LOCATE0 + n))
        h.send(make_msg(rng, "R", LOCATE0 + n))
        h.send(make_msg(rng, "A", LOCATE0 + n))
    h.send(make_msg(rng, "S", 0))                           # S usually carries locate 0
    await h.drain()
    check(h, wl, expect_kept=N_SYMBOLS, expect_dropped=2 * N_SYMBOLS + 1)


@cocotb.test()
async def test_full_rate_and_latency(dut):
    """With the output always ready, one message is taken every cycle (drops included)
    and each kept message comes out exactly one cycle after it was taken."""
    rng = new_rng("full_rate")
    wl = default_watchlist()
    h = await setup(dut, rng, wl)
    n_msgs = 200
    for _ in range(n_msgs):
        if rng.random() < 0.6:
            h.send(make_msg(rng, rng.choice(ORDER_TYPES), LOCATE0 + rng.randrange(N_SYMBOLS)))
        else:
            h.send(make_msg(rng, rng.choice(ORDER_TYPES + SYS_TYPES), UNWATCHED))
    await h.drain()
    check(h, wl)
    cycles = [c for c, _ in h.accepted]
    assert cycles == list(range(cycles[0], cycles[0] + n_msgs)), "input stalled at full rate"
    kept_cycles = [c for c, m in h.accepted if wl.index(m) is not None]
    assert [c for c, _, _ in h.rx] == [c + 1 for c in kept_cycles], "latency is not 1 cycle"


@cocotb.test()
async def test_back_pressure(dut):
    """With the output stalled, nothing is lost, duplicated or reordered, and the input
    stops exactly while the output register is full and not being taken."""
    rng = new_rng("back_pressure")
    wl = default_watchlist()
    h = await setup(dut, rng, wl, p_gap=0.0, p_ready=0.0)
    for n in range(4):                                      # output held: one message fits
        h.send(make_msg(rng, "A", LOCATE0 + n % N_SYMBOLS))
    for _ in range(20):
        await RisingEdge(dut.clk)
    assert len(h.accepted) == 1 and not h.rx, "the filter took more than its output register"
    assert int(dut.s_msg_ready.value) == 0
    h.p_ready = 1.0
    await h.drain()
    check(h, wl, expect_kept=4, expect_dropped=0)

    for p_gap, p_ready in ((0.0, 0.3), (0.5, 0.5), (0.2, 0.9)):
        await h.reset()
        h.p_gap, h.p_ready = p_gap, p_ready
        for _ in range(300):
            loc = LOCATE0 + rng.randrange(N_SYMBOLS) if rng.random() < 0.7 else UNWATCHED
            h.send(make_msg(rng, rng.choice(ORDER_TYPES + SYS_TYPES), loc))
        await h.drain()
        check(h, wl)


@cocotb.test()
async def test_random_against_model(dut):
    """Random watchlists (with duplicates and disabled entries), random message streams,
    random gaps and back-pressure, against the model."""
    rng = new_rng("random")
    h = await setup(dut, rng)
    total_kept = total_dropped = 0
    for _ in range(25):
        pool = [rng.getrandbits(16) for _ in range(N_SYMBOLS + 2)]   # few locates: duplicates
        wl = Watchlist(rng.getrandbits(N_SYMBOLS), [rng.choice(pool) for _ in range(N_SYMBOLS)])
        await h.reset(wl)
        h.p_gap = rng.choice([0.0, 0.0, 0.3, 0.7])
        h.p_ready = rng.choice([1.0, 0.8, 0.5, 0.1])
        for _ in range(200):
            loc = rng.choice(pool) if rng.random() < 0.8 else rng.getrandbits(16)
            h.send(make_msg(rng, rng.choice(ORDER_TYPES + ORDER_TYPES + SYS_TYPES), loc))
        await h.drain()
        exp, dropped = check(h, wl)
        total_kept += len(exp)
        total_dropped += dropped
    cocotb.log.info(f"random: {total_kept} kept, {total_dropped} dropped")
    assert total_kept > 0 and total_dropped > 0


@cocotb.test()
async def test_reset_mid_stream(dut):
    """A reset while a message waits at the output clears it and the counter."""
    rng = new_rng("reset")
    wl = default_watchlist()
    h = await setup(dut, rng, wl, p_ready=0.0)
    h.send(make_msg(rng, "A", UNWATCHED))
    h.send(make_msg(rng, "A", UNWATCHED))
    h.send(make_msg(rng, "A", LOCATE0))
    for _ in range(10):
        await RisingEdge(dut.clk)
    assert int(dut.m_msg_valid.value) == 1 and int(dut.filtered_count.value) == 2
    await h.reset()
    assert int(dut.m_msg_valid.value) == 0
    assert int(dut.filtered_count.value) == 0
    assert int(dut.s_msg_ready.value) == 1
    h.p_ready = 1.0
    h.send(make_msg(rng, "D", LOCATE0 + N_SYMBOLS - 1))
    await h.drain()
    check(h, wl, expect_kept=1, expect_dropped=0)


@cocotb.test(skip=cocotb.SIM_NAME.lower().startswith("verilator"))
async def test_counter_saturates(dut):
    """filtered_count stops at 0xFFFFFFFF instead of wrapping.

    Forces a value into the counter, which the Verilator build ignores, so this test
    runs with Icarus only.
    """
    rng = new_rng("saturate")
    wl = default_watchlist()
    h = await setup(dut, rng, wl)
    dut.filtered_count.value = MASK32 - 1
    await RisingEdge(dut.clk)
    for _ in range(3):
        h.send(make_msg(rng, "A", UNWATCHED))
    h.send(make_msg(rng, "A", LOCATE0))                     # kept: the counter is not touched
    await h.drain()
    assert not h.errors, "\n".join(h.errors[:10])
    assert int(dut.filtered_count.value) == MASK32
    assert len(h.rx) == 1 and h.rx[0][2] == 0
