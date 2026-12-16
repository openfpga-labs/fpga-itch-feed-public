#!/usr/bin/env python3
"""Draw the valid/last handshake signals of system_top from a VCD file as an SVG timing diagram.

Shows one ITCH message going through the pipeline: the input frame on s_axis, each stage's valid,
and the BBO frame on m_axis. Signals are sampled at the rising edge of clk, so each column is one
cycle (6.4 ns at 156.25 MHz).

Make the VCD with the system_top test under Icarus (the FST=-vcd override makes vvp write VCD):

    make -C tb BLOCK=system_top PROFILE=fit WAVES=1 FST=-vcd COCOTB_TEST_FILTER=test_frame_to_bbo_frame
    python scripts/wave_svg.py tb/sim_build_system_top_fit_icarus/system_top.fst docs/img/waveform.svg

(The dump keeps the .fst name that cocotb gives it, but its content is VCD.)
"""
import argparse
import sys

# (label, signal at the top scope, stage note)
SIGNALS = [
    ("s_axis_tvalid", "s_axis_tvalid", "Ethernet frame in"),
    ("s_axis_tlast", "s_axis_tlast", ""),
    ("eth_tvalid", "eth_tvalid", "UDP payload (eth_ip_udp_rx)"),
    ("msg_tvalid", "msg_tvalid", "ITCH message (moldudp64_deframer)"),
    ("par_valid", "par_valid", "parsed message (itch_parser)"),
    ("flt_valid", "flt_valid", "watched stock (symbol_filter)"),
    ("bbo_valid", "bbo_valid", "best bid / ask (order_book_tob)"),
    ("m_axis_tvalid", "m_axis_tvalid", "BBO frame out (bbo_udp_tx)"),
    ("m_axis_tlast", "m_axis_tlast", ""),
]


def read_vcd(path, names):
    """Return {name: [(time, value)]} for the 1-bit signals in the top scope, and the clk changes."""
    want = set(names) | {"clk"}
    ids, depth, changes = {}, 0, {}
    t = 0
    with open(path) as f:
        in_defs = True
        for line in f:
            s = line.split()
            if not s:
                continue
            if in_defs:
                if s[0] == "$scope":
                    depth += 1
                elif s[0] == "$upscope":
                    depth -= 1
                elif s[0] == "$var" and depth == 1 and s[4] in want and s[2] == "1":
                    ids.setdefault(s[3], []).append(s[4])
                elif s[0] == "$enddefinitions":
                    in_defs = False
                    changes = {n: [] for n in want}
                continue
            tok = s[0]
            if tok[0] == "#":
                t = int(tok[1:])
            elif tok[0] in "01xzXZ" and tok[1:] in ids:
                for n in ids[tok[1:]]:
                    changes[n].append((t, tok[0]))
    missing = want - {n for v in ids.values() for n in v}
    if missing:
        sys.exit(f"signals not in the VCD top scope: {sorted(missing)}")
    return changes


