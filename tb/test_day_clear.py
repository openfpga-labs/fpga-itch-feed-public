"""cocotb tests for rtl/day_clear.sv (docs/design_frontend.md, section 6.3).

Events are driven on ev_valid / ev_type / ev_code the way deframer_tap gives them. day_rst
must be high for exactly 2 cycles after an S event with code "O", never for another event
code or another type with byte 11 = "O", and high while rst is. clear_count counts the
clears and is not cleared by one. A coroutine compares day_rst with a model every cycle.
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

SEED = int(os.environ.get("SEED", "1"))


class Dut:
    def __init__(self, dut):
        self.dut = dut
        self.cycle = 0
        self.hold = 0                   # model: cycles of day_rst still to come
        self.errors = []
        self.clears = 0

    async def start(self):
        d = self.dut
        d.rst.value = 1
        d.ev_valid.value = 0
        d.ev_type.value = 0
        d.ev_code.value = 0
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        await RisingEdge(d.clk)
        await RisingEdge(d.clk)
        d.rst.value = 0
        cocotb.start_soon(self._monitor())

    async def _monitor(self):
        """Once per edge: the inputs read right after the edge are the ones the DUT sampled, and
        day_rst is the value from before the edge, so both are compared with the model state
        from before the edge."""
        d = self.dut
        while True:
            await RisingEdge(d.clk)
            self.cycle += 1
            rst = int(d.rst.value)
            want = 1 if (rst or self.hold > 0) else 0
            got = int(d.day_rst.value)
            if self.cycle > 2 and got != want:
                self.errors.append(f"cycle {self.cycle}: day_rst={got}, expected {want}")
            v, t, c = int(d.ev_valid.value), int(d.ev_type.value), int(d.ev_code.value)
            if rst:
                self.hold, self.clears = 0, 0
            elif v and t == 0x53 and c == 0x4F:
                self.hold = 2
                self.clears += 1
            elif self.hold > 0:
                self.hold -= 1

    async def event(self, t, c, gap=0):
        d = self.dut
        d.ev_valid.value = 1
        d.ev_type.value = ord(t)
        d.ev_code.value = ord(c)
        await RisingEdge(d.clk)
        d.ev_valid.value = 0
        d.ev_type.value = ord("S")      # a stale S with code "O" must be ignored without ev_valid
        d.ev_code.value = ord("O")
        for _ in range(gap):
            await RisingEdge(d.clk)

    async def idle(self, n):
        for _ in range(n):
            await RisingEdge(self.dut.clk)


@cocotb.test()
async def test_event_codes(dut):
    """Only S with code O clears; the other codes and other types do nothing."""
    h = Dut(dut)
    await h.start()
    for c in "SQMEC":
        await h.event("S", c, gap=4)
    for t in "RADEXUCF":
        await h.event(t, "O", gap=4)
    assert h.clears == 0 and int(dut.clear_count.value) == 0
    await h.event("S", "O", gap=6)
    assert h.clears == 1 and int(dut.clear_count.value) == 1
    await h.idle(5)
    assert not h.errors, h.errors[:5]


@cocotb.test()
async def test_two_cycles_exactly(dut):
    """day_rst is high for exactly 2 cycles; a second O after a gap clears again."""
    h = Dut(dut)
    await h.start()
    await h.event("S", "O", gap=1)
    await h.idle(5)
    await h.event("S", "O", gap=1)
    await h.idle(5)
    assert int(dut.clear_count.value) == 2
    assert not h.errors, h.errors[:5]


@cocotb.test()
async def test_back_to_back_and_random(dut):
    """Overlapping O events, and a random mix of events against the model."""
    rng = random.Random(f"{SEED}-rand")
    h = Dut(dut)
    await h.start()
    await h.event("S", "O")
    await h.event("S", "O")
    await h.event("S", "O", gap=5)
    for _ in range(500):
        t = rng.choice("SSSRADEXU")
        c = rng.choice("OSQMEC")
        await h.event(t, c, gap=rng.choice([0, 0, 1, 2, 5]))
    await h.idle(5)
    assert int(dut.clear_count.value) == h.clears
    assert not h.errors, h.errors[:5]


@cocotb.test()
async def test_reset(dut):
    """rst holds day_rst high and clears clear_count; the clear does not."""
    h = Dut(dut)
    await h.start()
    await h.event("S", "O", gap=5)
    assert int(dut.clear_count.value) == 1
    dut.rst.value = 1
    await h.idle(3)
    assert int(dut.day_rst.value) == 1
    dut.rst.value = 0
    await h.idle(3)
    assert int(dut.clear_count.value) == 0
    assert int(dut.day_rst.value) == 0
    assert not h.errors, h.errors[:5]


@cocotb.test(skip=cocotb.SIM_NAME.lower().startswith("verilator"))
async def test_counter_saturates(dut):
    """clear_count stops at 0xFFFFFFFF. Deposited near the end: 2^32 clears are too many to run."""
    h = Dut(dut)
    await h.start()
    dut.clear_count.value = 0xFFFFFFFE
    await h.idle(1)
    await h.event("S", "O", gap=5)
    await h.event("S", "O", gap=5)
    await h.event("S", "O", gap=5)
    assert int(dut.clear_count.value) == 0xFFFFFFFF, hex(int(dut.clear_count.value))
