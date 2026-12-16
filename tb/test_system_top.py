"""cocotb tests for rtl/system_top.sv (docs/design_frontend.md section 8): the whole front end,
Ethernet frames in, Ethernet BBO frames out, configured and read through the register bus.

Frames come from model/frames.py (the same builder the eth_ip_udp_rx tests use); the expected
output frames come from the independent builder of test_bbo_udp_tx.py. The blocks are the real
rtl files. Profile: PROFILE=fit (default) or PROFILE=full in tb/Makefile (config/*.mk); the
tests of the fit profile set the watchlist by ticker, the full profile uses watch_all.
Set SEED=<n> to reproduce a random run.
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from model import frames
from model.itch_messages import encode
from test_bbo_udp_tx import expected_frame

SEED = int(os.environ.get("SEED", "1"))
FULL = int(os.environ.get("FULL", "0"))
N_SYMBOLS = int(os.environ.get("N_SYMBOLS", "4"))
N_WATCH = int(os.environ.get("N_WATCH", "4"))
SETS_LOG2 = int(os.environ.get("SETS_LOG2", "11"))
WINDOW_LOG2 = int(os.environ.get("WINDOW_LOG2", "10"))
SYM_W = max(1, (N_SYMBOLS - 1).bit_length())
# cycles the book needs to sweep its RAMs after a reset or a clear: the order table has 2^SETS_LOG2
# sets, price_levels clears 2^(SYM_W + 1 + WINDOW_LOG2 - 5) words (both sides of every stock)
SWEEP = max(1 << SETS_LOG2, 1 << (SYM_W + 1 + WINDOW_LOG2 - 5)) + 1000

SESSION = b"SYSTEMTST1"
CFG = frames.Config()                       # what the receiver accepts
OUT = {"dst_mac": 0x0242AC110002, "src_mac": 0x0242AC110001, "src_ip": 0x0A000064,
       "dst_ip": 0x0A000065, "port": 31000}  # what the sender puts in the BBO frames
LOCATE = 7
TICKER = "SPY"
BASE = 1_000_000                            # price of tick 0, in 1/10,000 dollars
TICK = 100

# register words (docs/design_frontend.md 7.2) and counters (config/counters.txt)
CTRL, MAC_HI, MAC_LO, DST_IP, UDP_PORT = 0x0, 0x1, 0x2, 0x3, 0x4
OSMAC_HI, OSMAC_LO, ODMAC_HI, ODMAC_LO, OSRC_IP, ODST_IP, OPORT = 0x5, 0x6, 0x7, 0x8, 0x9, 0xA, 0xB
WATCH0, CNT0 = 0x100, 0x400
C = {"mac_drop": 0, "ip_drop": 2, "frames_ok": 9, "frames_sent": 10, "gap": 11, "filtered": 17, "miss": 18,
     "clear_count": 28}


def new_rng(name):
    return random.Random(f"{SEED}-{name}")


class Sys:
    def __init__(self, dut, name):
        self.dut = dut
        self.rng = new_rng(name)
        self.out = []                 # finished BBO frames (bytes)
        self._cur = bytearray()
        self.stall = False
        self.hold = False
        self.seq = 1                  # MoldUDP64 sequence number of the next message
        cocotb.log.info(f"{name}: SEED={SEED} FULL={FULL} N_SYMBOLS={N_SYMBOLS}")

    async def start(self):
        d = self.dut
        d.rst.value = 1
        for s in ("s_axis_tvalid", "s_axis_tlast", "cfg_wr_valid", "cfg_rd_valid", "m_axis_tready"):
            getattr(d, s).value = 0
        d.s_axis_tdata.value = 0
        d.s_axis_tkeep.value = 0
        d.cfg_wr_addr.value = 0
        d.cfg_wr_data.value = 0
        d.cfg_rd_addr.value = 0
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(4):
            await self.tick()
        d.rst.value = 0
        await self.tick()
        cocotb.start_soon(self.monitor())

    async def tick(self):
        await RisingEdge(self.dut.clk)
        await Timer(1, unit="ns")

    async def monitor(self):
        d = self.dut
        ready = 0
        while True:
            await RisingEdge(d.clk)
            if int(d.m_axis_tvalid.value) and ready:
                data = int(d.m_axis_tdata.value).to_bytes(8, "little")
                keep = int(d.m_axis_tkeep.value)
                self._cur += data[:bin(keep).count("1")]
                if int(d.m_axis_tlast.value):
                    self.out.append(bytes(self._cur))
                    self._cur = bytearray()
            ready = 0 if (self.hold or (self.stall and self.rng.random() < 0.6)) else 1
            await Timer(1, unit="ns")
            d.m_axis_tready.value = ready

    # ------------------------------------------------------------------ register bus
    async def write(self, addr, data):
        d = self.dut
        d.cfg_wr_valid.value = 1
        d.cfg_wr_addr.value = addr
        d.cfg_wr_data.value = data
        await self.tick()
        d.cfg_wr_valid.value = 0

    async def read(self, addr):
        d = self.dut
        d.cfg_rd_valid.value = 1
        d.cfg_rd_addr.value = addr
        await self.tick()
        d.cfg_rd_valid.value = 0
        await RisingEdge(d.clk)
        assert int(d.cfg_rd_data_valid.value) == 1
        v = int(d.cfg_rd_data.value)
        await Timer(1, unit="ns")
        return v

    async def counter(self, name):
        return await self.read(CNT0 + C[name])

    async def configure(self, enable=True):
        await self.write(MAC_HI, int.from_bytes(CFG.mac, "big") >> 32)
        await self.write(MAC_LO, int.from_bytes(CFG.mac, "big") & 0xFFFFFFFF)
        await self.write(DST_IP, CFG.dst_ip)
        await self.write(UDP_PORT, CFG.udp_port)
        await self.write(OSMAC_HI, OUT["src_mac"] >> 32)
        await self.write(OSMAC_LO, OUT["src_mac"] & 0xFFFFFFFF)
        await self.write(ODMAC_HI, OUT["dst_mac"] >> 32)
        await self.write(ODMAC_LO, OUT["dst_mac"] & 0xFFFFFFFF)
        await self.write(OSRC_IP, OUT["src_ip"])
        await self.write(ODST_IP, OUT["dst_ip"])
        await self.write(OPORT, OUT["port"])
        if not FULL:     # watch entry 0: ticker, base price of its book entry
            t = int.from_bytes(TICKER.encode().ljust(8, b" "), "big")
            await self.write(WATCH0, t >> 32)
            await self.write(WATCH0 + 1, t & 0xFFFFFFFF)
            await self.write(WATCH0 + 2, BASE)
        else:            # base price by stock locate; the directory copies it to the book entry
            await self.write(0x10000 + LOCATE, BASE)
        await self.write(CTRL, (2 if enable else 0) | (1 if FULL else 0))

    # ------------------------------------------------------------------ frames in
    async def send_frame(self, frame):
        d = self.dut
        beats = frames.to_beats(frame)
        for i, (data, keep, last) in enumerate(beats):
            d.s_axis_tdata.value = data
            d.s_axis_tkeep.value = keep
            d.s_axis_tlast.value = int(last)
            d.s_axis_tvalid.value = 1
            while True:
                await RisingEdge(d.clk)
                if int(d.s_axis_tready.value):
                    break
            await Timer(1, unit="ns")
        d.s_axis_tvalid.value = 0
        d.s_axis_tlast.value = 0

    async def send_msgs(self, msgs, **frame_kw):
        """One frame holding one MoldUDP64 packet with these messages (wire bytes)."""
        pkt = frames.mold_packet(SESSION, self.seq, msgs)
        self.seq += len(msgs)
        await self.send_frame(frames.build_frame(CFG, pkt, **frame_kw))

    async def drain(self, cycles=None):
        for _ in range(SWEEP if cycles is None else cycles):
            await self.tick()


def r_msg():
    return encode("R", {"stock_locate": LOCATE, "stock": TICKER.encode().ljust(8, b" ")})


def add(ref, side, shares, price):
    return encode("A", {"stock_locate": LOCATE, "order_ref": ref, "side": side, "shares": shares,
                        "price": price, "stock": TICKER.encode().ljust(8, b" ")})


def bbo(bid=None, ask=None):
    b = {"locate": LOCATE, "bid_px": 0, "bid_qty": 0, "ask_px": 0, "ask_qty": 0,
         "bid_valid": 0, "ask_valid": 0}
    if bid:
        b.update(bid_px=bid[0], bid_qty=bid[1], bid_valid=1)
    if ask:
        b.update(ask_px=ask[0], ask_qty=ask[1], ask_valid=1)
    return b


def px(ticks):
    return BASE + ticks * TICK


async def start_ready(dut, name, enable=True):
    s = Sys(dut, name)
    await s.start()
    await s.configure(enable)
    return s


@cocotb.test()
async def test_registers_and_enable(dut):
    """A frame is not accepted until the enable bit is set; counters start at 0 and read back."""
    s = await start_ready(dut, "enable", enable=False)
    assert int(dut.s_axis_tready.value) == 0
    frame = frames.build_frame(CFG, frames.mold_packet(SESSION, 1, [r_msg()]))
    data, keep, last = frames.to_beats(frame)[0]
    dut.s_axis_tdata.value, dut.s_axis_tkeep.value, dut.s_axis_tlast.value = data, keep, int(last)
    dut.s_axis_tvalid.value = 1             # offered for 20 cycles with the data path held
    for _ in range(20):
        await s.tick()
    dut.s_axis_tvalid.value = 0
    await s.tick()
    assert await s.counter("frames_ok") == 0 and await s.read(CNT0 + 8) == 0     # no frame, no trunc
    assert await s.read(MAC_LO) == int.from_bytes(CFG.mac, "big") & 0xFFFFFFFF
    assert await s.read(UDP_PORT) == CFG.udp_port
    for k in range(29):
        assert await s.read(CNT0 + k) == 0, k
    await s.write(CTRL, 2 | FULL)
    await s.tick()
    assert int(dut.s_axis_tready.value) == 1


@cocotb.test()
async def test_frame_to_bbo_frame(dut):
    """R, then a buy and a sell: each change of the best bid or ask is one output frame with
    every field of the bbo_udp_tx format; counters read back through the bus."""
    s = await start_ready(dut, "bbo")
    await s.send_msgs([r_msg()])
    await s.send_msgs([add(1, "B", 100, px(50))])
    await s.send_msgs([add(2, "S", 70, px(60))])
    await s.send_msgs([add(3, "B", 25, px(50))])        # same price: bid quantity 125
    await s.drain()
    want = [bbo(bid=(px(50), 100)), bbo(bid=(px(50), 100), ask=(px(60), 70)),
            bbo(bid=(px(50), 125), ask=(px(60), 70))]
    assert [bytes(f) for f in s.out] == [expected_frame(b, i, OUT) for i, b in enumerate(want)]
    assert await s.counter("frames_ok") == 4
    assert await s.counter("frames_sent") == 3
    assert await s.counter("mac_drop") == 0 and await s.counter("gap") == 0


@cocotb.test()
async def test_unwatched_stock_and_faults(dut):
    """A stock that is not on the watchlist is filtered; a wrong MAC and a wrong IP are dropped
    by their own counters and nothing reaches the book."""
    s = await start_ready(dut, "faults")
    await s.send_msgs([r_msg()])
    other = encode("A", {"stock_locate": LOCATE + 1, "order_ref": 9, "side": "B", "shares": 5,
                         "price": px(10), "stock": b"ZZZZ    "})
    await s.send_msgs([other])
    pkt = frames.mold_packet(SESSION, s.seq, [add(1, "B", 10, px(20))])
    await s.send_frame(frames.build_frame(CFG, pkt, mac=bytes.fromhex("0200000000ff")))
    await s.send_frame(frames.build_frame(CFG, pkt, dst_ip=CFG.dst_ip + 1))
    await s.drain()
    assert s.out == []
    assert await s.counter("mac_drop") == 1
    assert await s.counter("ip_drop") == 1
    assert await s.counter("filtered") >= 1


@cocotb.test()
async def test_back_pressure_on_output(dut):
    """Random back-pressure on m_axis: the same frames come out in the same order."""
    s = await start_ready(dut, "stall")
    s.stall = True
    await s.send_msgs([r_msg()])
    want = []
    for i in range(12):
        t = 10 + i
        await s.send_msgs([add(100 + i, "B", 10 + i, px(t))])
        want.append(bbo(bid=(px(t), 10 + i)))
    await s.drain()
    assert [bytes(f) for f in s.out] == [expected_frame(b, i, OUT) for i, b in enumerate(want)]


@cocotb.test()
async def test_system_event_clears_the_book(dut):
    """System Event O clears the book and the directory: the next day starts empty and the
    stock is known again only after its R message."""
    s = await start_ready(dut, "clear")
    await s.send_msgs([r_msg()])
    await s.send_msgs([add(1, "B", 100, px(50))])
    await s.send_msgs([encode("D", {"stock_locate": LOCATE, "order_ref": 777})])   # unknown order: miss
    await s.drain()          # nothing may be in flight when the clear comes (limit 1 of section 3)
    miss, flt = await s.counter("miss"), await s.counter("filtered")
    assert miss == 1
    await s.send_msgs([encode("S", {"event_code": "O"})])
    await s.drain()
    # the clear empties the tables, not the counters: the book counter is kept and the
    # System Event itself (dropped by the filter, as every S) is counted
    assert await s.counter("miss") == miss
    assert await s.counter("filtered") == flt + 1
    if not FULL:        # the fit directory forgets its entries; the full lookup RAM is not swept
        before = await s.counter("filtered")
        await s.send_msgs([add(3, "B", 1, px(70))])      # stock unknown until its R message
        await s.drain(100)
        assert await s.counter("filtered") == before + 1
    await s.send_msgs([r_msg()])
    await s.send_msgs([add(2, "B", 40, px(50))])         # without the clear: quantity 140
    await s.drain()
    assert [bytes(f) for f in s.out] == [
        expected_frame(bbo(bid=(px(50), 100)), 0, OUT),
        expected_frame(bbo(bid=(px(50), 40)), 1, OUT)]
    assert await s.counter("clear_count") == 1


@cocotb.test()
async def test_book_counters_in_map_order(dut):
    """Each book counter has its own count, read at its index of config/counters.txt: 4 deletes of
    unknown orders (miss), 3 orders outside the price window, 2 off-tick prices (subtick), 1
    duplicate order reference, 1 cancel of more shares than the order holds (tbl_underflow), 1
    2 duplicate R messages (dir_dup) and, in the fit profile, 1 watch entry never seen (dir_missing)."""
    s = await start_ready(dut, "counters")
    if not FULL:        # a second watch entry whose stock never appears (dir_missing)
        t = int.from_bytes(b"ZZZZ    ", "big")
        await s.write(WATCH0 + 3, t >> 32)
        await s.write(WATCH0 + 4, t & 0xFFFFFFFF)
    await s.send_msgs([r_msg()])
    await s.send_msgs([r_msg()])
    await s.send_msgs([r_msg()])                                                  # 2 duplicate R (dir_dup)
    await s.send_msgs([add(1, "B", 10, px(50))])
    await s.send_msgs([add(1, "B", 10, px(50))])                                  # duplicate
    for i in range(3):
        await s.send_msgs([add(10 + i, "B", 5, BASE + 1_000_000 + i * TICK)])     # far outside
    for i in range(2):
        await s.send_msgs([add(20 + i, "S", 5, px(60 + i) + 5)])                  # off tick
    for i in range(4):
        await s.send_msgs([encode("D", {"stock_locate": LOCATE, "order_ref": 900 + i})])
    await s.send_msgs([encode("X", {"stock_locate": LOCATE, "order_ref": 20, "shares": 50})])
    await s.drain()
    got = {k: await s.read(CNT0 + k) for k in (18, 19, 20, 21, 22, 23, 24, 25, 26, 27)}
    want = {18: 4, 19: 0, 20: 3, 21: 2, 22: 1, 23: 1, 24: 0, 25: 0, 26: 2, 27: 0 if FULL else 1}
    assert got == want, got


@cocotb.test()
async def test_one_add_into_an_idle_pipeline(dut):
    """One add order into an empty pipeline after the reset sweep: the BBO frame is equal to the
    model, and in the fit profile its first beat comes 49 cycles after the last input beat, the
    number in results/latency_report.md. This is also the run that docs/img/waveform.svg shows."""
    s = await start_ready(dut, "one_add")
    await s.send_msgs([r_msg()])
    await s.drain()                                  # reset sweep done, pipeline empty
    d, n, stamp = dut, 0, {}

    async def watch():
        nonlocal n
        while True:
            await RisingEdge(d.clk)
            n += 1
            if int(d.s_axis_tvalid.value) and int(d.s_axis_tready.value) and int(d.s_axis_tlast.value):
                stamp["last_in"] = n
            if "last_in" in stamp and "first_out" not in stamp and int(d.m_axis_tvalid.value) \
                    and int(d.m_axis_tready.value):
                stamp["first_out"] = n

    cocotb.start_soon(watch())
    await s.send_msgs([add(1, "B", 100, px(50))])
    await s.drain(300)
    assert [bytes(f) for f in s.out] == [expected_frame(bbo(bid=(px(50), 100)), 0, OUT)]
    cycles = stamp["first_out"] - stamp["last_in"]
    cocotb.log.info(f"last input beat to first output beat: {cycles} cycles")
    if not FULL:
        assert cycles == 49, cycles
