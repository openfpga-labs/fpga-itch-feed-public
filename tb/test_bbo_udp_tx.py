"""cocotb tests for rtl/bbo_udp_tx.sv (docs/design_frontend.md, section 5).

The expected frame is built in Python from the layout of section 5 (struct.pack, and an
RFC 1071 checksum written separately from the RTL) and compared byte by byte with the frame
the block sends. A coroutine looks at every clock edge and records every transfer on both
sides; it also checks the AXI-Stream rules (valid and the data held until tready), tkeep and
tlast, and the cycle of the first beat after a bbo_t is accepted.
Set SEED=<n> to reproduce a random run.
"""
import os
import random
import struct

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

SEED = int(os.environ.get("SEED", "1"))
BEATS = 9

DST_MAC = 0x0123456789AB
SRC_MAC = 0xFEDCBA987654
SRC_IP = 0xC0A80001            # 192.168.0.1
DST_IP = 0xE0000101            # 224.0.1.1
PORT = 26477


def pack_bbo(b):
    """bbo_t as an integer: locate [145:130], bid_px [129:98], bid_qty [97:66], ask_px [65:34],
    ask_qty [33:2], bid_valid [1], ask_valid [0]."""
    return ((b["locate"] << 130) | (b["bid_px"] << 98) | (b["bid_qty"] << 66) |
            (b["ask_px"] << 34) | (b["ask_qty"] << 2) | (b["bid_valid"] << 1) | b["ask_valid"])


