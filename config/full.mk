# Full profile (docs/design_frontend.md section 2): whole-market replay in simulation only.
# RAM-by-locate filter, 9,216 book entries, 2^18 sets of 16 ways (about 1.1 Gbit of state).
FULL        := 1
N_SYMBOLS   := 9216
N_WATCH     := 16
SETS_LOG2   := 18
WAYS        := 16
WINDOW_LOG2 := 10
