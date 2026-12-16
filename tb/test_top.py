"""cocotb tests for rtl/feed_handler_top.sv: the whole path, from MoldUDP64 packets to bbo_t.

Messages go in as wire bytes (model/itch_messages.py `encode`) inside MoldUDP64 packets (session,
sequence number, message count, then [length][message] blocks), one AXI-Stream packet each. The
expected bbo_t outputs and counters come from the book model of test_order_book.py, extended with
the blocks in front of it: the deframer drops stale packets and packets of another session and
counts gaps (architecture.md section 3.1), the parser drops unknown types and wrong lengths, the filter
drops stocks that are not on the watchlist and the S and R messages.

The blocks are the real rtl files. Set SEED=<n> to reproduce a random run.
"""
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from model.itch_messages import encode
from test_order_book import LOCATE0, REFN, SEED, WAYS, BookModel, unpack_bbo
from test_price_levels import BUY, EMPTY, N_SYMBOLS, SELL, TICK, WINDOW, base_of, px

UNWATCHED = 999        # a stock locate that is not on the watchlist
SESSION = b"TESTSESS01"        # MoldUDP64 session id (10 bytes)
OTHER_SESSION = b"TESTSESS02"
FIRST_SEQ = 1000


class Top:
    """Drives the AXI-Stream input, collects bbo_t outputs, and keeps the expectations."""

    def __init__(self, dut, name):
        self.dut = dut
        self.rng = random.Random(f"{SEED}-{name}")
        self.ticks = 0
        self.got = []
        self.expected = []
        self.stall = False          # random back-pressure on m_bbo
        self.hold = False           # m_bbo_ready held low
        self.model = BookModel()
        self.unknown = self.len_err = self.filtered = 0
        self.seq = FIRST_SEQ        # sequence number of the next message the deframer expects
        self.gap = self.dup = self.sess_err = 0
        self.max_tready_low = 0
        cocotb.log.info(f"{name}: SEED={SEED} N_SYMBOLS={N_SYMBOLS}")

    async def start(self):
        d = self.dut
        d.rst.value = 1
        d.s_axis_tvalid.value = 0
        d.s_axis_tdata.value = 0
        d.s_axis_tkeep.value = 0
        d.s_axis_tlast.value = 0
        d.m_bbo_ready.value = 0
        d.cfg_enable.value = (1 << N_SYMBOLS) - 1
        d.cfg_locate.value = sum((LOCATE0 + n) << (16 * n) for n in range(N_SYMBOLS))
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

    # ------------------------------------------------------------------ input
    async def send_bytes(self, data):
        """One AXI-Stream packet; returns when its last beat has been accepted."""
        d = self.dut
        beats = [data[i:i + 8] for i in range(0, len(data), 8)]
        for n, chunk in enumerate(beats):
            d.s_axis_tdata.value = int.from_bytes(chunk, "little")
            d.s_axis_tkeep.value = (1 << len(chunk)) - 1
            d.s_axis_tlast.value = int(n == len(beats) - 1)
            d.s_axis_tvalid.value = 1
            waited = 0
            while True:
                ready = int(d.s_axis_tready.value)
                await self.tick()
                if ready:
                    break
                waited += 1
                self.max_tready_low = max(self.max_tready_low, waited)

    async def packet(self, msgs, seq=None, session=SESSION, count=None, gap=0):
        """One MoldUDP64 packet holding the given messages (raw bytes). By default it carries the
        next sequence number and moves it on; seq, session and count override the header."""
        if gap:
            await self.idle(gap)
        head = session + (self.seq if seq is None else seq).to_bytes(8, "big") \
            + (len(msgs) if count is None else count).to_bytes(2, "big")
        body = b"".join(len(m).to_bytes(2, "big") + m for m in msgs)
        if seq is None and session == SESSION:
            self.seq += len(msgs)
        await self.send_bytes(head + body)

    def skip(self, n):
        """Lose n sequence numbers: the next packet is a gap, still accepted."""
        self.seq += n
        self.gap += 1

    async def stale(self, gap=0):
        """A packet whose message was already seen: dropped and counted as a duplicate."""
        data = encode("A", dict(stock_locate=LOCATE0, order_ref=1, side="B", shares=1,
                                price=px(0, 8)))
        await self.packet([data], seq=self.seq - 1, gap=gap)
        self.dup += 1

    async def bad_session(self, gap=0):
        """A packet of another session: dropped whole and counted."""
        data = encode("A", dict(stock_locate=LOCATE0, order_ref=1, side="B", shares=1,
                                price=px(0, 8)))
        await self.packet([data], session=OTHER_SESSION, gap=gap)
        self.sess_err += 1

    async def heartbeat(self, gap=0):
        """A packet with no messages, at the expected sequence number."""
        await self.packet([], gap=gap)

    async def idle(self, n=1):
        self.dut.s_axis_tvalid.value = 0
        for _ in range(n):
            await self.tick()

    async def msg(self, t, sym=0, locate=None, gap=0, batch=None, **f):
        """Send one good message in its own packet (or add it to `batch`, a list that is sent
        later with packet()) and record what the whole path must do with it."""
        f.setdefault("stock_locate", locate if locate is not None else LOCATE0 + sym)
        side = f.get("side", BUY)
        wire = dict(f, side="B" if side == BUY else "S")
        data = encode(t, wire)
        if batch is not None:
            batch.append(data)
        else:
            await self.packet([data], gap=gap)
        watched = f["stock_locate"] == LOCATE0 + sym and locate is None
        if not watched or t in "SR":
            self.filtered += 1
            return
        exp = self.model.process(t, sym, ref=f.get("order_ref", 0), nref=f.get("new_order_ref", 0),
                                 side=side, price=f.get("price", 0), shares=f.get("shares", 0))
        if exp is not None:
            self.expected.append(exp)

    async def raw(self, data, kind, gap=0, batch=None):
        """A message the parser must drop: kind is 'unknown' or 'len'."""
        if batch is not None:
            batch.append(data)
        else:
            await self.packet([data], gap=gap)
        if kind == "unknown":
            self.unknown += 1
        else:
            self.len_err += 1

    # ----------------------------------------------------------------- checks
    def counters(self):
        d = self.dut
        return tuple(int(x.value) for x in (
            d.par_unknown_count, d.par_len_err_count, d.flt_filtered_count,
            d.bk_miss_count, d.bk_table_full_count, d.bk_dup_count,
            d.bk_tbl_underflow_count, d.bk_outside_count, d.bk_subtick_count,
            d.bk_lvl_underflow_count))

    def expected_counters(self):
        return (self.unknown, self.len_err, self.filtered) + self.model.counters()

    def dfr(self):
        d = self.dut
        return (int(d.dfr_expected_seq.value), int(d.dfr_gap_count.value),
                int(d.dfr_dup_count.value), int(d.dfr_err_count.value),
                int(d.dfr_session_err_count.value))

    async def finish(self):
        self.stall = False
        self.hold = False
        await self.idle(1)
        for _ in range(40000):
            if len(self.got) >= len(self.expected):
                break
            await self.tick()
        await self.idle(60)
        assert self.got == self.expected, (
            f"bbo outputs differ: got {len(self.got)}, expected {len(self.expected)}\n"
            f" first mismatch at {next((i for i, (g, e) in enumerate(zip(self.got, self.expected)) if g != e), None)}\n"
            f" got {self.got[-3:]}\n exp {self.expected[-3:]}")
        assert self.counters() == self.expected_counters(), (
            f"counters differ: got {self.counters()}, expected {self.expected_counters()}")
        exp = (self.seq, self.gap, self.dup, 0, self.sess_err)
        assert self.dfr() == exp, (
            f"deframer (expected_seq, gap, dup, err, session_err): got {self.dfr()}, expected {exp}")


