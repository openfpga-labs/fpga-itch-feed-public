"""cocotb tests for rtl/itch_parser.sv.

The expected output of every test comes from model/itch_messages.py, which is
built from docs/itch_field_map.md and does not share code with the RTL.
Set SEED=<n> to reproduce a random run.
"""
import os
import random
import re
from pathlib import Path

import cocotb

from common.parser_harness import ParserHarness
from model.itch_messages import (
    MSG_LEN, STRUCT_BITS, TYPES, decode, encode, pack_struct, random_message,
    unpack_struct,
)

SEED = int(os.environ.get("SEED", "1"))
PKG = Path(__file__).resolve().parent.parent / "rtl" / "pkg" / "itch_pkg.sv"


def new_rng(name):
    rng = random.Random(f"{SEED}-{name}")
    cocotb.log.info(f"{name}: SEED={SEED}")
    return rng

async def setup(dut, rng, p_gap=0.0, p_ready=1.0):
    h = ParserHarness(dut, rng, p_gap, p_ready)
    await h.start()
    return h


def counters(dut):
    return int(dut.unknown_count.value), int(dut.len_err_count.value)


def check_outputs(h, expected):
    assert not h.errors, "\n".join(h.errors[:10])
    got = [unpack_struct(w) for _, w in h.rx]
    assert len(got) == len(expected), f"got {len(got)} messages, expected {len(expected)}"
    for i, (g, e) in enumerate(zip(got, expected)):
        assert g == e, f"message {i}: got {g}\n            expected {e}"


def bad_length_message(rng, t):
    """A known type with the wrong number of bytes (1 byte up to 12 beats)."""
    _, data = random_message(rng, t)
    n = rng.choice([x for x in range(1, 97) if x != MSG_LEN[ord(t)]])
    return (data + bytes(rng.getrandbits(8) for _ in range(n)))[:n]


def unknown_message(rng):
    t = rng.choice([x for x in range(256) if x not in MSG_LEN])
    n = rng.randint(1, 80)
    return bytes([t]) + bytes(rng.getrandbits(8) for _ in range(n - 1))


# --------------------------------------------------------------- model checks
@cocotb.test()
async def test_model_roundtrip(dut):
    """The Python model agrees with itself: decode(encode(x)) gives x's fields."""
    rng = new_rng("model_roundtrip")
    for _ in range(500):
        t, data = random_message(rng)
        status, fields = decode(data)
        assert status == "ok" and len(data) == MSG_LEN[ord(t)]
        assert unpack_struct(pack_struct(fields)) == fields
    assert STRUCT_BITS == 265


@cocotb.test()
async def test_constants_match_package(dut):
    """Lengths and the enum letters in itch_pkg.sv equal the model's."""
    text = PKG.read_text()
    names = {"S": "SYS_EVENT", "R": "STOCK_DIR", "A": "ORDER_ADD", "F": "ADD_MPID",
             "E": "EXEC", "C": "EXEC_PX", "X": "CANCEL", "D": "DELETE", "U": "REPLACE"}
    for letter, name in names.items():
        length = int(re.search(rf"LEN_{name}\s*=\s*(\d+);", text).group(1))
        assert length == MSG_LEN[ord(letter)], f"LEN_{name}"
        enum = re.search(rf'MSG_{name}\s*=\s*"(.)"', text).group(1)
        assert enum == letter, f"MSG_{name}"
    assert int(re.search(r"MAX_MSG_LEN\s*=\s*(\d+);", text).group(1)) == max(MSG_LEN.values())
    widths = {"LOCATE_W": 16, "TS_W": 48, "ORDER_REF_W": 64, "SHARE_W": 32, "PRICE_W": 32,
              "AXIS_DATA_W": 64}
    for name, value in widths.items():
        assert int(re.search(rf"{name}\s*=\s*(\d+);", text).group(1)) == value, name


# ------------------------------------------------------------------- the DUT
@cocotb.test()
async def test_each_type(dut):
    """Every message type decodes to the model's fields, with 1 cycle latency."""
    rng = new_rng("each_type")
    h = await setup(dut, rng)
    expected = []
    for t in TYPES:
        for _ in range(20):
            _, data = random_message(rng, t)
            h.send(data)
            expected.append(decode(data)[1])
    await h.drain()
    check_outputs(h, expected)
    assert counters(dut) == (0, 0)


@cocotb.test()
async def test_latency_and_throughput(dut):
    """No stalls with a ready downstream: one beat per cycle, output 1 cycle after tlast."""
    rng = new_rng("throughput")
    h = await setup(dut, rng)
    expected = []
    for _ in range(200):
        _, data = random_message(rng)
        h.send(data)
        expected.append(decode(data)[1])
    await h.drain()
    check_outputs(h, expected)
    gaps = [b - a for a, b in zip(h.accept_cycles, h.accept_cycles[1:])]
    assert set(gaps) == {1}, f"input stalled: gaps seen {sorted(set(gaps))}"
    for (rx_cycle, _), done in zip(h.rx, h.done_cycles):
        assert rx_cycle - done == 1, "output must appear 1 cycle after the last beat"


