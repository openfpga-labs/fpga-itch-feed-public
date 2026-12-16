"""Mutation check of rtl/order_book_tob.sv: break the controller one way at a time and
check that tb/test_order_book.py fails for every break (or hangs, which also counts).

Usage (from the repository root, Python environment active, Verilator installed):
    python scripts/mutate_book.py <workdir>          # all mutants
    START=10 python scripts/mutate_book.py <workdir> # from mutant 10

The patterns are exact text of the RTL; if the RTL changes, update them (the script stops
when a pattern is not found exactly once).
"""
import os
import re
import subprocess
import sys

repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
work = os.path.abspath(sys.argv[1])
src = open(os.path.join(repo, "rtl/order_book_tob.sv")).read()
others = " ".join(os.path.join(repo, p) for p in
                  ["rtl/pkg/itch_pkg.sv", "rtl/order_table.sv", "rtl/price_levels.sv"])
TIMEOUT = 60   # seconds; a mutant that deadlocks the controller never finishes

MUTANTS = [
    ("reduce removes the wrong amount", "o_amt_q   <= tbl_rsp_shares - tbl_rsp_shares_new;",
     "o_amt_q   <= tbl_rsp_shares_new;"),
    ("no undo when the price is rejected", "if (lvl_rsp_rejected) state_q <= S_UNDO;",
     "if (1'b0) state_q <= S_UNDO;"),
    ("duplicate insert keeps the old shares in the book", "end else if (tbl_rsp_dup) begin",
     "end else if (1'b0) begin"),
    ("replace inserts the old reference", "wire [ORDER_REF_W-1:0] ins_ref = (type_q == MSG_REPLACE) ? nref_q : ref_q;",
     "wire [ORDER_REF_W-1:0] ins_ref = ref_q;"),
    ("replace loses the side of the old order", "side_q    <= tbl_rsp_side;      // a Replace keeps the side of the old order",
     "side_q    <= side_q;"),
    ("change flag of the first step is dropped", "        S_ADDW: begin\n          if (lvl_rsp_valid) begin\n            chg_q <= chg_q || lvl_rsp_changed;",
     "        S_ADDW: begin\n          if (lvl_rsp_valid) begin\n            chg_q <= lvl_rsp_changed;"),
    ("miss counter never counts", "else if (tbl_rsp_valid && !tbl_rsp_found &&",
     "else if (tbl_rsp_valid && !tbl_rsp_found && 1'b0 &&"),
    ("output has the wrong stock locate", "m_bbo.stock_locate <= loc_q;", "m_bbo.stock_locate <= 16'd0;"),
    ("output bid price is the ask price", "m_bbo.bid_px       <= lvl_bid_px;", "m_bbo.bid_px       <= lvl_ask_px;"),
    ("a full table still adds to the levels", "            if (tbl_rsp_overflow) begin\n              state_q <= S_OUT;",
     "            if (tbl_rsp_overflow) begin\n              state_q <= S_ADD;"),
    ("output overwritten when not taken", "end else if (!m_bbo_valid || m_bbo_ready) begin", "end else begin"),
    ("delete of an unknown order still removes shares",
     "o_amt_q   <= tbl_rsp_shares;\n            if (tbl_rsp_found) state_q <= S_SUBO;",
     "o_amt_q   <= tbl_rsp_shares;\n            if (1'b1) state_q <= S_SUBO;"),
    ("execution uses the message price",
     "o_price_q <= tbl_rsp_price;\n            o_amt_q   <= tbl_rsp_shares - tbl_rsp_shares_new;",
     "o_price_q <= price_q;\n            o_amt_q   <= tbl_rsp_shares - tbl_rsp_shares_new;"),
    ("window base of stock 0 for every stock", ".req_base(cfg_base[sym_q])", ".req_base(cfg_base[0])"),
    ("duplicate removes the new shares, not the old",
     "o_amt_q   <= tbl_rsp_shares;\n              state_q   <= S_SUBO;",
     "o_amt_q   <= shares_q;\n              state_q   <= S_SUBO;"),
    ("replace never inserts the new order", "else if (type_q == MSG_REPLACE) state_q <= S_INS;",
     "else if (type_q == MSG_REPLACE) state_q <= S_OUT;"),
    ("duplicate does not go on to the add", "if (ins_done_q)                 state_q <= S_ADD;   // after a duplicate insert",
     "if (1'b0)                       state_q <= S_ADD;"),
    ("changes never reported", "else if (!m_bbo_valid || m_bbo_ready) begin\n            m_bbo.stock_locate",
     "else if (1'b0) begin\n            m_bbo.stock_locate"),
]

os.makedirs(work, exist_ok=True)
start = int(os.environ.get("START", "0"))
killed = survived = 0
for n, (name, old, new) in enumerate(MUTANTS):
    if n < start:
        continue
    if src.count(old) != 1:
        print(f"[{n:2}] PATTERN NOT UNIQUE ({src.count(old)}): {name}")
        sys.exit(1)
    path = os.path.join(work, f"order_book_tob_m{n}.sv")
    open(path, "w").write(src.replace(old, new))
    cmd = ["make", "-C", os.path.join(repo, "tb"), "BLOCK=order_book", "SIM=verilator",
           f"VERILOG_SOURCES={others} {path}", f"SIM_BUILD={os.path.join(work, f'book_m{n}')}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT).stdout
    except subprocess.TimeoutExpired:
        subprocess.run(["pkill", "-f", f"book_m{n}/Vtop"])
        killed += 1
        print(f"[{n:2}] killed   {name}: hangs (timeout)", flush=True)
        continue
    m = re.search(r"TESTS=(\d+) PASS=(\d+) FAIL=(\d+)", out)
    if not m:
        print(f"[{n:2}] NO RESULT (build error?): {name}")
        print(out[-800:])
        sys.exit(1)
    failed = re.findall(r"\*\* test_order_book\.(\w+)\s+FAIL", out)
    if int(m.group(3)) > 0:
        killed += 1
        print(f"[{n:2}] killed   {name}: {', '.join(failed[:3])}{' ...' if len(failed) > 3 else ''}", flush=True)
    else:
        survived += 1
        print(f"[{n:2}] SURVIVED {name}", flush=True)
print(f"\n{killed} killed, {survived} survived, {len(MUTANTS)} mutants")
