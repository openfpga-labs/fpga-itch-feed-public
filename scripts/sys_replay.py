"""System replay: real NASDAQ messages as Ethernet frames through system_top (RTL), compared with
the golden model, output frame by output frame and counter by counter.

    make fast-driver PROFILE=fit
    python scripts/sys_replay.py data/replay_fit/slice.itch --profile fit \
        --watch data/replay_fit/watch.json --faults 0.02 --stall 50

    make fast-driver PROFILE=full
    python scripts/sys_replay.py data/raw/07302019.full.gz --profile full \
        --bases data/replay_all/base_prices.json --workdir data/sys_full

What it does:
  1. reads the messages of the file (a slice or the whole day) once;
  2. runs model/golden_book.py on every message: the expected BBO frame (the 66-byte format of
     docs/design_frontend.md section 5) and the expected counters;
  3. groups the messages into MoldUDP64 packets of up to 1,400 bytes inside Ethernet / IPv4 / UDP
     frames (model/frames.py); with --faults, a faulty copy of a packet (one drop cause of
     eth_ip_udp_rx, or a frame cut short) is sent in front of some packets and must be dropped;
  4. writes cfg.bin (register writes: addresses, watchlist or base prices, enable), frames.bin and
     expected.bin to --workdir, and runs tb/sim_build_fast_<profile>/sys_driver on them;
  5. compares every output frame (the driver does it) and the 29 counters (this script).

The files are written first and the driver reads them, so the two programs never wait on each
other. The whole day needs about 8 GB for frames.bin and about 10 GB for expected.bin.
Reports go to <workdir>/last_run.json and the screen. Nothing here is committed.
"""
import argparse
import json
import pathlib
import random
import struct
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from model import frames                                                  # noqa: E402
from model.golden_book import GoldenFeed                                  # noqa: E402
from model.itch_reader import read_messages                               # noqa: E402

REPO = pathlib.Path(__file__).resolve().parent.parent
SESSION = b"REPLAYSESS"
PACKET_BYTES = 1400
CFG = frames.Config()
OUT = {"dst_mac": 0x0242AC110002, "src_mac": 0x0242AC110001, "src_ip": 0x0A000064,
       "dst_ip": 0x0A000065, "port": 31000}

# register words (docs/design_frontend.md 7.2)
CTRL, MAC_HI, MAC_LO, DST_IP, UDP_PORT = 0x0, 0x1, 0x2, 0x3, 0x4
OSMAC_HI, OSMAC_LO, ODMAC_HI, ODMAC_LO, OSRC_IP, ODST_IP, OPORT = 0x5, 0x6, 0x7, 0x8, 0x9, 0xA, 0xB
WATCH0, LOCATE_BASE = 0x100, 0x10000

# counter index of config/counters.txt
IDX = {n: i for i, n in enumerate(
    "mac_drop type_drop ip_drop len_drop frag_drop proto_drop csum_drop port_drop trunc frames_ok "
    "frames_sent gap dup err session_err unknown len_err filtered miss table_full outside subtick "
    "bk_dup tbl_underflow lvl_underflow dir_full dir_dup dir_missing clear_count".split())}
DROP_FAULTS = [n for n, (_, c) in frames.FAULTS.items() if c not in ("frames_ok",)]


def bbo_frame(bbo, seq):
    """The 66-byte output frame of bbo_udp_tx for a golden bbo (locate, bid, ask), docs section 5."""
    locate, (bv, bp, bq), (av, ap, aq) = bbo
    payload = struct.pack(">IBBHIIII", seq & 0xFFFFFFFF, bv | (av << 1), 0, locate,
                          bp if bv else 0, bq if bv else 0, ap if av else 0, aq if av else 0)
    ip = struct.pack(">BBHHHBBHII", 0x45, 0, 52, 0, 0x4000, 64, 17, 0, OUT["src_ip"], OUT["dst_ip"])
    ip = ip[:10] + struct.pack(">H", frames.rfc1071(ip)) + ip[12:]
    udp = struct.pack(">HHHH", OUT["port"], OUT["port"], 32, 0)
    eth = OUT["dst_mac"].to_bytes(6, "big") + OUT["src_mac"].to_bytes(6, "big") + b"\x08\x00"
    return eth + ip + udp + payload


