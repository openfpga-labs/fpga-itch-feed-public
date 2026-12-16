"""cocotb tests for rtl/cfg_regs.sv (docs/design_frontend.md, section 7).

A Python model of the address map of section 7.2, written from the document and not from the
RTL, gives the value every address must read and every output port must show. A coroutine
drives one bus cycle per clock and checks each read one cycle after its request
(cfg_rd_data_valid and cfg_rd_data). The counter inputs are driven from Python and change
while they are read. The map of config/counters.txt is checked against N_COUNTERS.
Set SEED=<n> to reproduce a random run; N_SYMBOLS, N_WATCH, LOCATE_BASE set the parameters.
"""
import os
import random
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

SEED = int(os.environ.get("SEED", "1"))
N_SYMBOLS = int(os.environ.get("N_SYMBOLS", "4"))
N_WATCH = int(os.environ.get("N_WATCH", "4"))
N_COUNTERS = int(os.environ.get("N_COUNTERS", "29"))
LOCATE_BASE = int(os.environ.get("LOCATE_BASE", "1"))
SYM_W = max(1, (N_SYMBOLS - 1).bit_length())

COUNTERS_TXT = Path(__file__).resolve().parent.parent / "config" / "counters.txt"

# Plain registers: word address -> width in bits
REGS = {0x0: 2, 0x1: 16, 0x2: 32, 0x3: 32, 0x4: 16, 0x5: 16, 0x6: 32,
        0x7: 16, 0x8: 32, 0x9: 32, 0xA: 32, 0xB: 16}
WATCH, CNT, LOC = 0x100, 0x400, 0x10000


class Model:
    """Expected contents of cfg_regs after reset and a sequence of writes."""

    def __init__(self):
        self.regs = {a: 0 for a in REGS}
        self.ticker = [0] * N_WATCH
        self.base = [0] * N_SYMBOLS
        self.loc = {}                       # locate -> price (only what was written)
        self.valid_q = 0                    # cfg_watch_valid follows the tickers one clock later

    def write(self, addr, data):
        if addr in REGS:
            self.regs[addr] = data & ((1 << REGS[addr]) - 1)
        elif WATCH <= addr < WATCH + 3 * N_WATCH:
            i, f = divmod(addr - WATCH, 3)
            if f == 0:
                self.ticker[i] = (self.ticker[i] & 0xFFFFFFFF) | (data << 32)
            elif f == 1:
                self.ticker[i] = (self.ticker[i] & ~0xFFFFFFFF) | data
            else:
                self.base[i] = data
        elif LOCATE_BASE and LOC <= addr < LOC + 0x10000:
            self.loc[addr - LOC] = data

    def dir_write(self, idx, px):
        if idx < N_SYMBOLS:
            self.base[idx] = px

    def read(self, addr, counters):
        """Expected read data, or None when the value is unknown (a locate never written)."""
        if addr in REGS:
            return self.regs[addr]
        if WATCH <= addr < WATCH + 3 * N_WATCH:
            i, f = divmod(addr - WATCH, 3)
            return [self.ticker[i] >> 32, self.ticker[i] & 0xFFFFFFFF, self.base[i]][f]
        if CNT <= addr < CNT + N_COUNTERS:
            return counters[addr - CNT]
        if LOC <= addr < LOC + 0x10000:
            return self.loc.get(addr - LOC) if LOCATE_BASE else 0
        return 0

    def outputs(self):
        r = self.regs
        return {
            "cfg_watch_all": r[0x0] & 1,
            "cfg_dp_enable": (r[0x0] >> 1) & 1,
            "cfg_mac": (r[0x1] << 32) | r[0x2],
            "cfg_dst_ip": r[0x3],
            "cfg_udp_port": r[0x4],
            "cfg_out_src_mac": (r[0x5] << 32) | r[0x6],
            "cfg_out_dst_mac": (r[0x7] << 32) | r[0x8],
            "cfg_out_src_ip": r[0x9],
            "cfg_out_dst_ip": r[0xA],
            "cfg_out_port": r[0xB],
            "cfg_watch_ticker": sum(t << (64 * i) for i, t in enumerate(self.ticker)),
            "cfg_watch_valid": self.valid_q,
            "cfg_base": sum(b << (32 * i) for i, b in enumerate(self.base)),
        }