async def setup(dut, name="top"):
    t = Top(dut, name)
    await t.start()
    return t


# ---------------------------------------------------------------------- tests
@cocotb.test()
async def test_worked_example(dut):
    """The sequence of docs/design_order_book.md, section 7, from bytes to bbo_t."""
    t = await setup(dut)
    await t.msg("A", 0, order_ref=7001, side=BUY, price=100000, shares=500)
    await t.msg("A", 0, order_ref=7002, side=BUY, price=100000, shares=300)
    await t.msg("A", 0, order_ref=7003, side=BUY, price=99900, shares=200)
    await t.msg("E", 0, order_ref=7002, shares=100)
    await t.msg("D", 0, order_ref=7001)
    await t.msg("X", 0, order_ref=7002, shares=200)
    await t.msg("A", 0, order_ref=7004, side=SELL, price=100500, shares=300)
    await t.msg("A", 0, order_ref=7005, side=BUY, price=100050, shares=50)
    await t.idle()
    await t.finish()
    assert t.got[0] == (LOCATE0, (1, 100000, 500), EMPTY)
    assert t.got[4] == (LOCATE0, (1, 99900, 200), EMPTY)
    assert t.got[5] == (LOCATE0, (1, 99900, 200), (1, 100500, 300))
    assert len(t.got) == 7 and t.counters() == (0, 0, 0, 0, 0, 0, 0, 0, 1, 0)


