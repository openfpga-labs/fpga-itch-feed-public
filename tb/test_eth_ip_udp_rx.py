"""cocotb tests for rtl/eth_ip_udp_rx.sv (docs/design_frontend.md, section 4).

Frames are built in Python field by field (struct.pack, and an RFC 1071 checksum written
separately from the RTL). A model of the rules of section 4.1 and 4.2, also written here and
not from the RTL, gives for each frame the counter that must go up and the bytes that must come
out. A coroutine looks at every clock edge and records every transfer on both sides; it also
checks the AXI-Stream rules on the output (valid and the data held until tready, tkeep all ones
except on the last beat, where it is contiguous from lane 0).
Set SEED=<n> to reproduce a random run.
"""
import os
import random
import struct

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

SEED = int(os.environ.get("SEED", "1"))

MAC = 0x01005E000101           # a multicast MAC, as a feed would use
DST_IP = 0xE0000101            # 224.0.1.1
PORT = 26477
SRC_MAC = 0x0A0B0C0D0E0F
SRC_IP = 0xC0A80001

COUNTERS = ["mac_drop_count", "type_drop_count", "ip_drop_count", "len_drop_count",
            "frag_drop_count", "proto_drop_count", "csum_drop_count", "port_drop_count",
            "trunc_count", "frames_ok"]


