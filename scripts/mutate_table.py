"""Mutation check of rtl/order_table.sv: break the table one way at a time and check that
tb/test_order_table.py fails for every break (or hangs, which also counts).

Usage (from the repository root, Python environment active, Verilator installed):
    python scripts/mutate_table.py <workdir>          # all mutants
    START=10 python scripts/mutate_table.py <workdir> # from mutant 10

The tests run with WAYS=4, HASHED=1, SETS_LOG2=4, so the hash and the way logic are both used.
The patterns are exact text of the RTL; if the RTL changes, update them (the script stops when
a pattern is not found exactly once).
"""
import os
import re
import subprocess
import sys

repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
work = os.path.abspath(sys.argv[1])
src = open(os.path.join(repo, "rtl/order_table.sv")).read()
pkg = os.path.join(repo, "rtl/pkg/itch_pkg.sv")
TIMEOUT = 120

MUTANTS = [
    ("hit ignores the valid bit", "if (way_e.valid && way_e.tag == tag_q) begin",
     "if (way_e.tag == tag_q) begin"),
    ("tag compare ignores its top bit", "way_e.tag == tag_q", "way_e.tag[TAG_W-2:0] == tag_q[TAG_W-2:0]"),
    ("hash drops the second slice", "(r ^ (r >> SETS_LOG2) ^ (r >> (2 * SETS_LOG2)))",
     "(r ^ (r >> SETS_LOG2))"),
    ("hash drops the first slice", "(r ^ (r >> SETS_LOG2) ^ (r >> (2 * SETS_LOG2)))",
     "(r ^ (r >> (2 * SETS_LOG2)))"),
    ("hash drops the low bits", "(r ^ (r >> SETS_LOG2) ^ (r >> (2 * SETS_LOG2)))",
     "((r >> SETS_LOG2) ^ (r >> (2 * SETS_LOG2)))"),
    ("every way counts as free", "if (!way_e.valid) begin", "if (1'b1) begin"),
    ("way 0 is never searched", "for (int w = WAYS - 1; w >= 0; w--) begin", "for (int w = WAYS - 1; w >= 1; w--) begin"),
    ("delete and reduce write the free way", "    wr_way = hit_way;", "    wr_way = free_way;"),
    ("delete does not write", "        we          = hit;\n        wdata       = '0;",
     "        we          = 1'b0;\n        wdata       = '0;"),
    ("reduce by exactly the shares keeps the order", "if (shares_q >= hit_entry.shares) begin",
     "if (shares_q > hit_entry.shares) begin"),
    ("only way 0 is cleared by the sweep", "      if (state_q == S_SWEEP)\n        mem[w][sweep_idx_q] <= '0;",
     "      if (state_q == S_SWEEP && w == 0)\n        mem[w][sweep_idx_q] <= '0;"),
    ("writes always go to way 0", "else if (state_q == S_COMPARE && we && wr_way == WAY_W'(w))",
     "else if (state_q == S_COMPARE && we && w == 0)"),
    ("read set is not hashed", "wire [SETS_LOG2-1:0] rd_idx = set_of(req_ref);",
     "wire [SETS_LOG2-1:0] rd_idx = req_ref[SETS_LOG2-1:0];"),
    ("write set is not hashed", "assign idx_q = set_of(ref_q);", "assign idx_q = ref_q[SETS_LOG2-1:0];"),
    ("duplicate counter never counts", "if (dup_evt       && ", "if (1'b0 && "),
    ("overflow counter never counts", "if (overflow_evt  && ", "if (1'b0 && "),
    ("underflow counter never counts", "if (underflow_evt && ", "if (1'b0 && "),
    ("lookup answers shares after = 0", "        rsp_shares_new_d = rsp_shares_d;\n      end\n\n      ORD_INSERT",
     "        rsp_shares_new_d = '0;\n      end\n\n      ORD_INSERT"),
    ("insert answers found = 0 when stored in a free way",
     "        end else if (free) begin\n          rsp_found_d      = 1'b1;",
     "        end else if (free) begin\n          rsp_found_d      = 1'b0;"),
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
    path = os.path.join(work, f"order_table_m{n}.sv")
    open(path, "w").write(src.replace(old, new))
    cmd = ["make", "-C", os.path.join(repo, "tb"), "BLOCK=order_table", "SIM=verilator",
           "WAYS=4", "HASHED=1", "SETS_LOG2=4",
           f"VERILOG_SOURCES={pkg} {path}", f"SIM_BUILD={os.path.join(work, f'table_m{n}')}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT).stdout
    except subprocess.TimeoutExpired:
        subprocess.run(["pkill", "-f", f"table_m{n}/Vorder_table"])
        killed += 1
        print(f"[{n:2}] killed   {name}: hangs (timeout)", flush=True)
        continue
    m = re.search(r"TESTS=(\d+) PASS=(\d+) FAIL=(\d+)", out)
    if not m:
        print(f"[{n:2}] NO RESULT (build error?): {name}")
        print(out[-800:])
        sys.exit(1)
    failed = re.findall(r"\*\* test_order_table\.(\w+)\s+FAIL", out)
    if int(m.group(3)) > 0:
        killed += 1
        print(f"[{n:2}] killed   {name}: {', '.join(failed[:3])}{' ...' if len(failed) > 3 else ''}", flush=True)
    else:
        survived += 1
        print(f"[{n:2}] SURVIVED {name}", flush=True)
print(f"\n{killed} killed, {survived} survived, {len(MUTANTS)} mutants")