def sample(changes, edges):
    """Value of a signal just before each rising clock edge (what the flops see)."""
    out, i, v = [], 0, "x"
    for e in edges:
        while i < len(changes) and changes[i][0] < e:
            v = changes[i][1]
            i += 1
        out.append(v)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("vcd")
    ap.add_argument("svg")
    ap.add_argument("--frame", type=int, default=1, help="which input frame to follow (0 = first)")
    ap.add_argument("--before", type=int, default=3, help="cycles shown before the input frame")
    ap.add_argument("--after", type=int, default=3, help="cycles shown after the output frame")
    a = ap.parse_args()

    ch = read_vcd(a.vcd, [s[1] for s in SIGNALS])
    edges = [t for t, v in ch["clk"] if v == "1"]
    w = {n: sample(ch[n], edges) for _, n, _ in SIGNALS}

    # cycle of the first beat of input frame N, of its last beat, and of the first and last beat
    # of the next output frame
    starts = [k for k in range(len(edges)) if w["s_axis_tvalid"][k] == "1"
              and (k == 0 or w["s_axis_tvalid"][k - 1] != "1" or w["s_axis_tlast"][k - 1] == "1")]
    if a.frame >= len(starts):
        sys.exit(f"only {len(starts)} input frames in the VCD")
    first_in = starts[a.frame]
    last_in = next(k for k in range(first_in, len(edges)) if w["s_axis_tvalid"][k] == "1" and w["s_axis_tlast"][k] == "1")
    first_out = next(k for k in range(last_in, len(edges)) if w["m_axis_tvalid"][k] == "1")
    last_out = next(k for k in range(first_out, len(edges)) if w["m_axis_tvalid"][k] == "1" and w["m_axis_tlast"][k] == "1")
    lo, hi = first_in - a.before, last_out + a.after + 1
    n = hi - lo

    cw, rh, lw, top = 8, 26, 345, 66
    width, height = lw + n * cw + 20, top + len(SIGNALS) * rh + 84
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
         f'viewBox="0 0 {width} {height}" font-family="Helvetica, Arial, sans-serif" font-size="12">',
         f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
         f'<text x="10" y="20" font-size="14" font-weight="bold">One add order through system_top '
         f'(fit profile, simulation)</text>',
         f'<text x="10" y="38" fill="#555">One step = one clock cycle (6.4 ns at 156.25 MHz); '
         f'the scale counts cycles from the first input beat.</text>']

    def x(k):
        return lw + (k - lo) * cw

    for k in range(lo, hi + 1, 10):
        o.append(f'<line x1="{x(k)}" y1="{top - 8}" x2="{x(k)}" y2="{top + len(SIGNALS) * rh}" stroke="#e4e4e4"/>')
        o.append(f'<text x="{x(k)}" y="{top - 12}" fill="#888" text-anchor="middle" font-size="10">{k - first_in}</text>')
    for r, (label, name, note) in enumerate(SIGNALS):
        y0 = top + r * rh
        hi_y, lo_y = y0 + 4, y0 + rh - 8
        o.append(f'<text x="10" y="{lo_y}" font-family="Menlo, monospace">{label}</text>')
        o.append(f'<text x="125" y="{lo_y}" fill="#555">{note}</text>')
        pts, prev = [], None
        for k in range(lo, hi):
            v = w[name][k]
            yy = hi_y if v == "1" else lo_y
            if prev is not None and yy != prev:
                pts.append((x(k), prev))
            pts.append((x(k), yy))
            pts.append((x(k + 1), yy))
            prev = yy
        path = " ".join(f"{px},{py}" for px, py in pts)
        o.append(f'<polyline points="{path}" fill="none" stroke="#1f5fbf" stroke-width="1.6"/>')

    ya = top + len(SIGNALS) * rh + 26
    for k0, k1, txt in [(last_in, first_out, f"last input beat to first output beat: {first_out - last_in} cycles"),
                        (first_in, first_out, f"first input beat to first output beat: {first_out - first_in} cycles")]:
        o.append(f'<line x1="{x(k0)}" y1="{ya}" x2="{x(k1)}" y2="{ya}" stroke="#c0392b" stroke-width="1.4"/>')
        o.append(f'<line x1="{x(k0)}" y1="{ya - 5}" x2="{x(k0)}" y2="{ya + 5}" stroke="#c0392b"/>')
        o.append(f'<line x1="{x(k1)}" y1="{ya - 5}" x2="{x(k1)}" y2="{ya + 5}" stroke="#c0392b"/>')
        o.append(f'<text x="{x(k0)}" y="{ya - 7}" fill="#c0392b">{txt}</text>')
        ya += 28
    o.append("</svg>")
    with open(a.svg, "w") as f:
        f.write("\n".join(o) + "\n")
    print(f"cycles: first in {first_in}, last in {last_in}, first out {first_out}, last out {last_out}; "
          f"last-in to first-out {first_out - last_in}, first-in to first-out {first_out - first_in}")


if __name__ == "__main__":
    main()
