"""Latency of the whole pipeline in cycles: one message per frame into an empty system_top (fit
profile), cycles from the input frame to the first beat of the BBO frame.

    make fast-driver PROFILE=fit
    python scripts/latency_report.py [--rounds 4] [--gap 600] [--out results/latency_report.md]

Each probe is one MoldUDP64 packet with one message in one Ethernet frame. After every frame the
driver idles for --gap cycles, so the pipeline is empty when the next frame starts. The driver
(tb/fast/sys_driver.cpp --trace) logs the clock cycle of the first and the last accepted input beat
of every frame and of the first beat of every output frame. The expected output frames are written
too, so the driver also checks that the output equals the golden model.

Reported per message type, for the probes that change the best bid or ask (so a frame comes out):
  last-to-first   last input beat accepted -> first output beat. This is the processing latency of
                  the design: the deframer stores the whole packet before it releases a message,
                  so the time to receive the frame is not part of it.
  first-to-first  first input beat accepted -> first output beat. This includes receiving the frame
                  (8 bytes per beat, 10 Gb/s at 156.25 MHz).
Nanoseconds are cycles x 6.4 ns (156.25 MHz, timing met: results/vivado_fit.md).
"""
import argparse
import pathlib
import statistics
import struct
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
from model import frames                                  # noqa: E402
from model.golden_book import GoldenFeed                  # noqa: E402
from model.itch_messages import encode                    # noqa: E402
import sys_replay                                         # noqa: E402

PERIOD_NS = 6.4
STOCK = {"ticker": "SPY", "locate": 7397, "base": 2954300}
SESSION = b"LATENCYSES"


def scenario(round_no):
    """(label, message bytes) of one round. The book is empty at the end of a round."""
    loc, base = STOCK["locate"], STOCK["base"]
    r = 1000 * (round_no + 1)
    f = dict(stock_locate=loc)
    A = lambda ref, side, px, sh: encode("A", dict(f, order_ref=ref, side=side, price=px, shares=sh))
    return [
        ("A new best bid",       A(r + 0, "B", base, 100)),
        ("A new best ask",       A(r + 1, "S", base + 500, 200)),
        ("A at the best bid",    A(r + 2, "B", base, 50)),
        ("E execute",            encode("E", dict(f, order_ref=r + 0, shares=40))),
        ("U replace",            encode("U", dict(f, order_ref=r + 2, new_order_ref=r + 3, price=base + 100, shares=60))),
        ("X cancel",             encode("X", dict(f, order_ref=r + 0, shares=10))),
        ("D delete best bid",    encode("D", dict(f, order_ref=r + 3))),
        ("D delete (bid gone)",  encode("D", dict(f, order_ref=r + 0))),
        ("D delete (ask gone)",  encode("D", dict(f, order_ref=r + 1))),
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=4)
    ap.add_argument("--gap", type=int, default=600)
    ap.add_argument("--workdir", default=str(REPO / "data" / "latency_fit"))
    ap.add_argument("--out", default=None, help="write the table as markdown to this file")
    a = ap.parse_args()
    work = pathlib.Path(a.workdir)
    work.mkdir(parents=True, exist_ok=True)
    feed = GoldenFeed([(STOCK["locate"], STOCK["base"])], sets_log2=11, ways=16, hashed=True)

    with open(work / "cfg.bin", "wb") as f:
        for addr, data in sys_replay.config_records("fit", [STOCK]):
            f.write(struct.pack("<II", addr, data))

    probes = []                     # (label, message) in frame order; the first frame is the R message
    seq, n_bbo = 1, 0
    fr, ex = open(work / "frames.bin", "wb"), open(work / "expected.bin", "wb")
    expects_out = []                # per frame: True if the golden model emits a BBO frame

    def send(msg):
        nonlocal seq, n_bbo
        pkt = frames.mold_packet(sys_replay.SESSION, seq, [msg])
        seq += 1
        frame = frames.build_frame(sys_replay.CFG, pkt)
        fr.write(struct.pack("<I", len(frame)) + frame)
        bbo = feed.process_bytes(msg)
        if bbo is not None:
            ex.write(sys_replay.bbo_frame(bbo, n_bbo))
            n_bbo += 1
        expects_out.append(bbo is not None)

    send(encode("R", dict(stock_locate=STOCK["locate"], stock=STOCK["ticker"].encode().ljust(8, b" "))))
    probes.append(("R (directory)", None))
    for rnd in range(a.rounds):
        for label, msg in scenario(rnd):
            send(msg)
            probes.append((label, msg))
    fr.close()
    ex.close()

    driver = REPO / "tb" / "sim_build_fast_fit" / "sys_driver"
    cmd = [str(driver), "--cfg", str(work / "cfg.bin"), "--frames", str(work / "frames.bin"),
           "--expect", str(work / "expected.bin"), "--gap", str(a.gap), "--trace", str(work / "trace.txt")]
    r = subprocess.run(cmd, capture_output=True, text=True)
    print(r.stdout.strip().split(" c0=")[0])
    if r.returncode != 0:
        print(r.stderr[-2000:])
        sys.exit("driver failed: the output differs from the golden model")

    ins, outs = {}, []
    for line in open(work / "trace.txt"):
        p = line.split()
        if p[0] == "in":
            ins[int(p[1])] = (int(p[2]), int(p[3]))
        else:
            outs.append(int(p[2]))
    k = 0
    rows = {}                       # label -> list of (last_to_first, first_to_first)
    for i, (label, msg) in enumerate(probes):
        if not expects_out[i]:
            continue
        first_in, last_in = ins[i]
        out = outs[k]
        k += 1
        assert out > last_in, (label, out, last_in)
        rows.setdefault(label, []).append((out - last_in, out - first_in))
    assert k == len(outs), (k, len(outs))

    lines = ["| Message | Probes | Last input beat to first output beat (cycles) | ns | First input beat to first output beat (cycles) | ns |",
             "|---|---|---|---|---|---|"]
    for label, v in rows.items():
        lf = [x[0] for x in v]
        ff = [x[1] for x in v]
        lines.append(f"| {label} | {len(v)} | {min(lf)} to {max(lf)} | {min(lf) * PERIOD_NS:.1f} to {max(lf) * PERIOD_NS:.1f} "
                     f"| {min(ff)} to {max(ff)} | {min(ff) * PERIOD_NS:.1f} to {max(ff) * PERIOD_NS:.1f} |")
    allv = [x for v in rows.values() for x in v]
    lines.append(f"| all | {len(allv)} | {min(x[0] for x in allv)} to {max(x[0] for x in allv)} "
                 f"(median {statistics.median(x[0] for x in allv):.0f}) | | {min(x[1] for x in allv)} to {max(x[1] for x in allv)} | |")
    text = "\n".join(lines)
    print(text)
    if a.out:
        pathlib.Path(a.out).write_text(text + "\n")


if __name__ == "__main__":
    main()