def config_records(profile, stocks):
    """Register writes: addresses, then the watchlist (fit) or the base prices by locate (full),
    then control (enable, and watch_all for the full profile)."""
    w = []
    mac = int.from_bytes(CFG.mac, "big")
    w += [(MAC_HI, mac >> 32), (MAC_LO, mac & 0xFFFFFFFF), (DST_IP, CFG.dst_ip), (UDP_PORT, CFG.udp_port),
          (OSMAC_HI, OUT["src_mac"] >> 32), (OSMAC_LO, OUT["src_mac"] & 0xFFFFFFFF),
          (ODMAC_HI, OUT["dst_mac"] >> 32), (ODMAC_LO, OUT["dst_mac"] & 0xFFFFFFFF),
          (OSRC_IP, OUT["src_ip"]), (ODST_IP, OUT["dst_ip"]), (OPORT, OUT["port"])]
    if profile == "fit":
        for i, s in enumerate(stocks):
            t = int.from_bytes(s["ticker"].encode().ljust(8, b" "), "big")
            w += [(WATCH0 + 3 * i, t >> 32), (WATCH0 + 3 * i + 1, t & 0xFFFFFFFF),
                  (WATCH0 + 3 * i + 2, s["base"])]
        w.append((CTRL, 2))
    else:
        w += [(LOCATE_BASE + s["locate"], s["base"]) for s in stocks]
        w.append((CTRL, 3))
    return w


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src", help="ITCH file (.itch or .gz)")
    ap.add_argument("--profile", choices=["fit", "full"], required=True)
    ap.add_argument("--watch", help="fit profile: watch.json (ticker, locate, base)")
    ap.add_argument("--bases", help="full profile: base_prices.json (every stock)")
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--limit", type=int, default=None, help="messages to read")
    ap.add_argument("--faults", type=float, default=0.0, help="probability of a faulty frame before a packet")
    ap.add_argument("--stall", type=int, default=0, help="percent of cycles with m_axis_tready low")
    ap.add_argument("--sets-log2", type=int, default=None)
    ap.add_argument("--ways", type=int, default=16)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--no-run", action="store_true", help="only write the files")
    ap.add_argument("--run-only", action="store_true", help="run the driver on the files of an earlier --no-run")
    ap.add_argument("--driver", default=None, help="path of sys_driver (default tb/sim_build_fast_<profile>)")
    a = ap.parse_args()

    work = pathlib.Path(a.workdir or REPO / "data" / f"sys_{a.profile}")
    work.mkdir(parents=True, exist_ok=True)
    stocks = json.loads(pathlib.Path(a.watch if a.profile == "fit" else a.bases).read_text())
    sets_log2 = a.sets_log2 or (11 if a.profile == "fit" else 18)
    feed = GoldenFeed([(s["locate"], s["base"]) for s in stocks], sets_log2=sets_log2, ways=a.ways, hashed=True)
    rng = random.Random(a.seed)

    if a.run_only:
        g = json.load(open(work / "expected_counters.json"))
        exp, n_msgs, n_pkts, n_bbo, n_faults = g["expected"], g["messages"], g["packets"], g["bbo"], g["faults"]
        return run_driver(a, work, exp, n_msgs, n_pkts, n_bbo, n_faults, sets_log2, time.time(), g.get("generate_s", 0))
    cfg_recs = config_records(a.profile, stocks)
    with open(work / "cfg.bin", "wb") as f:
        for addr, data in cfg_recs:
            f.write(struct.pack("<II", addr, data))

    exp = {k: 0 for k in IDX}
    seq, n_msgs, n_pkts, n_bbo, n_faults = 1, 0, 0, 0, 0
    t0 = time.time()
    fr = open(work / "frames.bin", "wb", buffering=1 << 20)
    ex = open(work / "expected.bin", "wb", buffering=1 << 20)
    cur, size = [], 20

    def emit(group):
        nonlocal seq, n_pkts, n_faults
        pkt = frames.mold_packet(SESSION, seq, group)
        seq += len(group)
        if a.faults and rng.random() < a.faults:                  # a faulty copy first: must be dropped
            if rng.random() < 0.15:
                frame = frames.build_frame(CFG, pkt, truncate=rng.randint(1, frames.HEADER_LEN - 1))
            else:
                frame, _ = frames.faulty_frame(CFG, pkt, rng.choice(DROP_FAULTS))
            res = frames.rx_check(CFG, frame)
            assert not res.ok
            exp[res.counter] += 1
            n_faults += 1
            fr.write(struct.pack("<I", len(frame)) + frame)
        frame = frames.build_frame(CFG, pkt)
        fr.write(struct.pack("<I", len(frame)) + frame)
        n_pkts += 1

    for m in read_messages(a.src, limit=a.limit):
        n_msgs += 1
        if m[0] == 0x53 and len(m) > 11 and m[11] == 0x4F:        # System Event 'O': a clear
            exp["clear_count"] += 1
        bbo = feed.process_bytes(m)
        if bbo is not None:
            ex.write(bbo_frame(bbo, n_bbo))
            n_bbo += 1
        if cur and size + 2 + len(m) > PACKET_BYTES:
            emit(cur)
            cur, size = [], 20
        cur.append(m)
        size += 2 + len(m)
        if n_msgs % 5_000_000 == 0:
            print(f"  {n_msgs:,} messages, {n_bbo:,} bbo, {time.time() - t0:.0f} s", flush=True)
    if cur:
        emit(cur)
    fr.close()
    ex.close()

    exp["frames_ok"] = n_pkts
    exp["frames_sent"] = n_bbo
    exp["unknown"], exp["len_err"], exp["filtered"] = feed.unknown, feed.len_err, feed.filtered
    miss, full, dup, tunder, outside, subtick, lunder = feed.book.counters()
    exp.update(miss=miss, table_full=full, bk_dup=dup, tbl_underflow=tunder, outside=outside,
               subtick=subtick, lvl_underflow=lunder)
    print(f"generated {n_msgs:,} messages, {n_pkts:,} packets, {n_faults:,} faulty frames, "
          f"{n_bbo:,} expected BBO frames in {time.time() - t0:.0f} s", flush=True)
    json.dump({"expected": exp, "messages": n_msgs, "packets": n_pkts, "bbo": n_bbo, "faults": n_faults,
               "generate_s": round(time.time() - t0)}, open(work / "expected_counters.json", "w"), indent=1)
    if a.no_run:
        return 0
    return run_driver(a, work, exp, n_msgs, n_pkts, n_bbo, n_faults, sets_log2, t0, round(time.time() - t0))


