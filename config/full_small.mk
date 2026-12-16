# Full structure at small sizes, for `make test`: the RAM-by-locate filter (symbol_lookup),
# watch_all and the base price by locate, with 64 book entries so that the RAM sweep after a
# reset takes thousands of cycles, not a million. The real full profile is config/full.mk.
FULL        := 1
N_SYMBOLS   := 64
N_WATCH     := 16
SETS_LOG2   := 11
WAYS        := 16
WINDOW_LOG2 := 10