@cocotb.test()
async def test_other_stocks_and_system_messages_are_filtered(dut):
    """Stocks that are not on the watchlist, S and R, never reach the book."""
    t = await setup(dut)
    await t.msg("A", 0, locate=UNWATCHED, order_ref=1, side=BUY, price=px(0, 10), shares=100)
    await t.msg("S", 0)
    await t.msg("R", 0)
    await t.msg("D", 0, locate=UNWATCHED, order_ref=1)
    await t.msg("A", 1, order_ref=2, side=SELL, price=px(1, 10), shares=70)
    await t.idle()
    await t.finish()
    assert len(t.got) == 1 and t.got[0][0] == LOCATE0 + 1
    assert t.counters()[2] == 4        # four messages dropped by the filter


@cocotb.test()
async def test_parser_drops_bad_messages(dut):
    """Unknown types and wrong lengths are dropped and counted; the next message is fine."""
    t = await setup(dut)
    await t.raw(b"Z" + bytes(11), "unknown")
    await t.raw(encode("A", dict(stock_locate=LOCATE0, order_ref=5, side="B", shares=10,
                                 price=px(0, 8)))[:-1], "len")
    await t.raw(encode("D", dict(stock_locate=LOCATE0, order_ref=5)) + b"\x00", "len")
    await t.msg("A", 0, order_ref=6, side=BUY, price=px(0, 8), shares=40)
    await t.idle()
    await t.finish()
    assert t.counters()[:3] == (1, 2, 0) and len(t.got) == 1


@cocotb.test()
async def test_back_pressure_reaches_the_input(dut):
    """With m_bbo not taken, the input stops; when it is taken again nothing is lost."""
    t = await setup(dut)
    t.hold = True
    sender = cocotb.start_soon(_burst(t))
    for _ in range(400):
        await t.tick()
    assert not sender.done(), "the input never stopped"
    assert len(t.got) == 0
    t.hold = False
    await sender
    await t.idle()
    await t.finish()
    assert t.max_tready_low > 100 and len(t.got) == 12


async def _burst(t):
    for i in range(12):
        await t.msg("A", 0, order_ref=100 + i, side=BUY, price=px(0, 10 + i), shares=10 + i)


@cocotb.test()
async def test_several_messages_in_one_packet(dut):
    """One MoldUDP64 packet with many messages, good and bad, for several stocks."""
    t = await setup(dut)
    batch = []
    await t.msg("A", 0, order_ref=11, side=BUY, price=px(0, 10), shares=100, batch=batch)
    await t.msg("A", 1, order_ref=12, side=SELL, price=px(1, 12), shares=50, batch=batch)
    await t.raw(b"Z" + bytes(7), "unknown", batch=batch)
    await t.msg("A", 0, locate=UNWATCHED, order_ref=13, side=BUY, price=px(0, 11), shares=5,
                batch=batch)
    await t.msg("E", 0, order_ref=11, shares=40, batch=batch)
    await t.msg("U", 1, order_ref=12, new_order_ref=14, side=SELL, price=px(1, 13), shares=50,
                batch=batch)
    await t.msg("D", 0, order_ref=11, batch=batch)
    await t.packet(batch)
    await t.packet([])                      # heartbeat at the next sequence number
    await t.idle()
    await t.finish()
    assert len(t.got) >= 4 and t.dfr()[0] == FIRST_SEQ + 7