@cocotb.test()
async def test_side_encoding(dut):
    """'B' is buy (1); 'S' and any other byte are sell (0)."""
    rng = new_rng("side")
    h = await setup(dut, rng)
    expected = []
    for t in "AF":
        for side in ["B", "S", "X", "\x00"]:
            _, data = random_message(rng, t)
            data = bytearray(data)
            data[19] = ord(side)
            h.send(bytes(data))
            expected.append(decode(bytes(data))[1])
    await h.drain()
    check_outputs(h, expected)
    assert [e["side"] for e in expected] == [1, 0, 0, 0] * 2


@cocotb.test()
async def test_unknown_types(dut):
    """Unknown types are dropped and counted; nothing is forwarded."""
    rng = new_rng("unknown")
    h = await setup(dut, rng)
    for _ in range(40):
        h.send(unknown_message(rng))
    await h.drain()
    check_outputs(h, [])
    assert counters(dut) == (40, 0)


@cocotb.test()
async def test_length_errors_and_recovery(dut):
    """Wrong-length messages are dropped and counted; the next good one still decodes."""
    rng = new_rng("len_err")
    h = await setup(dut, rng)
    expected = []
    bad = 0
    for t in TYPES:
        for _ in range(15):
            h.send(bad_length_message(rng, t))
            bad += 1
            _, data = random_message(rng)
            h.send(data)
            expected.append(decode(data)[1])
    await h.drain()
    check_outputs(h, expected)
    assert counters(dut) == (0, bad)


@cocotb.test()
async def test_gaps_and_backpressure(dut):
    """Random tvalid gaps and a slow downstream: no loss, order kept, rules obeyed."""
    rng = new_rng("backpressure")
    h = await setup(dut, rng, p_gap=0.4, p_ready=0.3)
    expected = []
    for _ in range(400):
        _, data = random_message(rng)
        h.send(data)
        expected.append(decode(data)[1])
    await h.drain()
    check_outputs(h, expected)
    assert counters(dut) == (0, 0)


@cocotb.test()
async def test_stress_mixed(dut):
    """Mixed good, unknown and wrong-length messages under random stalls."""
    rng = new_rng("stress")
    h = await setup(dut, rng)
    for p_gap, p_ready in [(0.0, 1.0), (0.0, 0.5), (0.5, 1.0), (0.3, 0.2), (0.7, 0.7)]:
        h.p_gap, h.p_ready = p_gap, p_ready
        await h.reset()          # clears counters and the captured output
        expected, n_unknown, n_len = [], 0, 0
        for _ in range(1500):
            r = rng.random()
            if r < 0.8:
                _, data = random_message(rng)
            elif r < 0.9:
                data = unknown_message(rng)
            else:
                data = bad_length_message(rng, rng.choice(TYPES))
            h.send(data)
            status, fields = decode(data)
            if status == "ok":
                expected.append(fields)
            elif status == "unknown":
                n_unknown += 1
            else:
                n_len += 1
        await h.drain()
        check_outputs(h, expected)
        assert counters(dut) == (n_unknown, n_len), f"p_gap={p_gap} p_ready={p_ready}"


@cocotb.test()
async def test_reset_mid_message(dut):
    """Reset in the middle of a message: the partial message is forgotten."""
    rng = new_rng("reset")
    h = await setup(dut, rng)
    h.send(unknown_message(rng))
    _, partial = random_message(rng, "F")
    h.send(partial)
    while len(h.accept_cycles) < 6:      # unknown message beats + part of the F
        await cocotb.triggers.RisingEdge(dut.clk)
    await h.reset()
    assert counters(dut) == (0, 0)
    _, data = random_message(rng, "A")
    h.send(data)
    await h.drain()
    check_outputs(h, [decode(data)[1]])
    assert counters(dut) == (0, 0)


@cocotb.test(skip=cocotb.SIM_NAME.lower().startswith("verilator"))
async def test_counters_saturate(dut):
    """Counters stop at 0xFFFFFFFF instead of wrapping.

    Forces a value into the counters, which the Verilator build ignores, so this
    test runs with Icarus only. The formal proof also covers saturation.
    """
    rng = new_rng("saturate")
    h = await setup(dut, rng)
    dut.unknown_count.value = 0xFFFFFFFE
    dut.len_err_count.value = 0xFFFFFFFF
    await cocotb.triggers.RisingEdge(dut.clk)
    for _ in range(3):
        h.send(unknown_message(rng))
    h.send(bad_length_message(rng, "A"))
    await h.drain()
    assert counters(dut) == (0xFFFFFFFF, 0xFFFFFFFF)
