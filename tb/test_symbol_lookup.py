"""cocotb tests for rtl/symbol_lookup.sv (docs/design_frontend.md, section 6.4).

symbol_lookup does the job of symbol_filter with a RAM indexed by the stock locate. The
scenarios are those of tb/test_symbol_filter.py that apply to it (each entry matches, an
unlisted locate, S and R, full rate, back-pressure, a random stream against a model, reset,
counter saturation) plus the ones that come with the write port: writes during traffic, a write
in the same cycle as a lookup, and a write while a message waits inside the block.

The expected behaviour comes from a Python model of the RAM, TABLE (locate -> stock index).
It lives for the whole simulation because the RAM is not cleared by reset or by anything
else: only a power-up zero RAM and the writes. A message is looked up in the cycle it is
accepted: it sees every write of an earlier cycle and none of the same or a later cycle.
S and R are always dropped.

One coroutine drives and checks both sides every clock edge (the style of
tb/test_symbol_filter.py and tb/common/parser_harness.py): it records every input and output
transfer and every write, derives the expected index of each message at the cycle it is
accepted, checks that the output holds until taken and that the input stops only while the
output is full and not taken, and drives random gaps and writes on the inputs, random
back-pressure on the output, and junk on s_msg and on the write port while their valid is low.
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
SYM_W = max(1, (N_SYMBOLS - 1).bit_length())
MASK32 = 0xFFFFFFFF
LATENCY = 2                                     # cycles from accept to the output (filter: 1)
ORDER_TYPES = "AFECXDU"                         # the types the book uses
SYS_TYPES = "SR"                                # always dropped

# Model of the lookup RAM: locate -> stock index. Entries are only ever added or overwritten
# (the RAM has no clear), so the model lives for the whole simulation.
TABLE = {}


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


def expected_index(msg):
    """Stock index the block must give a message accepted now, or None if it is dropped."""
    if msg_type(msg) in SYS_TYPES:
        return None
    return TABLE.get(msg_locate(msg))


def fresh_locate(rng):
    """A locate that has never been written."""
    while True:
        loc = rng.getrandbits(16)
        if loc not in TABLE:
            return loc


class Harness:
    """Drives s_msg and the write port (random gaps) and m_msg_ready (random back-pressure),
    records every transfer and every write, and checks the handshake rules, once per edge."""

    def __init__(self, dut, rng, p_gap=0.0, p_ready=1.0, p_wgap=0.0):
        self.dut = dut
        self.rng = rng
        self.p_gap = p_gap          # chance of an idle cycle before each message
        self.p_ready = p_ready      # chance m_msg_ready is high in a cycle
        self.p_wgap = p_wgap        # chance a queued write waits a cycle
        self.tx = []                # messages to send; a tuple (msg, locate, idx) also writes
        self.wtx = []               # writes to make: (locate, idx)
        self.cur = None             # message on the bus, held until accepted
        self.accepted = []          # (cycle, msg, expected index or None) per input transfer
        self.rx = []                # (cycle, msg, sym) per output transfer
        self.writes = []            # (cycle, locate, idx) per write
        self.errors = []
        self.cycle = 0
        self.hold = True
        self._ready_drv = 0
        self._wr_drv = None         # (locate, idx) written in the current cycle
        self._pending = None        # (msg, sym) that must stay stable until taken

    async def start(self):
        d = self.dut
        d.clear.value = 0
        d.rst.value = 1
        d.s_msg_valid.value = 0
        d.s_msg.value = 0
        d.m_msg_ready.value = 0
        d.lut_wr_valid.value = 0
        d.lut_wr_locate.value = 0
        d.lut_wr_idx.value = 0
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        self.hold = False
        cocotb.start_soon(self._loop())

    async def reset(self):
        """Drop everything in flight and pulse reset. Call it only when no write is pending:
        the RAM keeps its contents, and so does TABLE."""
        d = self.dut
        assert not self.wtx and self._wr_drv is None, "reset with a write pending"
        self.hold = True
        self.tx.clear()
        self.cur = None
        self._pending = None
        d.s_msg_valid.value = 0
        d.m_msg_ready.value = 0
        d.lut_wr_valid.value = 0
        self._ready_drv = 0
        await RisingEdge(d.clk)
        d.clear.value = 0
        d.rst.value = 1
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        await RisingEdge(d.clk)
        self.accepted.clear()
        self.rx.clear()
        self.writes.clear()
        self.hold = False

    def send(self, msg):
        self.tx.append(msg)

    def send_with_write(self, msg, locate, idx):
        """A message and a write driven in the same cycle (the cycle the message first
        appears; it is accepted in that cycle when the block is not stalled)."""
        self.tx.append((msg, locate, idx))

    def write(self, locate, idx):
        self.wtx.append((locate, idx))

    async def drain(self, max_cycles=400000):
        """Wait until everything is sent and written and the output has gone quiet."""
        idle = 0
        for _ in range(max_cycles):
            await RisingEdge(self.dut.clk)
            busy = (bool(self.tx) or bool(self.wtx) or self.cur is not None
                    or _rd(self.dut.m_msg_valid) != 0)
            idle = 0 if busy else idle + 1
            if idle >= 6:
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

            # the input may stop only while the output holds a message that is not taken
            if out_valid is None or in_ready is None:
                self.errors.append(f"cycle {self.cycle}: s_msg_ready or m_msg_valid is X")
            elif in_ready == 0 and not (out_valid == 1 and not self._ready_drv):
                self.errors.append(f"cycle {self.cycle}: s_msg_ready low with m_msg_valid="
                                   f"{out_valid} m_msg_ready={self._ready_drv}")

            # input side: the index a message must get is fixed by the table at its accept
            # cycle, before the write of the same cycle
            if self.cur is not None and in_ready == 1:
                self.accepted.append((self.cycle, self.cur, expected_index(self.cur)))
                self.cur = None
            if self._wr_drv is not None:
                loc, idx = self._wr_drv
                TABLE[loc] = idx
                self.writes.append((self.cycle, loc, idx))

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
            forced_wr = None
            if self.cur is None and self.tx and self.rng.random() >= self.p_gap:
                item = self.tx.pop(0)
                if isinstance(item, tuple):
                    self.cur = item[0]
                    forced_wr = (item[1], item[2])
                else:
                    self.cur = item
            if self.cur is not None:
                d.s_msg_valid.value = 1
                d.s_msg.value = self.cur
            else:
                # junk while s_msg_valid is low: the block must neither forward nor count it
                d.s_msg_valid.value = 0
                d.s_msg.value = self.rng.getrandbits(STRUCT_BITS)

            wr = forced_wr
            if wr is None and self.wtx and self.rng.random() >= self.p_wgap:
                wr = self.wtx.pop(0)
            if wr is not None:
                d.lut_wr_valid.value = 1
                d.lut_wr_locate.value = wr[0]
                d.lut_wr_idx.value = wr[1]
            else:
                # junk while lut_wr_valid is low: it must not change the RAM
                d.lut_wr_valid.value = 0
                d.lut_wr_locate.value = self.rng.getrandbits(16)
                d.lut_wr_idx.value = self.rng.getrandbits(SYM_W)
            self._wr_drv = wr

            self._ready_drv = int(self.rng.random() < self.p_ready)
            d.m_msg_ready.value = self._ready_drv


async def setup(dut, rng, p_gap=0.0, p_ready=1.0, p_wgap=0.0):
    h = Harness(dut, rng, p_gap, p_ready, p_wgap)
    await h.start()
    return h


async def program(h, pairs):
    """Write (locate, index) pairs and wait until they are in."""
    for loc, idx in pairs:
        h.write(loc, idx)
    await h.drain()


def check(h, expect_kept=None, expect_dropped=None):
    """Compare every output transfer and the counter with the model."""
    assert not h.errors, "\n".join(h.errors[:10])
    exp = [(m, i) for _, m, i in h.accepted if i is not None]
    dropped = len(h.accepted) - len(exp)
    got = [(m, s) for _, m, s in h.rx]
    assert len(got) == len(exp), f"{len(got)} messages out, expected {len(exp)}"
    for n, (g, e) in enumerate(zip(got, exp)):
        assert g == e, (f"output {n}: got sym {g[1]} locate {msg_locate(g[0])} type "
                        f"{msg_type(g[0])}, expected sym {e[1]} locate {msg_locate(e[0])} "
                        f"type {msg_type(e[0])}")
    assert int(h.dut.filtered_count.value) == dropped, \
        f"filtered_count {int(h.dut.filtered_count.value)}, expected {dropped}"
    if expect_kept is not None:
        assert len(exp) == expect_kept, f"{len(exp)} kept, expected {expect_kept}"
    if expect_dropped is not None:
        assert dropped == expect_dropped, f"{dropped} dropped, expected {expect_dropped}"
    return exp, dropped


# ---------------------------------------------------------------------- tests
@cocotb.test()
async def test_power_up_empty(dut):
    """Nothing has been written: every locate is dropped and counted, with no X on the
    outputs. (First test: later tests write into a RAM that is never cleared.)"""
    rng = new_rng("power_up")
    h = await setup(dut, rng)
    locs = [0, 1, 0x8000, 0xFFFF] + [rng.getrandbits(16) for _ in range(16)]
    for loc in locs:
        h.send(make_msg(rng, rng.choice(ORDER_TYPES), loc))
    await h.drain()
    if TABLE:       # only when this test is run after others
        check(h)
    else:
        check(h, expect_kept=0, expect_dropped=len(locs))


@cocotb.test()
async def test_each_entry_matches(dut):
    """A message for each stock index (and for locates 0 and 0xFFFF) comes out with the
    index that was written for its locate, every field intact."""
    rng = new_rng("each_entry")
    h = await setup(dut, rng)
    if N_SYMBOLS <= 64:
        idxs = list(range(N_SYMBOLS))
    else:
        idxs = sorted({0, N_SYMBOLS - 1} | set(rng.sample(range(N_SYMBOLS), 62)))
    pairs = [(0, idxs[0]), (0xFFFF, idxs[-1])]
    used = {0, 0xFFFF}
    for i in idxs:
        loc = rng.getrandbits(16)
        while loc in used:
            loc = rng.getrandbits(16)
        used.add(loc)
        pairs.append((loc, i))
    await program(h, pairs)
    for loc, _ in pairs:
        for t in ORDER_TYPES:
            h.send(make_msg(rng, t, loc))
    await h.drain()
    exp, _ = check(h, expect_kept=len(pairs) * len(ORDER_TYPES), expect_dropped=0)
    assert [s for _, s in exp] == [i for _, i in pairs for _ in ORDER_TYPES]


@cocotb.test()
async def test_unlisted_locate_dropped(dut):
    """Locates that were never written are dropped and counted, also those next to a
    listed one; the next listed message still passes."""
    rng = new_rng("unlisted")
    h = await setup(dut, rng)
    ok = fresh_locate(rng)
    await program(h, [(ok, rng.randrange(N_SYMBOLS))])
    unlisted = [fresh_locate(rng) for _ in range(6)]
    for loc in (0, 0xFFFF, (ok - 1) & 0xFFFF, (ok + 1) & 0xFFFF):
        if loc not in TABLE:
            unlisted.append(loc)
    for loc in unlisted:
        h.send(make_msg(rng, rng.choice(ORDER_TYPES), loc))
    h.send(make_msg(rng, "A", ok))
    await h.drain()
    check(h, expect_kept=1, expect_dropped=len(unlisted))


@cocotb.test()
async def test_system_messages_dropped(dut):
    """S and R are dropped and counted even when their locate is listed."""
    rng = new_rng("system")
    h = await setup(dut, rng)
    locs = [fresh_locate(rng) for _ in range(4)]
    await program(h, [(loc, rng.randrange(N_SYMBOLS)) for loc in locs])
    for loc in locs:
        h.send(make_msg(rng, "S", loc))
        h.send(make_msg(rng, "R", loc))
        h.send(make_msg(rng, "A", loc))
    h.send(make_msg(rng, "S", 0))                           # S usually carries locate 0
    await h.drain()
    check(h, expect_kept=len(locs), expect_dropped=2 * len(locs) + 1)


@cocotb.test()
async def test_full_rate_and_latency(dut):
    """With the output always ready, one message is taken every cycle (drops included)
    and each kept message comes out exactly LATENCY cycles after it was taken."""
    rng = new_rng("full_rate")
    h = await setup(dut, rng)
    locs = [fresh_locate(rng) for _ in range(4)]
    await program(h, [(loc, rng.randrange(N_SYMBOLS)) for loc in locs])
    n_msgs = 200
    for _ in range(n_msgs):
        if rng.random() < 0.6:
            h.send(make_msg(rng, rng.choice(ORDER_TYPES), rng.choice(locs)))
        else:
            h.send(make_msg(rng, rng.choice(ORDER_TYPES + SYS_TYPES), fresh_locate(rng)))
    await h.drain()
    check(h)
    cycles = [c for c, _, _ in h.accepted]
    assert cycles == list(range(cycles[0], cycles[0] + n_msgs)), "input stalled at full rate"
    kept_cycles = [c for c, _, i in h.accepted if i is not None]
    assert [c for c, _, _ in h.rx] == [c + LATENCY for c in kept_cycles], \
        f"latency is not {LATENCY} cycles"


@cocotb.test()
async def test_back_pressure(dut):
    """With the output stalled, nothing is lost, duplicated or reordered, and the block
    takes exactly two messages (output register and stage 1) before it stops the input."""
    rng = new_rng("back_pressure")
    h = await setup(dut, rng, p_ready=0.0)
    locs = [fresh_locate(rng) for _ in range(3)]
    await program(h, [(loc, rng.randrange(N_SYMBOLS)) for loc in locs])
    for n in range(5):
        h.send(make_msg(rng, "A", locs[n % 3]))
    for _ in range(20):
        await RisingEdge(dut.clk)
    assert len(h.accepted) == 2 and not h.rx, "the block took more or less than two messages"
    assert int(dut.s_msg_ready.value) == 0 and int(dut.m_msg_valid.value) == 1
    h.p_ready = 1.0
    await h.drain()
    check(h, expect_kept=5, expect_dropped=0)

    for p_gap, p_ready in ((0.0, 0.3), (0.5, 0.5), (0.2, 0.9)):
        await h.reset()
        h.p_gap, h.p_ready = p_gap, p_ready
        for _ in range(300):
            loc = rng.choice(locs) if rng.random() < 0.7 else fresh_locate(rng)
            h.send(make_msg(rng, rng.choice(ORDER_TYPES + SYS_TYPES), loc))
        await h.drain()
        check(h)


@cocotb.test()
async def test_write_same_cycle_as_lookup(dut):
    """A write in the cycle a message is accepted is not seen by that message, but by the
    next one; a second write to a listed locate replaces its index."""
    rng = new_rng("same_cycle")
    h = await setup(dut, rng)
    loc = fresh_locate(rng)
    a = rng.randrange(N_SYMBOLS)
    h.send_with_write(make_msg(rng, "A", loc), loc, a)
    h.send(make_msg(rng, "A", loc))
    await h.drain()
    (c0, _, i0), (c1, _, i1) = h.accepted
    assert h.writes[0][0] == c0 and c1 == c0 + 1, "the collision did not happen"
    assert i0 is None and i1 == a
    check(h, expect_kept=1, expect_dropped=1)

    if N_SYMBOLS > 1:
        await h.reset()
        b = (a + 1 + rng.randrange(N_SYMBOLS - 1)) % N_SYMBOLS
        h.send_with_write(make_msg(rng, "A", loc), loc, b)
        h.send(make_msg(rng, "A", loc))
        await h.drain()
        (c0, _, i0), (c1, _, i1) = h.accepted
        assert h.writes[0][0] == c0 and c1 == c0 + 1, "the collision did not happen"
        assert i0 == a and i1 == b, "the same-cycle write was seen, or the rewrite was lost"
        check(h, expect_kept=2, expect_dropped=0)


@cocotb.test(skip=N_SYMBOLS < 2)
async def test_write_while_message_waits(dut):
    """A message that is already inside the block (accepted, but held by a stalled output)
    keeps the entry it read; a message accepted after the write gets the new one."""
    rng = new_rng("waiting")
    h = await setup(dut, rng, p_ready=0.0)
    loc = fresh_locate(rng)
    a = rng.randrange(N_SYMBOLS)
    b = (a + 1 + rng.randrange(N_SYMBOLS - 1)) % N_SYMBOLS
    await program(h, [(loc, a)])
    h.send(make_msg(rng, "A", loc))
    h.send(make_msg(rng, "D", loc))
    for _ in range(10):
        await RisingEdge(dut.clk)
    assert len(h.accepted) == 2 and not h.rx
    h.write(loc, b)                                         # both stages are full
    for _ in range(5):
        await RisingEdge(dut.clk)
    assert h.writes and h.writes[-1][1:] == (loc, b)
    h.p_ready = 1.0
    h.send(make_msg(rng, "A", loc))
    await h.drain()
    assert [i for _, _, i in h.accepted] == [a, a, b]
    check(h, expect_kept=3, expect_dropped=0)


@cocotb.test()
async def test_random_against_model(dut):
    """Random writes (new locates, rewrites of listed ones, locates 0 and 0xFFFF) mixed
    with random message streams, random gaps and back-pressure, against the model."""
    rng = new_rng("random")
    h = await setup(dut, rng)
    total_kept = total_dropped = total_writes = 0
    for _ in range(25):
        pool = [0, 0xFFFF] + [rng.getrandbits(16) for _ in range(N_SYMBOLS + 4)]
        h.p_gap = rng.choice([0.0, 0.0, 0.3, 0.7])
        h.p_ready = rng.choice([1.0, 0.8, 0.5, 0.1])
        h.p_wgap = rng.choice([0.0, 0.5, 0.9])
        for _ in range(rng.randrange(5, 40)):
            h.write(rng.choice(pool), rng.randrange(N_SYMBOLS))
        for _ in range(200):
            loc = rng.choice(pool) if rng.random() < 0.8 else rng.getrandbits(16)
            h.send(make_msg(rng, rng.choice(ORDER_TYPES + ORDER_TYPES + SYS_TYPES), loc))
        await h.drain()
        exp, dropped = check(h)
        total_kept += len(exp)
        total_dropped += dropped
        total_writes += len(h.writes)
        await h.reset()
    cocotb.log.info(f"random: {total_kept} kept, {total_dropped} dropped, "
                    f"{total_writes} writes")
    assert total_kept > 0 and total_dropped > 0 and total_writes > 100


@cocotb.test()
async def test_reset_mid_stream(dut):
    """A reset while a message waits clears the pipeline and the counter, but not the RAM."""
    rng = new_rng("reset")
    h = await setup(dut, rng, p_ready=0.0)
    loc = fresh_locate(rng)
    a = rng.randrange(N_SYMBOLS)
    await program(h, [(loc, a)])
    h.send(make_msg(rng, "A", fresh_locate(rng)))
    h.send(make_msg(rng, "A", fresh_locate(rng)))
    h.send(make_msg(rng, "A", loc))
    h.send(make_msg(rng, "A", loc))
    for _ in range(15):
        await RisingEdge(dut.clk)
    assert int(dut.m_msg_valid.value) == 1 and int(dut.filtered_count.value) == 2
    assert int(dut.s_msg_ready.value) == 0
    await h.reset()
    assert int(dut.m_msg_valid.value) == 0
    assert int(dut.filtered_count.value) == 0
    assert int(dut.s_msg_ready.value) == 1
    h.p_ready = 1.0
    h.send(make_msg(rng, "D", loc))                         # the entry survived the reset
    await h.drain()
    check(h, expect_kept=1, expect_dropped=0)
    assert h.rx[0][2] == a


@cocotb.test(skip=cocotb.SIM_NAME.lower().startswith("verilator"))
async def test_counter_saturates(dut):
    """filtered_count stops at 0xFFFFFFFF instead of wrapping.

    Forces a value into the counter, which the Verilator build ignores, so this test
    runs with Icarus only.
    """
    rng = new_rng("saturate")
    h = await setup(dut, rng)
    loc = fresh_locate(rng)
    await program(h, [(loc, 0)])
    dut.filtered_count.value = MASK32 - 1
    await RisingEdge(dut.clk)
    for _ in range(3):
        h.send(make_msg(rng, "A", fresh_locate(rng)))
    h.send(make_msg(rng, "A", loc))                         # kept: the counter is not touched
    await h.drain()
    assert not h.errors, "\n".join(h.errors[:10])
    assert int(dut.filtered_count.value) == MASK32
    assert len(h.rx) == 1 and h.rx[0][2] == 0