@cocotb.test()
async def test_sequence_rules_reach_the_book(dut):
    """Gap: accepted. Stale: dropped, counted. Other session: dropped, counted."""
    t = await setup(dut)
    await t.msg("A", 0, order_ref=21, side=BUY, price=px(0, 10), shares=100)
    await t.stale()                         # message 1 again: must not reach the book
    await t.msg("A", 0, order_ref=22, side=BUY, price=px(0, 11), shares=100)
    await t.bad_session()                   # another session: must not reach the book
    t.skip(3)                               # three messages lost
    await t.msg("A", 0, order_ref=23, side=SELL, price=px(0, 20), shares=30)
    await t.heartbeat()
    await t.idle()
    await t.finish()
    assert t.dfr() == (FIRST_SEQ + 3 + 3, 1, 1, 0, 1) and len(t.got) == 3


@cocotb.test()
async def test_random_against_model(dut):
    """Random messages with gaps, bad messages and output back-pressure, against the model."""
    t = await setup(dut, "random")
    rng = t.rng
    t.stall = True
    live = []
    cover = dict(miss=0, full=0, dup=0, outside=0, sub=0)
    for i in range(2000):
        gap = rng.choice([0, 0, 0, 1, 2, 5])
        k = rng.random()
        if k < 0.03:
            await t.raw(bytes([ord("Z")]) + bytes(rng.randint(0, 39)), "unknown", gap)
            continue
        if k < 0.06:
            full = encode("D", dict(stock_locate=LOCATE0, order_ref=rng.randrange(1, REFN)))
            await t.raw(full[:rng.randint(1, len(full) - 1)], "len", gap)
            continue
        if k < 0.08 and t.seq > FIRST_SEQ + 1:
            await t.stale(gap)
            continue
        if k < 0.10:
            await t.bad_session(gap)
            continue
        if k < 0.11:
            await t.heartbeat(gap)
            continue
        if k < 0.13:
            t.skip(rng.randint(1, 5))           # the message below arrives after a gap
        ty = rng.choices("AFDECXUSR", [28, 5, 12, 12, 5, 12, 14, 3, 3])[0]
        if live and rng.random() < 0.6:
            ref, sym = rng.choice(live)
        else:
            ref, sym = rng.randrange(1, REFN), rng.randrange(N_SYMBOLS)
        nref = rng.randrange(1, REFN)
        side = rng.choice([BUY, SELL])
        off = rng.choice([3, 4, 5, 6, 7]) + 8 * rng.randrange(WINDOW // 8) if rng.random() < 0.9 \
            else rng.choice([-2, WINDOW + 1])
        price = px(sym, off)
        if rng.random() < 0.05 and price >= base_of(sym):
            price += rng.randint(1, TICK - 1)
        locate = UNWATCHED if rng.random() < 0.05 else None
        await t.msg(ty, sym, locate=locate, order_ref=ref, new_order_ref=nref, side=side,
                    price=price, shares=rng.randint(1, 120), gap=gap)
        if ty in "AFU" and locate is None:
            live.append((nref if ty == "U" else ref, sym))
            live = live[-30:]
    await t.idle()
    await t.finish()
    m = t.model
    cover.update(miss=m.miss, full=m.full, dup=m.dup, outside=m.lv.outside, sub=m.lv.subtick)
    cocotb.log.info(f"random coverage: {cover}, filtered {t.filtered}, unknown {t.unknown}, "
                    f"len {t.len_err}, {len(t.expected)} bbo outputs")
    if WAYS > 4:
        cover.pop("full")        # a wide table rarely fills here; order_table tests and the directed test cover it
    assert all(cover.values()), cover
    assert t.unknown > 10 and t.len_err > 10 and t.filtered > 10 and len(t.expected) > 100
    assert t.gap > 5 and t.dup > 5 and t.sess_err > 5, (t.gap, t.dup, t.sess_err)