class Bench:
    """Drives one bus cycle per clock and checks reads, outputs and the base read port."""

    def __init__(self, dut, rng):
        self.dut, self.rng = dut, rng
        self.model = Model()
        self.cnt = [rng.getrandbits(32) for _ in range(N_COUNTERS)]
        self.reads = 0

    async def start(self):
        d = self.dut
        d.rst.value = 1
        for s in ("cfg_wr_valid", "cfg_wr_addr", "cfg_wr_data", "cfg_rd_valid", "cfg_rd_addr",
                  "base_rd_locate", "base_wr_valid", "base_wr_idx", "base_wr_px"):
            getattr(d, s).value = 0
        d.counters.value = self.pack()
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        await RisingEdge(d.clk)
        await ReadOnly()
        self.check_outputs()

    def pack(self):
        return sum(c << (32 * k) for k, c in enumerate(self.cnt))

    async def cycle(self, wr=None, rd=None, dir_wr=None, base_rd=None, bump=False):
        """One clock: an optional bus write (addr, data), bus read addr, directory write
        (idx, px) and directory read locate. The read is checked when its data comes back,
        the next clock; it returns the state from before this cycle's writes."""
        d, rng = self.dut, self.rng
        await RisingEdge(d.clk) if self._in_readonly else None
        self._in_readonly = False
        # drive this cycle (between edges); unused fields get random values
        d.cfg_wr_valid.value = int(wr is not None)
        a, v = wr if wr is not None else (rng.getrandbits(20), rng.getrandbits(32))
        d.cfg_wr_addr.value, d.cfg_wr_data.value = a, v
        d.cfg_rd_valid.value = int(rd is not None)
        d.cfg_rd_addr.value = rd if rd is not None else rng.getrandbits(20)
        d.base_wr_valid.value = int(dir_wr is not None)
        i, p = dir_wr if dir_wr is not None else (rng.getrandbits(SYM_W), rng.getrandbits(32))
        d.base_wr_idx.value, d.base_wr_px.value = i, p
        d.base_rd_locate.value = base_rd if base_rd is not None else rng.getrandbits(16)
        if bump:                                   # counters move, even while being read
            self.cnt = [(c + rng.randint(0, 3)) & 0xFFFFFFFF for c in self.cnt]
            d.counters.value = self.pack()
        exp = None if rd is None else self.model.read(rd, self.cnt)
        exp_base = None
        if base_rd is not None and LOCATE_BASE:
            exp_base = self.model.loc.get(base_rd)
        elif base_rd is not None:
            exp_base = 0
        # the edge: writes take effect, the read is captured
        await RisingEdge(d.clk)
        self.model.valid_q = sum(int(t != 0) << i for i, t in enumerate(self.model.ticker))
        if wr is not None:
            self.model.write(*wr)
        if dir_wr is not None:
            self.model.dir_write(*dir_wr)
        await ReadOnly()
        self._in_readonly = True
        assert int(d.cfg_rd_data_valid.value) == int(rd is not None), "cfg_rd_data_valid"
        if rd is not None:
            self.reads += 1
            if exp is not None:
                got = int(d.cfg_rd_data.value)
                assert got == exp, f"read {rd:#07x}: got {got:#x}, expected {exp:#x}"
        if exp_base is not None:
            got = int(d.base_rd_px.value)
            assert got == exp_base, f"base_rd_px for locate {base_rd}: got {got:#x}, expected {exp_base:#x}"
        self.check_outputs()

    _in_readonly = True

    def check_outputs(self):
        for name, exp in self.model.outputs().items():
            got = int(getattr(self.dut, name).value)
            assert got == exp, f"{name}: got {got:#x}, expected {exp:#x}"

    async def idle(self, n=1):
        for _ in range(n):
            await self.cycle()


def all_addresses():
    """Every address of the map, plus neighbours that are outside it."""
    addrs = list(REGS) + [0xC, 0xFF, 0x3FF]
    addrs += [WATCH + k for k in range(3 * N_WATCH + 2)]
    addrs += [CNT + k for k in range(N_COUNTERS + 2)]
    addrs += [0x0FFFF, 0x20000, 0xFFFFF]
    return addrs


async def new_bench(dut, name):
    b = Bench(dut, random.Random(f"{SEED}-{name}"))
    await b.start()
    return b


@cocotb.test()
async def test_reset_values(dut):
    """After reset every register, watch entry and cfg_base is 0, and every address reads 0
    (or its counter)."""
    b = await new_bench(dut, "reset")
    for a in all_addresses():
        await b.cycle(rd=a)
    await b.idle()


@cocotb.test()
async def test_write_and_read_back_every_register(dut):
    """Write every register and watch entry with random data, read every address back, and
    check the output ports. Bits above a register's width are dropped."""
    b = await new_bench(dut, "rw")
    for _ in range(3):
        for a in list(REGS) + [WATCH + k for k in range(3 * N_WATCH)]:
            await b.cycle(wr=(a, b.rng.getrandbits(32)))
        for a in all_addresses():
            await b.cycle(rd=a)
    await b.idle()


