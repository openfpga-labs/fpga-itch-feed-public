"""Replay of real NASDAQ ITCH data through feed_handler_top, compared with model/golden_book.py.

The slice (data/replay/slice.itch) and the watchlist (data/replay/watch.json) are made by
scripts/make_replay_slice.py from a NASDAQ sample file; they are not in the repository. The
messages go in as MoldUDP64 packets (up to PACKET_BYTES bytes, consecutive sequence numbers).
Every bbo_t and every counter must equal what the golden model gives, with zero mismatches.

    make -C tb BLOCK=replay SIM=verilator        (REPLAY_DIR, REPLAY_LIMIT, STALL=1, SETS_LOG2, WAYS, HASHED)
"""
import json
import os
import pathlib
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer

from model.golden_book import GoldenFeed
from model.itch_reader import read_messages
from test_order_book import unpack_bbo

REPO = pathlib.Path(__file__).resolve().parent.parent
REPLAY_DIR = pathlib.Path(os.environ.get("REPLAY_DIR", REPO / "data" / "replay"))
LIMIT = int(os.environ.get("REPLAY_LIMIT", "0")) or None
STALL = os.environ.get("STALL", "0") == "1"
SETS_LOG2 = int(os.environ.get("SETS_LOG2", "11"))
WAYS = int(os.environ.get("WAYS", "16"))
HASHED = int(os.environ.get("HASHED", "1"))
PACKET_BYTES = 1400
SESSION = b"REPLAYSESS"
FIRST_SEQ = 1


def packets(msgs):
    """Group messages into MoldUDP64 packets; returns [(first seq, [messages])]."""
    out, cur, size, seq = [], [], 20, FIRST_SEQ
    for m in msgs:
        if cur and size + 2 + len(m) > PACKET_BYTES:
            out.append((seq, cur))
            seq += len(cur)
            cur, size = [], 20
        cur.append(m)
        size += 2 + len(m)
    if cur:
        out.append((seq, cur))
    return out


def wire(seq, msgs):
    head = SESSION + seq.to_bytes(8, "big") + len(msgs).to_bytes(2, "big")
    return head + b"".join(len(m).to_bytes(2, "big") + m for m in msgs)


@cocotb.test()
async def test_real_data_replay(dut):
    watch = json.loads((REPLAY_DIR / "watch.json").read_text())
    msgs = list(read_messages(REPLAY_DIR / "slice.itch", limit=LIMIT))
    n_sym = len(watch)
    rng = random.Random(1)

    # what the RTL must do
    feed = GoldenFeed([(w["locate"], w["base"]) for w in watch], sets_log2=SETS_LOG2,
                      ways=WAYS, hashed=bool(HASHED))
    expected = [o for o in (feed.process_bytes(m) for m in msgs) if o is not None]
    exp_counters = feed.counters()

    d = dut
    d.rst.value = 1
    d.s_axis_tvalid.value = 0
    d.s_axis_tdata.value = 0
    d.s_axis_tkeep.value = 0
    d.s_axis_tlast.value = 0
    d.m_bbo_ready.value = 1
    d.cfg_enable.value = (1 << n_sym) - 1
    d.cfg_locate.value = sum(w["locate"] << (16 * n) for n, w in enumerate(watch))
    d.cfg_base.value = sum(w["base"] << (32 * n) for n, w in enumerate(watch))
    cocotb.start_soon(Clock(d.clk, 10, unit="ns").start())
    cycles = 0

    async def tick():
        nonlocal cycles
        await RisingEdge(d.clk)
        await Timer(1, unit="ns")
        cycles += 1

    for _ in range(3):
        await tick()
    d.rst.value = 0
    await tick()
    # the order table sweeps itself after reset; the book takes no message until it is done
    got = []

    async def monitor():
        while True:
            await RisingEdge(d.clk)
            await Timer(1, unit="ns")
            ready = 0 if (STALL and rng.random() < 0.5) else 1
            d.m_bbo_ready.value = ready
            if int(d.m_bbo_valid.value) and ready:
                got.append(unpack_bbo(int(d.m_bbo.value)))

    cocotb.start_soon(monitor())

    pkts = packets(msgs)
    for seq, group in pkts:
        data = wire(seq, group)
        beats = [data[i:i + 8] for i in range(0, len(data), 8)]
        for n, chunk in enumerate(beats):
            d.s_axis_tdata.value = int.from_bytes(chunk, "little")
            d.s_axis_tkeep.value = (1 << len(chunk)) - 1
            d.s_axis_tlast.value = int(n == len(beats) - 1)
            d.s_axis_tvalid.value = 1
            while True:
                ready = int(d.s_axis_tready.value)
                await tick()
                if ready:
                    break
    d.s_axis_tvalid.value = 0
    for _ in range(100000):
        if len(got) >= len(expected):
            break
        await tick()
    for _ in range(200):
        await tick()
    feed_cycles = cycles

    # compare
    first = next((i for i, (g, e) in enumerate(zip(got, expected)) if g != e), None)
    cnt = tuple(int(x.value) for x in (
        d.par_unknown_count, d.par_len_err_count, d.flt_filtered_count,
        d.bk_miss_count, d.bk_table_full_count, d.bk_dup_count, d.bk_tbl_underflow_count,
        d.bk_outside_count, d.bk_subtick_count, d.bk_lvl_underflow_count))
    dfr = (int(d.dfr_expected_seq.value), int(d.dfr_gap_count.value), int(d.dfr_dup_count.value),
           int(d.dfr_err_count.value), int(d.dfr_session_err_count.value))
    n_msgs = len(msgs)
    summary = dict(messages=n_msgs, packets=len(pkts), bbo_expected=len(expected), bbo_got=len(got),
                   first_mismatch=first, counters=cnt, expected_counters=exp_counters,
                   deframer=dfr, cycles=feed_cycles, stall=STALL, sets_log2=SETS_LOG2,
                   ways=WAYS, hashed=HASHED)
    cocotb.log.info(f"REPLAY {json.dumps(summary)}")
    (REPLAY_DIR / "last_run.json").write_text(json.dumps(summary, indent=1))

    assert dfr == (FIRST_SEQ + n_msgs, 0, 0, 0, 0), f"deframer: {dfr}"
    assert len(got) == len(expected), f"bbo count: got {len(got)}, expected {len(expected)}"
    assert first is None, f"first mismatch at output {first}: got {got[first]}, expected {expected[first]}"
    assert cnt == exp_counters, f"counters: got {cnt}, expected {exp_counters}"
