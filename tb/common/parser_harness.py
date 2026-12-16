"""cocotb driver, monitor and protocol checker for itch_parser.

One coroutine handles both sides of the interface, once per clock edge:
  1. sample the signals (cocotb reads pre-edge values at RisingEdge),
  2. record any transfer: an input beat (tvalid and tready) or an output
     message (m_msg_valid and m_msg_ready),
  3. check the valid/ready rules on the output,
  4. choose and drive the next cycle, with random gaps and back-pressure.
"""
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

BEAT_BYTES = 8


def _rd(sig):
    """Integer value of a signal, or None while it is X/Z."""
    try:
        return int(sig.value)
    except ValueError:
        return None


class ParserHarness:
    def __init__(self, dut, rng, p_gap=0.0, p_ready=1.0):
        self.dut = dut
        self.rng = rng
        self.p_gap = p_gap        # chance of an idle cycle before each beat
        self.p_ready = p_ready    # chance m_msg_ready is high in a cycle
        self.tx = []              # messages (bytes) waiting to be sent
        self.cur = None           # beats of the message being sent
        self.beat_i = 0
        self.offered = False      # a beat is on the bus and must be held
        self.rx = []              # (cycle, m_msg integer) per output transfer
        self.accept_cycles = []   # cycle of every accepted input beat
        self.done_cycles = []     # cycle of every accepted tlast beat
        self.errors = []          # protocol violations seen on the output
        self.cycle = 0
        self.hold = True
        self._ready_drv = 0
        self._pending = None      # m_msg word that must stay stable

    # ---------------------------------------------------------------- setup
    async def start(self):
        d = self.dut
        d.rst.value = 1
        d.s_axis_tvalid.value = 0
        d.s_axis_tdata.value = 0
        d.s_axis_tkeep.value = 0
        d.s_axis_tlast.value = 0
        d.m_msg_ready.value = 0
        cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        self.hold = False
        cocotb.start_soon(self._loop())

    async def reset(self):
        """Drop everything in flight and pulse reset."""
        d = self.dut
        self.hold = True
        self.tx.clear()
        self.cur = None
        self.beat_i = 0
        self.offered = False
        self._pending = None
        d.s_axis_tvalid.value = 0
        d.m_msg_ready.value = 0
        self._ready_drv = 0
        await RisingEdge(d.clk)
        d.rst.value = 1
        for _ in range(3):
            await RisingEdge(d.clk)
        d.rst.value = 0
        await RisingEdge(d.clk)
        self.rx.clear()
        self.accept_cycles.clear()
        self.done_cycles.clear()
        self.hold = False

    # ------------------------------------------------------------- stimulus
    def send(self, data):
        self.tx.append(bytes(data))

    @staticmethod
    def beats(data):
        """Split message bytes into (tdata, tkeep, tlast); byte 0 is in lane 0."""
        out = []
        for i in range(0, len(data), BEAT_BYTES):
            chunk = data[i:i + BEAT_BYTES]
            out.append((int.from_bytes(chunk, "little"),
                        (1 << len(chunk)) - 1,
                        i + BEAT_BYTES >= len(data)))
        return out

    async def drain(self, max_cycles=500000):
        """Wait until everything is sent and the output has gone quiet."""
        idle = 0
        for _ in range(max_cycles):
            await RisingEdge(self.dut.clk)
            busy = bool(self.tx) or self.cur is not None or _rd(self.dut.m_msg_valid) != 0
            idle = 0 if busy else idle + 1
            if idle >= 5:
                return
        raise TimeoutError("harness did not drain")

    # -------------------------------------------------------------- the loop
    async def _loop(self):
        d = self.dut
        while True:
            await RisingEdge(d.clk)
            self.cycle += 1
            if self.hold:
                continue

            in_ready = _rd(d.s_axis_tready)
            out_valid = _rd(d.m_msg_valid)

            # input side: a beat moves when tvalid and tready are both high
            if self.offered and in_ready == 1:
                self.accept_cycles.append(self.cycle)
                if self.cur[self.beat_i][2]:
                    self.done_cycles.append(self.cycle)
                self.beat_i += 1
                self.offered = False
                if self.beat_i == len(self.cur):
                    self.cur = None

            # output side: record transfers and check valid/ready rules
            word = None
            if out_valid == 1:
                word = _rd(d.m_msg)
                if word is None:
                    self.errors.append(f"cycle {self.cycle}: m_msg is X while valid")
            if self._pending is not None:
                if out_valid != 1:
                    self.errors.append(f"cycle {self.cycle}: m_msg_valid dropped before accept")
                elif word != self._pending:
                    self.errors.append(f"cycle {self.cycle}: m_msg changed while waiting for ready")
            if out_valid == 1 and self._ready_drv:
                self.rx.append((self.cycle, word))
                self._pending = None
            elif out_valid == 1:
                self._pending = word
            else:
                self._pending = None

            # next cycle: pick the beat to offer. A beat on the bus is held
            # until accepted; a gap is only chosen between beats.
            if not self.offered:
                if self.cur is None and self.tx:
                    self.cur = self.beats(self.tx.pop(0))
                    self.beat_i = 0
                if self.cur is not None and self.rng.random() >= self.p_gap:
                    self.offered = True
            if self.offered:
                data, keep, last = self.cur[self.beat_i]
                d.s_axis_tvalid.value = 1
                d.s_axis_tdata.value = data
                d.s_axis_tkeep.value = keep
                d.s_axis_tlast.value = int(last)
            else:
                # junk while tvalid is low: the parser must ignore it
                d.s_axis_tvalid.value = 0
                d.s_axis_tdata.value = self.rng.getrandbits(64)
                d.s_axis_tkeep.value = self.rng.getrandbits(8)
                d.s_axis_tlast.value = self.rng.getrandbits(1)
            self._ready_drv = int(self.rng.random() < self.p_ready)
            d.m_msg_ready.value = self._ready_drv
