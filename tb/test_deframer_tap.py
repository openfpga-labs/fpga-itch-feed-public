"""cocotb tests for rtl/deframer_tap.sv (docs/design_frontend.md, section 6.1).

Messages are built with model.itch_messages (the nine types of the field map), cut into
64-bit beats and driven on t_axis_*. The tap must report, one cycle after the last beat is
transferred, the type, locate, event code and ticker of that message, whatever the gaps and
the tready pattern, and must report nothing for beats that are not transferred. A coroutine
checks every clock edge against a model of what was transferred. Set SEED=<n> to reproduce a
random run.
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

from model.itch_messages import TYPES, encode, random_message

SEED = int(os.environ.get("SEED", "1"))


def beats(data):
    out = []
    for i in range(0, len(data), 8):
        chunk = data[i:i + 8]
        out.append((int.from_bytes(chunk, "little"), (1 << len(chunk)) - 1, i + 8 >= len(data)))
    return out


def expected(data):
    """What the tap must report for a message."""
    padded = data + bytes(19 - len(data)) if len(data) < 19 else data
    return {
        "type": data[0],
        "locate": (data[1] << 8) | data[2],
        "code": padded[11] if len(data) > 11 else None,
        "ticker": int.from_bytes(padded[11:19], "big") if len(data) > 11 else None,
    }


class Tap:
    def __init__(self, dut, rng, p_valid=1.0, p_ready=1.0):
        self.dut, self.rng = dut, rng
        self.p_valid, self.p_ready = p_valid, p_ready
        self.todo = []              # messages (bytes) to send
        self.sent = []              # messages whose last beat was transferred, in order
        self.events = []            # (cycle, type, locate, code, ticker) per ev_valid pulse
        self.errors = []
        self.cycle = 0
        self._last_xfer_cycle = None

    async def start(self):
        d = self.dut
        d.rst.value = 1
        d.t_axis_tvalid.value = 0
        d.t_axis_tready.value = 0
        d.t_axis_tdata.value = 0
        d.t_axis_tkeep.value = 0
        d.t_axis_tlast.value = 0
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        cocotb.start_soon(self._loop())

    async def _loop(self):
        d, rng = self.dut, self.rng
        bq = []
        xfer_prev = False
        last_prev = False
        sampled_last = False
        while True:
            await RisingEdge(d.clk)
            self.cycle += 1
            # A read right after the edge shows the values from before it. ev_valid is
            # therefore the result of the transfer sampled at the previous edge.
            ev = int(d.ev_valid.value)
            if ev:
                self.events.append((self.cycle, int(d.ev_type.value), int(d.ev_locate.value),
                                    int(d.ev_code.value), int(d.ev_ticker.value)))
            if self.cycle > 4 and ev != int(sampled_last):
                self.errors.append(f"cycle {self.cycle}: ev_valid={ev}, expected {int(sampled_last)}")
            # the transfer driven in the previous cycle is sampled at this edge
            sampled_last = xfer_prev and last_prev
            if sampled_last:
                self.sent.append(self._cur_msg)
            # choose the next input
            if not bq and self.todo:
                self._cur_msg = self.todo.pop(0)
                bq = beats(self._cur_msg)
            valid = bool(bq) and rng.random() < self.p_valid
            ready = rng.random() < self.p_ready
            if valid:
                data, keep, last = bq[0]
            else:
                # garbage while valid is low: the tap must ignore it
                data, keep, last = rng.getrandbits(64), rng.getrandbits(8), rng.getrandbits(1)
            d.t_axis_tvalid.value = int(valid)
            d.t_axis_tready.value = int(ready)
            d.t_axis_tdata.value = data
            d.t_axis_tkeep.value = keep
            d.t_axis_tlast.value = int(last)
            xfer_prev = valid and ready
            last_prev = bool(last) and valid
            if xfer_prev:
                bq.pop(0)

    async def drain(self, extra=10):
        while self.todo or len(self.sent) < self._n_total:
            await RisingEdge(self.dut.clk)
        for _ in range(extra):
            await RisingEdge(self.dut.clk)

    def send(self, msgs):
        self._n_total = getattr(self, "_n_total", 0) + len(msgs)
        self.todo.extend(msgs)

    def check(self):
        assert not self.errors, self.errors[:5]
        assert len(self.events) == len(self.sent), (len(self.events), len(self.sent))
        for (cyc, t, loc, code, tick), msg in zip(self.events, self.sent):
            e = expected(msg)
            assert t == e["type"], (cyc, chr(t), msg.hex())
            assert loc == e["locate"], (cyc, loc, msg.hex())
            if chr(msg[0]) == "S":
                assert code == e["code"], (cyc, chr(code), msg.hex())
            if chr(msg[0]) == "R":
                assert tick == e["ticker"], (cyc, hex(tick), msg.hex())


def msgs_of_each_type(rng):
    return [random_message(rng, t)[1] for t in TYPES]


@cocotb.test()
async def test_each_message_type(dut):
    """Type and locate of every message type; code of S and ticker of R."""
    rng = random.Random(f"{SEED}-types")
    tap = Tap(dut, rng)
    await tap.start()
    tap.send(msgs_of_each_type(rng) * 3)
    await tap.drain()
    tap.check()
    assert len(tap.sent) == 27


@cocotb.test()
async def test_system_event_codes_and_tickers(dut):
    """Every event code of S, and R messages with different names, are read exactly."""
    rng = random.Random(f"{SEED}-codes")
    tap = Tap(dut, rng)
    await tap.start()
    msgs = [encode("S", {"stock_locate": 0, "event_code": c}) for c in "OSQMEC"]
    for name in (b"AAPL    ", b"ZZZZZZZZ", b"A       ", b"BRK.A   ", b"\x00\xff\x7f\x80abcd"):
        msgs.append(encode("R", {"stock_locate": rng.getrandbits(16), "stock": name}))
    tap.send(msgs)
    await tap.drain()
    tap.check()
    assert [chr(c) for (_, t, _, c, _) in tap.events if chr(t) == "S"] == list("OSQMEC")


@cocotb.test()
async def test_back_to_back_and_stable_pulse(dut):
    """Messages with no gap: one pulse per message, ev_* describe that message."""
    rng = random.Random(f"{SEED}-b2b")
    tap = Tap(dut, rng)
    await tap.start()
    tap.send([random_message(rng)[1] for _ in range(200)])
    await tap.drain()
    tap.check()


@cocotb.test()
async def test_random_stalls(dut):
    """Random tvalid gaps and tready low: only transferred beats count."""
    rng = random.Random(f"{SEED}-stall")
    tap = Tap(dut, rng, p_valid=0.5, p_ready=0.5)
    await tap.start()
    tap.send([random_message(rng)[1] for _ in range(300)])
    await tap.drain()
    tap.check()


@cocotb.test()
async def test_short_message(dut):
    """A one-beat message still gives a pulse with type and locate."""
    rng = random.Random(f"{SEED}-short")
    tap = Tap(dut, rng)
    await tap.start()
    tap.send([bytes([ord("S"), 0x12, 0x34, 0, 0, 0, 0, 0, 0, 0, 0, ord("O")]),
              bytes([ord("D"), 0xAB, 0xCD]),
              random_message(rng, "R")[1]])
    await tap.drain()
    tap.check()
    assert tap.events[1][1] == ord("D") and tap.events[1][2] == 0xABCD
    # the S message left 'O' in the top byte of the ticker; a message that ends before byte 11
    # must read the ticker as 0
    assert tap.events[0][4] >> 56 == ord("O")
    assert tap.events[1][4] == 0