@cocotb.test()
async def test_outside_the_map(dut):
    """Writes outside the map change nothing; reads outside it return 0; counters are read
    only."""
    b = await new_bench(dut, "outside")
    for a in list(REGS):
        await b.cycle(wr=(a, 0xFFFFFFFF))
    for a in [0xC, 0xFF, 0x3FF, WATCH + 3 * N_WATCH, CNT, CNT + N_COUNTERS - 1,
              CNT + N_COUNTERS, 0x0FFFF, 0x20000, 0xFFFFF]:
        await b.cycle(wr=(a, b.rng.getrandbits(32)))
    for a in all_addresses():
        await b.cycle(rd=a)
    await b.idle()


@cocotb.test()
async def test_counter_read_while_counting(dut):
    """Counters move every cycle while they are read: each read returns the value of the cycle
    of the request."""
    b = await new_bench(dut, "count")
    assert sum(1 for line in COUNTERS_TXT.read_text().splitlines()
               if line[:1].isdigit()) == N_COUNTERS, "config/counters.txt and N_COUNTERS differ"
    for _ in range(400):
        await b.cycle(rd=CNT + b.rng.randrange(N_COUNTERS), bump=True)
    await b.idle()


@cocotb.test()
async def test_read_and_write_same_cycle(dut):
    """A read and a write of the same address in one cycle return the old value; the next
    read returns the new one."""
    b = await new_bench(dut, "rw_same")
    for a in list(REGS) + [WATCH + k for k in range(3 * N_WATCH)]:
        await b.cycle(wr=(a, b.rng.getrandbits(32)), rd=a)
        await b.cycle(rd=a)
    await b.idle()


@cocotb.test()
async def test_watch_entry_and_base_price_reach_the_book(dut):
    """A watch entry: ticker on cfg_watch_ticker, valid while the ticker is not 0, and its
    base price on cfg_base. A directory write to cfg_base, also out of range, and a directory
    write and a bus write to the same entry in one cycle (the directory wins)."""
    b = await new_bench(dut, "watch")
    for i in range(N_WATCH):
        t = int.from_bytes(f"STK{i}".ljust(8).encode()[:8], "big")
        await b.cycle(wr=(WATCH + 3 * i, t >> 32))
        await b.cycle(wr=(WATCH + 3 * i + 1, t & 0xFFFFFFFF))
        await b.cycle(wr=(WATCH + 3 * i + 2, 1000 * (i + 1)))
    await b.cycle(wr=(WATCH, 0))
    await b.cycle(wr=(WATCH + 1, 0))                    # entry 0 disabled again
    for k in range(N_SYMBOLS):
        await b.cycle(dir_wr=(k, 50000 + k))
    if (1 << SYM_W) > N_SYMBOLS:
        await b.cycle(dir_wr=(N_SYMBOLS, 0xDEAD))       # out of range: ignored
    await b.cycle(wr=(WATCH + 2, 0x1111), dir_wr=(0, 0x2222))   # same entry: directory wins
    for a in [WATCH + k for k in range(3 * N_WATCH)]:
        await b.cycle(rd=a)
    await b.idle()


@cocotb.test()
async def test_base_price_by_locate(dut):
    """The 65,536-entry base price RAM (full profile): bus writes, bus reads and the
    directory's read port, both answered one cycle later. Fit profile: reads 0."""
    b = await new_bench(dut, "loc")
    locs = [0, 1, 2, 0x7FFF, 0xFFFF] + [b.rng.getrandbits(16) for _ in range(40)]
    for l in locs:
        await b.cycle(wr=(LOC + l, b.rng.getrandbits(32)))
    for l in locs:
        await b.cycle(rd=LOC + l, base_rd=b.rng.choice(locs))
    await b.idle()


@cocotb.test()
async def test_random_traffic(dut):
    """Random writes, reads, directory writes and reads, and moving counters, all in the same
    cycles, against the model."""
    b = await new_bench(dut, "rand")
    targets = (list(REGS) + [WATCH + k for k in range(3 * N_WATCH)] + [CNT + k for k in range(N_COUNTERS)]
               + [0xC, 0x3FF, 0xFFFFF])
    written = []
    for _ in range(3000):
        wr = rd = dw = br = None
        if b.rng.random() < 0.5:
            if b.rng.random() < 0.2:
                l = b.rng.getrandbits(16)
                written.append(l)
                wr = (LOC + l, b.rng.getrandbits(32))
            else:
                wr = (b.rng.choice(targets), b.rng.getrandbits(32))
        if b.rng.random() < 0.6:
            if written and b.rng.random() < 0.2:
                rd = LOC + b.rng.choice(written)
            else:
                rd = b.rng.choice(targets)
        if b.rng.random() < 0.1:
            dw = (b.rng.randrange(1 << SYM_W), b.rng.getrandbits(32))
        if written and b.rng.random() < 0.2:
            br = b.rng.choice(written)
        await b.cycle(wr=wr, rd=rd, dir_wr=dw, base_rd=br, bump=b.rng.random() < 0.5)
    await b.idle()
    assert b.reads > 1500