def rfc1071(data):
    """Internet checksum of `data` (ones' complement of the ones' complement sum of 16-bit words)."""
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack(f">{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def expected_frame(b, seq, cfg):
    payload = struct.pack(
        ">IBBHIIII", seq & 0xFFFFFFFF, b["bid_valid"] | (b["ask_valid"] << 1), 0, b["locate"],
        b["bid_px"] if b["bid_valid"] else 0, b["bid_qty"] if b["bid_valid"] else 0,
        b["ask_px"] if b["ask_valid"] else 0, b["ask_qty"] if b["ask_valid"] else 0)
    assert len(payload) == 24
    ip = struct.pack(">BBHHHBBHII", 0x45, 0, 52, 0, 0x4000, 64, 17, 0, cfg["src_ip"], cfg["dst_ip"])
    ip = ip[:10] + struct.pack(">H", rfc1071(ip)) + ip[12:]
    udp = struct.pack(">HHHH", cfg["port"], cfg["port"], 32, 0)
    eth = cfg["dst_mac"].to_bytes(6, "big") + cfg["src_mac"].to_bytes(6, "big") + b"\x08\x00"
    frame = eth + ip + udp + payload
    assert len(frame) == 66
    return frame


def default_cfg():
    return {"dst_mac": DST_MAC, "src_mac": SRC_MAC, "src_ip": SRC_IP, "dst_ip": DST_IP, "port": PORT}


def random_bbo(rng):
    return {"locate": rng.getrandbits(16),
            "bid_px": rng.getrandbits(32), "bid_qty": rng.getrandbits(32),
            "ask_px": rng.getrandbits(32), "ask_qty": rng.getrandbits(32),
            "bid_valid": rng.getrandbits(1), "ask_valid": rng.getrandbits(1)}


class Bench:
    def __init__(self, dut, rng, p_valid=1.0, p_ready=1.0):
        self.dut, self.rng = dut, rng
        self.p_valid, self.p_ready = p_valid, p_ready
        self.todo = []                 # bbo dicts still to send
        self.cur = None                # bbo on s_bbo, held until accepted
        self.accepted = []             # (cycle, bbo)
        self.frames = []               # (first beat cycle, last beat cycle, bytes)
        self.errors = []
        self.cycle = 0
        self._beats = []
        self._first = None
        self._prev = None              # (valid, ready, data, keep, last) of the last cycle

    def set_cfg(self, cfg):
        d = self.dut
        d.cfg_out_dst_mac.value = cfg["dst_mac"]
        d.cfg_out_src_mac.value = cfg["src_mac"]
        d.cfg_out_src_ip.value = cfg["src_ip"]
        d.cfg_out_dst_ip.value = cfg["dst_ip"]
        d.cfg_out_port.value = cfg["port"]

    async def start(self, cfg=None):
        d = self.dut
        d.rst.value = 1
        d.s_bbo_valid.value = 0
        d.s_bbo.value = 0
        d.m_axis_tready.value = 0
        self.set_cfg(cfg or default_cfg())
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        cocotb.start_soon(self._loop())

    async def _loop(self):
        d, rng = self.dut, self.rng
        while True:
            await RisingEdge(d.clk)
            self.cycle += 1
            # a read right after the edge shows the values of the cycle that just ended
            sv, sr = int(d.s_bbo_valid.value), int(d.s_bbo_ready.value)
            mv, mr = int(d.m_axis_tvalid.value), int(d.m_axis_tready.value)
            data, keep, last = int(d.m_axis_tdata.value), int(d.m_axis_tkeep.value), int(d.m_axis_tlast.value)
            if self._prev is not None:
                pv, pr, pdata, pkeep, plast = self._prev
                if pv and not pr and not (mv and data == pdata and keep == pkeep and last == plast):
                    self.errors.append(f"cycle {self.cycle}: valid or data changed before tready")
            self._prev = (mv, mr, data, keep, last)
            if sv and sr:
                self.accepted.append((self.cycle, self.cur))
                self.cur = None
            if mv and mr:
                if not self._beats:
                    self._first = self.cycle
                self._beats.append((data, keep, last))
                n = len(self._beats)
                if (last == 1) != (n == BEATS):
                    self.errors.append(f"cycle {self.cycle}: tlast={last} on beat {n}")
                if keep != (0x03 if n == BEATS else 0xFF):
                    self.errors.append(f"cycle {self.cycle}: tkeep={keep:#x} on beat {n}")
                if last:
                    frame = b"".join(x[0].to_bytes(8, "little") for x in self._beats)[:66]
                    self.frames.append((self._first, self.cycle, frame))
                    self._beats = []
            # drive the next cycle
            if self.cur is None and self.todo and rng.random() < self.p_valid:
                self.cur = self.todo.pop(0)
            d.s_bbo_valid.value = int(self.cur is not None)
            d.s_bbo.value = pack_bbo(self.cur) if self.cur is not None else rng.getrandbits(146)
            d.m_axis_tready.value = int(rng.random() < self.p_ready)

    def send(self, bbos):
        self.todo.extend(bbos)
        self.n_sent = getattr(self, "n_sent", 0) + len(bbos)

    async def drain(self, extra=15, max_cycles=100000):
        for _ in range(max_cycles):
            if len(self.frames) >= getattr(self, "n_sent", 0):
                break
            await RisingEdge(self.dut.clk)
        else:
            raise AssertionError(f"timeout: {len(self.frames)} of {self.n_sent} frames after {max_cycles} cycles")
        for _ in range(extra):
            await RisingEdge(self.dut.clk)

    def check(self, cfg=None, first_seq=0):
        cfg = cfg or default_cfg()
        assert not self.errors, self.errors[:5]
        assert len(self.frames) == len(self.accepted), (len(self.frames), len(self.accepted))
        for i, ((_, bbo), (c0, c1, frame)) in enumerate(zip(self.accepted, self.frames)):
            exp = expected_frame(bbo, first_seq + i, cfg)
            assert frame == exp, f"frame {i}:\n got {frame.hex()}\n exp {exp.hex()}"


@cocotb.test()
async def test_one_frame_every_field(dut):
    """One bbo_t, both sides valid: every byte of the frame, the first beat one cycle after
    the bbo_t is accepted, and 9 beats."""
    rng = random.Random(f"{SEED}-one")
    b = Bench(dut, rng)
    await b.start()
    bbo = {"locate": 0xABCD, "bid_px": 0x11223344, "bid_qty": 0x55667788,
           "ask_px": 0x99AABBCC, "ask_qty": 0xDDEEFF01, "bid_valid": 1, "ask_valid": 1}
    b.send([bbo])
    await b.drain()
    b.check()
    (acc_cycle, _), (first, last, _) = b.accepted[0], b.frames[0]
    assert first == acc_cycle + 1, (acc_cycle, first)
    assert last == first + 8
    assert int(dut.frames_sent.value) == 1


@cocotb.test()
async def test_invalid_side_sent_as_zero(dut):
    """A side that is not valid has price and quantity 0 in the frame and its flag bit 0."""
    rng = random.Random(f"{SEED}-valid")
    b = Bench(dut, rng)
    await b.start()
    base = {"locate": 7, "bid_px": 0xDEADBEEF, "bid_qty": 0xCAFEF00D,
            "ask_px": 0x12345678, "ask_qty": 0x9ABCDEF0}
    b.send([dict(base, bid_valid=v1, ask_valid=v2) for v1 in (0, 1) for v2 in (0, 1)])
    await b.drain()
    b.check()
    flags = [f[42 + 4] for _, _, f in b.frames]
    assert flags == [0, 2, 1, 3], flags


@cocotb.test()
async def test_checksum_for_several_configurations(dut):
    """The IPv4 header checksum for addresses that make the sum carry, wrap and fold twice."""
    rng = random.Random(f"{SEED}-cksum")
    cfgs = [default_cfg(),
            dict(default_cfg(), src_ip=0xFFFFFFFF, dst_ip=0xFFFFFFFF),
            dict(default_cfg(), src_ip=0, dst_ip=0),
            dict(default_cfg(), src_ip=0xFFFF0000, dst_ip=0x0000FFFF),
            dict(default_cfg(), src_ip=0x0A000001, dst_ip=0xEFFFFFFA, port=0xFFFF),
            # header sum 0x1FFFF: the first fold gives 0x10000, so the second fold is needed
            dict(default_cfg(), src_ip=0xFFFF0001, dst_ip=0x3ABA0000)]
    cfgs += [dict(default_cfg(), src_ip=rng.getrandbits(32), dst_ip=rng.getrandbits(32),
                  src_mac=rng.getrandbits(48), dst_mac=rng.getrandbits(48),
                  port=rng.getrandbits(16)) for _ in range(30)]
    b = Bench(dut, rng)
    await b.start(cfgs[0])
    for n, cfg in enumerate(cfgs):
        b.frames.clear()
        b.accepted.clear()
        b.n_sent = 0
        b.set_cfg(cfg)
        b.send([random_bbo(rng)])
        await b.drain()
        b.check(cfg, first_seq=n)


@cocotb.test()
async def test_back_to_back_rate(dut):
    """A stream of bbo_t with no gaps: every frame correct, sequence numbers 0, 1, 2 ...,
    and a new frame starts at most every 10 cycles (the book needs at least 14)."""
    rng = random.Random(f"{SEED}-b2b")
    b = Bench(dut, rng)
    await b.start()
    b.send([random_bbo(rng) for _ in range(100)])
    await b.drain()
    b.check()
    gaps = [b.accepted[i + 1][0] - b.accepted[i][0] for i in range(len(b.accepted) - 1)]
    assert max(gaps) <= 10 and min(gaps) >= 10, (min(gaps), max(gaps))
    assert int(dut.frames_sent.value) == 100


@cocotb.test()
async def test_back_pressure_and_gaps(dut):
    """Random tready low and random gaps on the input: every frame is still exact and the
    valid and data rules of the output hold."""
    rng = random.Random(f"{SEED}-stall")
    b = Bench(dut, rng, p_valid=0.4, p_ready=0.5)
    await b.start()
    b.send([random_bbo(rng) for _ in range(150)])
    await b.drain()
    b.check()
    assert int(dut.frames_sent.value) == 150


@cocotb.test()
async def test_reset_restarts_sequence(dut):
    """Reset in the middle of a frame drops it, and the next frame has sequence number 0."""
    rng = random.Random(f"{SEED}-rst")
    b = Bench(dut, rng, p_ready=0.5)
    await b.start()
    b.send([random_bbo(rng) for _ in range(3)])
    await b.drain()
    b.check()
    # a frame in flight, then reset
    b.todo.append(random_bbo(rng))
    for _ in range(4):
        await RisingEdge(dut.clk)
    dut.rst.value = 1
    b.cur = None
    b.todo.clear()
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)
    b._beats = []                  # beats of the dropped frame
    assert int(dut.frames_sent.value) == 0
    b._prev = None
    b.errors.clear()
    b.frames.clear()
    b.accepted.clear()
    b.n_sent = 0
    b.send([random_bbo(rng) for _ in range(2)])
    await b.drain()
    b.check(first_seq=0)