def rfc1071(data):
    """Internet checksum: ones' complement of the ones' complement sum of 16-bit words."""
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack(f">{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def build_frame(payload, **o):
    """Ethernet + IPv4 + UDP frame around `payload`. Keyword overrides change one field."""
    udp_len = o.get("udp_len", 8 + len(payload))
    tot_len = o.get("tot_len", 20 + udp_len)
    ip = struct.pack(">BBHHHBBHII",
                     o.get("verihl", 0x45), 0, tot_len, o.get("ident", 0x1234),
                     o.get("frag", 0x4000), 64, o.get("proto", 17), 0,
                     o.get("src_ip", SRC_IP), o.get("dst_ip", DST_IP))
    csum = o.get("csum", rfc1071(ip))
    ip = ip[:10] + struct.pack(">H", csum) + ip[12:]
    udp = struct.pack(">HHHH", o.get("sport", 5000), o.get("dport", PORT), udp_len,
                      o.get("ucsum", 0xBEEF))
    eth = (o.get("mac", MAC).to_bytes(6, "big") + SRC_MAC.to_bytes(6, "big")
           + struct.pack(">H", o.get("etype", 0x0800)))
    return eth + ip + udp + payload + o.get("pad", b"")


def model(frame, cfg):
    """Expected (counter name, forwarded bytes or None) for one frame, from section 4."""
    if len(frame) < 42:
        return "trunc_count", None
    u16 = lambda i: (frame[i] << 8) | frame[i + 1]
    tot, frag, udp_len = u16(16), u16(20), u16(38)
    hdr_sum = sum(u16(14 + 2 * k) for k in range(10))
    while hdr_sum >> 16:
        hdr_sum = (hdr_sum & 0xFFFF) + (hdr_sum >> 16)
    checks = [
        ("mac_drop_count", int.from_bytes(frame[0:6], "big") != cfg["mac"]),
        ("type_drop_count", u16(12) != 0x0800),
        ("ip_drop_count", frame[14] != 0x45),
        ("len_drop_count", tot < 28),
        ("frag_drop_count", (frag & 0x3FFF) != 0),
        ("proto_drop_count", frame[23] != 17),
        ("csum_drop_count", hdr_sum != 0xFFFF),
        ("ip_drop_count", int.from_bytes(frame[30:34], "big") != cfg["dst_ip"]),
        ("port_drop_count", u16(36) != cfg["port"]),
        ("len_drop_count", udp_len < 8 or udp_len != tot - 20),
    ]
    for name, bad in checks:
        if bad:
            return name, None
    n = udp_len - 8
    if n == 0:
        return "frames_ok", None
    payload = frame[42:42 + n]
    if len(payload) == 0:
        return "trunc_count", None           # exactly 42 bytes: nothing to forward
    if len(payload) < n:
        return "trunc_count", payload        # forwarded as far as it goes
    return "frames_ok", payload


def good_frame(rng, n=None, pad=0):
    n = rng.randint(1, 200) if n is None else n
    return build_frame(bytes(rng.getrandbits(8) for _ in range(n)),
                       pad=bytes(rng.getrandbits(8) for _ in range(pad)))


def default_cfg():
    return {"mac": MAC, "dst_ip": DST_IP, "port": PORT}


class Bench:
    def __init__(self, dut, rng, p_gap=0.0, p_ready=1.0):
        self.dut, self.rng = dut, rng
        self.p_gap, self.p_ready = p_gap, p_ready
        self.todo = []                 # frames (bytes) still to send
        self.beats = []                # beats of the frame being sent
        self.offered = None            # (data, keep, last) held on the bus
        self.sent = 0                  # frames fully accepted
        self.out = []                  # packets received, bytes
        self._cur = b""
        self.errors = []
        self.cycle = 0
        self._prev = None

    async def start(self, cfg=None):
        d = self.dut
        cfg = cfg or default_cfg()
        d.rst.value = 1
        d.s_axis_tvalid.value = 0
        d.s_axis_tdata.value = 0
        d.s_axis_tkeep.value = 0
        d.s_axis_tlast.value = 0
        d.m_axis_tready.value = 0
        d.cfg_mac.value = cfg["mac"]
        d.cfg_dst_ip.value = cfg["dst_ip"]
        d.cfg_udp_port.value = cfg["port"]
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        cocotb.start_soon(self._loop())

    @staticmethod
    def to_beats(frame):
        beats = []
        for i in range(0, len(frame), 8):
            chunk = frame[i:i + 8]
            beats.append((int.from_bytes(chunk.ljust(8, b"\x00"), "little"),
                          (1 << len(chunk)) - 1, int(i + 8 >= len(frame))))
        return beats

    async def _loop(self):
        d, rng = self.dut, self.rng
        while True:
            await RisingEdge(d.clk)
            self.cycle += 1
            sv, sr = int(d.s_axis_tvalid.value), int(d.s_axis_tready.value)
            mv, mr = int(d.m_axis_tvalid.value), int(d.m_axis_tready.value)
            data, keep, last = int(d.m_axis_tdata.value), int(d.m_axis_tkeep.value), int(d.m_axis_tlast.value)
            if self._prev is not None:
                pv, pr, pd, pk, pl = self._prev
                if pv and not pr and not (mv and data == pd and keep == pk and last == pl):
                    self.errors.append(f"cycle {self.cycle}: output changed before tready")
            self._prev = (mv, mr, data, keep, last)
            if sv and sr:                          # input beat taken
                self.offered = None
                if self.beats[0][2]:
                    self.sent += 1
                self.beats.pop(0)
            if mv and mr:                          # output beat taken
                if not last and keep != 0xFF:
                    self.errors.append(f"cycle {self.cycle}: tkeep {keep:#x} before tlast")
                if keep == 0 or (keep & (keep + 1)):
                    self.errors.append(f"cycle {self.cycle}: tkeep {keep:#x} not contiguous from lane 0")
                n = bin(keep).count("1")
                self._cur += data.to_bytes(8, "little")[:n]
                if last:
                    self.out.append(self._cur)
                    self._cur = b""
            # drive the next cycle
            if self.offered is None:
                if not self.beats and self.todo:
                    self.beats = self.to_beats(self.todo.pop(0))
                if self.beats and rng.random() >= self.p_gap:
                    self.offered = self.beats[0]
            if self.offered is None:
                d.s_axis_tvalid.value = 0
                d.s_axis_tdata.value = rng.getrandbits(64)
                d.s_axis_tkeep.value = rng.getrandbits(8)
                d.s_axis_tlast.value = rng.getrandbits(1)
            else:
                d.s_axis_tvalid.value = 1
                d.s_axis_tdata.value, d.s_axis_tkeep.value, d.s_axis_tlast.value = self.offered
            d.m_axis_tready.value = int(rng.random() < self.p_ready)

    def send(self, frames):
        self.todo.extend(frames)
        self.n_frames = getattr(self, "n_frames", 0) + len(frames)

    async def drain(self, extra=30, max_cycles=200000):
        for _ in range(max_cycles):
            if self.sent >= self.n_frames and not self.todo and not self.beats:
                break
            await RisingEdge(self.dut.clk)
        else:
            raise AssertionError(f"timeout: {self.sent} of {self.n_frames} frames taken")
        for _ in range(extra):
            await RisingEdge(self.dut.clk)

    def counters(self):
        return {c: int(getattr(self.dut, c).value) for c in COUNTERS}

    def check(self, frames, cfg=None):
        cfg = cfg or default_cfg()
        assert not self.errors, self.errors[:5]
        exp_cnt = {c: 0 for c in COUNTERS}
        exp_out = []
        for f in frames:
            name, fwd = model(f, cfg)
            exp_cnt[name] += 1
            if fwd is not None:
                exp_out.append(fwd)
        got = self.counters()
        assert got == exp_cnt, f"counters\n got {got}\n exp {exp_cnt}"
        assert len(self.out) == len(exp_out), (len(self.out), len(exp_out))
        for i, (g, e) in enumerate(zip(self.out, exp_out)):
            assert g == e, f"packet {i}: got {len(g)} bytes {g[:16].hex()}..., exp {len(e)} bytes {e[:16].hex()}..."
        assert sum(got.values()) == len(frames), "every frame adds one to exactly one counter"


async def run(dut, name, frames, p_gap=0.0, p_ready=1.0, cfg=None):
    b = Bench(dut, random.Random(f"{SEED}-{name}"), p_gap, p_ready)
    await b.start(cfg)
    b.send(frames)
    await b.drain()
    b.check(frames, cfg)
    return b


@cocotb.test()
async def test_good_frame(dut):
    """One frame of every payload length 1 to 64: the payload comes out, byte 0 in lane 0."""
    rng = random.Random(f"{SEED}-good")
    frames = [good_frame(rng, n) for n in range(1, 65)]
    b = await run(dut, "good", frames)
    assert b.counters()["frames_ok"] == 64


@cocotb.test()
async def test_each_drop_cause(dut):
    """Each check of section 4.1 on its own: the frame is dropped and only its counter moves."""
    rng = random.Random(f"{SEED}-drops")
    p = bytes(rng.getrandbits(8) for _ in range(30))
    cases = {
        "mac_drop_count": [build_frame(p, mac=MAC ^ 1), build_frame(p, mac=0xFFFFFFFFFFFF)],
        "type_drop_count": [build_frame(p, etype=0x86DD), build_frame(p, etype=0x8100)],
        "ip_drop_count": [build_frame(p, verihl=0x46), build_frame(p, verihl=0x65),
                          build_frame(p, dst_ip=DST_IP + 1)],
        "len_drop_count": [build_frame(p, tot_len=27), build_frame(p, udp_len=7, tot_len=27 + 1),
                           build_frame(p, udp_len=8 + len(p) - 1, tot_len=20 + 8 + len(p))],
        "frag_drop_count": [build_frame(p, frag=0x2000), build_frame(p, frag=0x0001),
                            build_frame(p, frag=0x6000)],
        "proto_drop_count": [build_frame(p, proto=6), build_frame(p, proto=1)],
        "csum_drop_count": [build_frame(p, csum=0x0000), build_frame(p, csum=0x1234)],
        "port_drop_count": [build_frame(p, dport=PORT + 1), build_frame(p, dport=0)],
    }
    frames = []
    for name, fs in cases.items():
        for f in fs:
            assert model(f, default_cfg())[0] == name, (name, f.hex())
            frames.append(f)
    frames.append(good_frame(rng))
    b = await run(dut, "drops", frames)
    got = b.counters()
    for name, fs in cases.items():
        assert got[name] == len(fs), (name, got[name], len(fs))


@cocotb.test()
async def test_first_failing_check_is_counted(dut):
    """Several checks fail: only the first in the order of section 4.1 is counted."""
    p = b"\x55" * 20
    frames = [build_frame(p, mac=0, etype=0x86DD, proto=6),       # MAC first
              build_frame(p, etype=0x86DD, proto=6, dport=1),     # then EtherType
              build_frame(p, proto=6, csum=0, dport=1),           # protocol before checksum
              build_frame(p, csum=0, dst_ip=1, dport=1),          # checksum before IP and port
              build_frame(p, tot_len=24, frag=0x2000, proto=6)]   # total length before fragment
    b = await run(dut, "first", frames)
    got = b.counters()
    assert (got["mac_drop_count"], got["type_drop_count"], got["proto_drop_count"],
            got["csum_drop_count"], got["len_drop_count"]) == (1, 1, 1, 1, 1), got


@cocotb.test()
async def test_padding_is_dropped(dut):
    """Ethernet padding after the IP total length never reaches the output."""
    rng = random.Random(f"{SEED}-pad")
    frames = [good_frame(rng, n, pad=rng.randint(1, 30)) for n in (1, 2, 5, 6, 7, 18, 40)]
    frames.append(build_frame(b"", pad=b"\x00" * 18))     # minimum-size frame, empty payload
    await run(dut, "pad", frames)


@cocotb.test()
async def test_cut_short_at_every_byte(dut):
    """A good frame, and a frame that fails a header check, each cut after every byte count
    from 1 to its full length. Under 42 bytes both count as truncated, not as the failed check."""
    rng = random.Random(f"{SEED}-cut")
    full = good_frame(rng, 30)
    bad = build_frame(full[42:], dport=1)
    frames = [f[:n] for f in (full, bad) for n in range(1, len(f) + 1)] + [good_frame(rng)]
    await run(dut, "cut", frames)


@cocotb.test()
async def test_back_to_back_frames(dut):
    """Many frames with no gap between them, good and bad mixed."""
    rng = random.Random(f"{SEED}-b2b")
    frames = []
    for _ in range(150):
        f = good_frame(rng, rng.randint(1, 120), pad=rng.choice([0, 0, 4]))
        if rng.random() < 0.25:
            f = build_frame(f[42:], dport=1)
        frames.append(f)
    await run(dut, "b2b", frames)


@cocotb.test()
async def test_back_pressure(dut):
    """Random gaps on the input and the output ready low most of the time."""
    rng = random.Random(f"{SEED}-bp")
    frames = [good_frame(rng, rng.randint(1, 150)) for _ in range(80)]
    await run(dut, "bp", frames, p_gap=0.3, p_ready=0.25)


@cocotb.test()
async def test_random_frames_against_model(dut):
    """Random frames with random faults (one or several), padding, truncation, random gaps
    and back-pressure, checked against the model."""
    rng = random.Random(f"{SEED}-rand")
    frames = []
    for _ in range(400):
        p = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 160)))
        o = {}
        for _ in range(rng.choice([0, 0, 0, 1, 2])):
            k = rng.choice(["mac", "etype", "verihl", "tot_len", "frag", "proto", "csum",
                            "dst_ip", "dport", "udp_len"])
            o[k] = {"mac": rng.getrandbits(48), "etype": rng.getrandbits(16),
                    "verihl": rng.getrandbits(8), "tot_len": rng.getrandbits(16),
                    "frag": rng.getrandbits(16), "proto": rng.getrandbits(8),
                    "csum": rng.getrandbits(16), "dst_ip": rng.getrandbits(32),
                    "dport": rng.getrandbits(16), "udp_len": rng.getrandbits(16)}[k]
        if rng.random() < 0.2:
            o["pad"] = bytes(rng.getrandbits(8) for _ in range(rng.randint(1, 20)))
        f = build_frame(p, **o)
        if rng.random() < 0.1:
            f = f[:rng.randint(1, len(f))]
        frames.append(f)
    await run(dut, "rand", frames, p_gap=0.2, p_ready=0.6)


@cocotb.test()
async def test_other_configuration(dut):
    """Different MAC, IP and port: frames for the old addresses are dropped, new ones pass."""
    rng = random.Random(f"{SEED}-cfg")
    cfg = {"mac": 0x112233445566, "dst_ip": 0x0A000001, "port": 1234}
    p = bytes(rng.getrandbits(8) for _ in range(25))
    frames = [build_frame(p, mac=cfg["mac"], dst_ip=cfg["dst_ip"], dport=cfg["port"]),
              build_frame(p)]
    b = await run(dut, "cfg", frames, cfg=cfg)
    got = b.counters()
    assert got["frames_ok"] == 1 and got["mac_drop_count"] == 1, got