def run_driver(a, work, exp, n_msgs, n_pkts, n_bbo, n_faults, sets_log2, t0, gen_s):
    driver = pathlib.Path(a.driver) if a.driver else REPO / "tb" / f"sim_build_fast_{a.profile}" / "sys_driver"
    cmd = [str(driver), "--cfg", str(work / "cfg.bin"), "--frames", str(work / "frames.bin"),
           "--expect", str(work / "expected.bin"), "--stall", str(a.stall), "--seed", str(a.seed),
           "--total-frames", str(n_pkts + n_faults)]
    t1 = time.time()
    # stderr is not captured: the driver's progress lines (frames, percent, elapsed, ETA) appear live
    r = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
    line = next((l for l in r.stdout.splitlines() if l.startswith("result=")), "")
    got = dict(kv.split("=") for kv in line.split())
    if not line:
        print("driver gave no result line:", r.stdout[-500:])
        return 1
    counters = {k: int(got[f"c{i}"]) for k, i in IDX.items()}
    bad = {k: (counters[k], exp[k]) for k in IDX if counters[k] != exp[k]}
    ok = got["result"] == "PASS" and not bad
    summary = {"result": "PASS" if ok else "FAIL", "profile": a.profile, "messages": n_msgs,
               "packets": n_pkts, "faulty_frames": n_faults, "bbo_expected": n_bbo,
               "driver": {k: got[k] for k in ("result", "frames_in", "out_frames", "expect_frames",
                                              "mismatches", "first_mismatch", "cycles")},
               "stall_pct": a.stall, "sets_log2": sets_log2, "ways": a.ways, "faults": a.faults,
               "counters": counters, "expected_counters": exp, "counter_mismatches": bad,
               "generate_s": gen_s, "run_s": round(time.time() - t1), "source": str(a.src)}
    json.dump(summary, open(work / "last_run.json", "w"), indent=1)
    print(json.dumps({k: summary[k] for k in ("result", "messages", "packets", "faulty_frames",
                                              "bbo_expected", "driver", "counter_mismatches")}, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
