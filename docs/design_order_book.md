# Design: order book (multi-symbol top of book)

Status: implemented and tested. The Python model (`model/golden_book.py`) is written from this document, so every rule here is a rule the RTL and the model both follow.

Numbers marked *(estimate)* are calculations or guesses that Vivado reports and simulation must confirm before they go in the README.

---

## 1. What the block does

It reads decoded ITCH messages from `itch_parser`, rebuilds the order book for a configured **watchlist of stocks**, and reports the best bid and best ask of each stock whenever they change.

```
 itch_parser
     | itch_msg_t (valid / ready)
     v
 symbol_filter  (keeps messages of watchlist stocks, adds the stock index)
     | itch_msg_t + stock index (valid / ready)
     v
 order_book_tob  (controller, one message at a time)
     |  requests / responses                 |  requests / responses
     v                                       v
 order_table  (order ref -> side, price,     price_levels  (per stock and side:
  shares; shared by all stocks)               total shares per price tick,
                                              best price search)
     |
     v
 m_bbo (bbo_t, valid / ready): one result per change of a watched stock's best bid or ask
```

Out of scope in v1: order entry, risk, depth beyond the best level, stocks that are not on the watchlist, price windows that follow the market (section 11).

## 2. Decisions

| # | Decision | Choice | Why |
|---|---|---|---|
| 1 | Stocks | `N_SYMBOLS` watchlist, default 16; one stock is the `N_SYMBOLS = 1` configuration of the same design | A one-stock book shows the path works but not how state scales. The sweep "symbols versus block RAM" is a result we can publish |
| 2 | Price storage | Dense array of total shares per price tick, per stock and side | Add and cancel are one read-modify-write. Same family as the fixed-tick book in public FPGA work |
| 3 | Best price search | Two-level bitmap: a 32-bit summary per stock and side in registers, the bitmap words in RAM | Avoids a 1,024-bit priority encoder (timing risk) and keeps the bitmaps out of flip-flops |
| 4 | Window position | Configured per stock (`cfg_base`), not set by the first order | The first order of a day is often far from the market. A host also knows a reference price at the start of the day |
| 5 | Sub-tick prices | Merged into the tick below; the exact price stays in `order_table` | Real data has sub-penny orders; rejecting them would drop real liquidity |
| 6 | Order table | Unchanged, shared by all stocks | Order references are unique across the whole day, so one table serves every stock |
| 7 | Concurrency | One message at a time | Simple and verifiable. The honest claim is "bit-exact, N cycles per message" |
| 8 | Output | One `bbo_t` per change, with valid / ready, no FIFO | The controller stalls the parser when the output is not taken |
| 9 | Watchlist match | A separate block, `symbol_filter`, between the parser and the controller | A small block with one job and its own test. The controller then handles one stock index per message |

## 3. Parameters (`itch_pkg.sv`)

| Name | Default | Meaning |
|---|---|---|
| `BOOK_SYMBOLS` (module parameter `N_SYMBOLS`) | 16 | Stocks on the watchlist |
| `SYM_W` | `$clog2(N_SYMBOLS)`, at least 1 | Width of the stock index |
| `PRICE_WINDOW_LOG2` | 10 | Ticks per window: 1,024 (6 to 10 supported) |
| `PRICE_TICK` | 100 | Price units per tick: $0.01 |
| `ORDER_SETS_LOG2` | 11 | Sets of the order table: 2^11 sets, 32,768 orders at 16 ways |
| `ORDER_WAYS` | 16 | Orders per set (module parameter `WAYS`, 1 or more). Section 4.1 gives the measured choice |
| `ORDER_HASHED` | 1 | 0: the set is the low bits of the order reference. 1: the set is the hash of section 4.1 (module parameter `HASHED`) |

Prices carry four implied decimals, so a window of 1,024 ticks is $10.24 wide. These defaults are starting points. The synthesis sweep (section 10) chooses the README configuration.

## 4. `order_table` (exists)

Port list and behaviour: `rtl/order_table.sv`. It is keyed by order reference and holds side, price and shares. Operations: `ORD_INSERT`, `ORD_DELETE`, `ORD_REDUCE`, `ORD_LOOKUP`. Every response carries the entry **as it was before** the operation, and `rsp_shares_new`, the shares after it.

Rules the controller relies on:

- `ORD_DELETE`: `rsp_found = 0` if the order is unknown. Otherwise the removed amount is `rsp_shares`.
- `ORD_REDUCE` by `x`: `rsp_found = 0` if unknown. Otherwise the removed amount is `rsp_shares - rsp_shares_new`. If `x` exceeds the shares held, the order is removed and `underflow_count` goes up; the removed amount is then `rsp_shares`.
- `ORD_INSERT`: `rsp_overflow = 1` if every way of the set is taken; nothing is stored. The lowest free way is taken (way 0 first).
- A reference that is already stored is found in the lowest way that holds it (there is at most one).

### 4.1 Set index and ways (measured on a full real day)

**Problem.** On the 2019-07-30 NASDAQ file the order references of the watched stocks are never 2 or 3 modulo 4, so with the set taken from the low bits half of the sets are never used, and a 2-way table drops orders long before it is full. Measured on SPY, AMD and ZION for the whole day (peak 16,097 live orders), against an exact book without table or window limits (`scripts/replay_model.py`; best bid and ask identical after each book message):

| Table | Entries | Set index | Identical |
|---|---|---|---|
| 2^13 sets, 2 ways (first design) | 16,384 | low bits | 21.95% |
| 2^14 sets, 2 ways | 32,768 | low bits | 46.08% |
| 2^13 sets, 4 ways | 32,768 | hash | 76.20% |
| 2^12 sets, 8 ways | 32,768 | hash | 99.03% |
| 2^11 sets, 16 ways | 32,768 | hash | 100.00% |

**Rule.** With `HASHED = 1`, let `b = SETS_LOG2` and `r` the 64-bit order reference. The set is the low `b` bits of `r ^ (r >> b) ^ (r >> 2b)`. The tag stays `r[63:b]`. The low `b` bits of `r` can be recovered from the set and the tag, so a stored entry still identifies its reference exactly and two different references can never match. With `HASHED = 0` the set is `r[b-1:0]`, as before.

**Ways.** All ways of the set are read together and their tags compared. Hit: the lowest way whose tag matches. Free: the lowest way that is not valid. One RAM per way. The response comes 7 cycles after the request: the RAM is read from the registered reference (one cycle), has an output register (one more), then match, select, execute and write.

**Cost.** The entry width is unchanged (117 bits at 13 sets). 2^11 sets of 16 ways is 32,768 entries, about 3.8 Mbit. The block RAM count depends on how the tool packs the entry; the Vivado report is the number to quote (section 9).

**Configuration (the package default):** `SETS_LOG2 = 11`, `WAYS = 16`, `HASHED = 1`. The full-day RTL replay passes with it (`results/real_data_replay.md`). The table above holds for the three stocks named; other stocks need their own sizing with `scripts/replay_model.py`.

**`rsp_dup`:** an output that is 1 when `ORD_INSERT` found the reference already stored and wrote over it. The response then holds the old entry, so the controller can remove the old shares from their level. Real ITCH data should never contain a duplicate; `dup_count` is the evidence.

## 5. `price_levels` (rewrite of the current module)

### 5.1 Interface

| Port | Dir | Meaning |
|---|---|---|
| `req_valid`, `req_ready` | in, out | Handshake. One request at a time |
| `req_op` (`lvl_op_e`) | in | `LVL_ADD` or `LVL_SUB` |
| `req_sym` | in | Stock index, `SYM_W` bits |
| `req_side` | in | `SIDE_BUY` = bid, `SIDE_SELL` = ask |
| `req_price`, `req_shares` | in | Exact price (raw units) and quantity |
| `req_base` | in | Price of tick 0 for this stock (the controller selects it from `cfg_base`) |
| `rsp_valid` | out | One cycle pulse |
| `rsp_rejected` | out | The price is outside the window |
| `rsp_subtick` | out | The price was merged into the tick below |
| `rsp_bbo_changed` | out | This stock's best bid or ask (price or quantity) differs from after its previous request |
| `rsp_bid_valid`, `rsp_bid_px`, `rsp_bid_qty`, `rsp_ask_valid`, `rsp_ask_px`, `rsp_ask_qty` | out | This stock's best bid and ask after the request |
| `outside_count`, `subtick_count`, `underflow_count` | out | 32-bit saturating counters: requests rejected, ADDs merged into the tick below, SUBs larger than the tick held |

### 5.2 Addressing

```
offset = req_price - req_base                  (rejected if req_price < req_base)
idx    = offset / PRICE_TICK                   (integer division, rounds down)
reject = idx >= 2^PRICE_WINDOW_LOG2
sub    = (offset % PRICE_TICK) != 0
```

The reported price of a tick is `req_base + idx * PRICE_TICK`. Orders at sub-tick prices are summed into the tick below. A removal uses the price stored in `order_table`, so it lands in the same tick the order was added to, as long as `cfg_base` does not change while orders are live.

### 5.3 State, per stock and side

| State | Size at 1,024 ticks | Where |
|---|---|---|
| Total shares per tick | 1,024 × 32 bits | RAM, address `{sym, side, idx}` |
| Non-empty bitmap | 32 words × 32 bits | RAM |
| Summary: bit `w` = "word `w` is non-zero" | 32 bits | Registers |
| Best tick, "has a best" flag | 10 + 1 bits | Registers |
| Last reported best (price, quantity, valid) | about 65 bits | Registers, to detect a change |

The quantity RAM is not cleared: a tick's total is read only when its bitmap bit is set. After reset the bitmap RAM is cleared by a sweep (as `order_table` does, with `req_ready` low until it finishes), and reset clears the summaries and the stored bests.

### 5.4 Operation (one request)

| State | What happens |
|---|---|
| `S_IDLE` | Accept and register the request |
| `S_ADDR` | Compute `idx`, `reject`, `sub`. Rejected: go to `S_FIN` |
| `S_READ` | RAM reads of the tick's total and its bitmap word |
| `S_RMW` | `LVL_ADD`: new total = old + shares, saturating at 2^32 − 1. `LVL_SUB`: new total = old − shares, or 0 with `underflow_count` + 1 if shares exceed it. Write the total. Write the bitmap word with the tick's bit = (new total ≠ 0). Set the summary bit = (the word ≠ 0) |
| `S_SRCH` | Find the word of the best price from the summary: highest set bit for the bid, lowest for the ask. No bit set means that side is empty |
| `S_RDW` | RAM read of that bitmap word |
| `S_BEST` | Find the tick in the word (highest bit for the bid, lowest for the ask) |
| `S_RDQ` | RAM read of that tick's total |
| `S_FIN` | Compare the new best with the stored one, store it, pulse `rsp_valid` with `rsp_bbo_changed` |

The search runs for the side that changed, and the other side keeps its stored best. The latency is constant: **16 cycles** from the accepted request to `rsp_valid` (5 when rejected), measured by the testbench. The reads and the sweep clearing of the bitmap are described in `rtl/price_levels.sv`.

## 6. `symbol_filter` and `order_book_tob`

### 6.0 `symbol_filter` (new)

Keeps the messages of the stocks on the watchlist and tells the controller which watchlist entry each one belongs to.

| Port | Dir | Meaning |
|---|---|---|
| `clk`, `rst` | in | Single clock, synchronous active-high reset |
| `s_msg`, `s_msg_valid`, `s_msg_ready` | in, in, out | The parser's output (`itch_msg_t`) |
| `m_msg`, `m_sym`, `m_msg_valid`, `m_msg_ready` | out, out, out, in | The message and its stock index (`SYM_W` bits) |
| `cfg_enable` | in | `N_SYMBOLS` bits: this watchlist entry is in use |
| `cfg_locate` | in | Packed array, `N_SYMBOLS` × 16 bits: the stock locate of each entry |
| `filtered_count` | out | 32-bit saturating: messages dropped because their stock locate is not on the watchlist |

Behaviour:

- Every enabled `cfg_locate` is compared with `s_msg.stock_locate` in parallel. On a match the message and the index of the matching entry go to an output register. If two enabled entries have the same locate, the lowest index wins.
- No match: the message is dropped and `filtered_count` goes up. Types S and R have no stock of their own in the watchlist, so they are dropped here too.
- One message per cycle when the output is free, one cycle of latency. The ready rule is the parser's: `s_msg_ready = !m_msg_valid || m_msg_ready`.
- The configuration is static: it is set before the first message and held. Stock locates are assigned per day, so a script reads them from the Stock Directory (`R`) messages of the replay file.

Tests: each entry matches, a locate not on the list, a disabled entry, a duplicate locate, back-pressure from the output, a random stream against a Python model, and the counter.

### 6.1 `order_book_tob` interface (new, the controller)

| Port | Dir | Meaning |
|---|---|---|
| `clk`, `rst` | in | Single clock, synchronous active-high reset |
| `s_msg`, `s_sym`, `s_msg_valid`, `s_msg_ready` | in, in, in, out | The filter's output: the message and its stock index |
| `cfg_base` | in | Packed array, `N_SYMBOLS` × 32 bits: the price of tick 0 of each entry |
| `m_bbo`, `m_bbo_valid`, `m_bbo_ready` | out, out, in | One `bbo_t` per change |
| counters | out | See section 6.3 |

The configuration is static, like the filter's. The controller contains one `order_table` and one `price_levels` and is the only block that talks to them.

### 6.2 Rules per message

The message arrives with its stock index `s_sym`, already matched by `symbol_filter`. Types S and R never reach the controller.

| Message | Steps |
|---|---|
| **A, F** | 1. `ORD_INSERT(ref, side, price, shares)`. On `rsp_overflow`: count and finish. On `rsp_dup`: `LVL_SUB` the old entry first. 2. `LVL_ADD`. If `rsp_rejected`: `ORD_DELETE(ref)` to undo the insert, count, finish |
| **D** | 1. `ORD_DELETE(ref)`. Not found: count `miss_count`, finish. 2. `LVL_SUB(rsp_side, rsp_price, rsp_shares)` |
| **E, C, X** | 1. `ORD_REDUCE(ref, shares)`. Not found: count `miss_count`, finish. 2. `LVL_SUB(rsp_side, rsp_price, rsp_shares - rsp_shares_new)`. For C the price is the order's own price from the table; the trade price in the message is not used |
| **U** | 1. `ORD_DELETE(old ref)`. Not found: count `miss_count`, finish (the new order's side is unknown, so it is not tracked). 2. `LVL_SUB(old side, old price, old shares)`. 3. `ORD_INSERT(new ref, old side, new price, new shares)`. On `rsp_overflow`: count and finish. 4. `LVL_ADD`. If rejected: `ORD_DELETE(new ref)`, count, finish |

After the last request of a message, if any `rsp_bbo_changed` was seen for `sym`, the controller emits `m_bbo` for that stock (its `stock_locate` is the one in the message). If `m_bbo_valid && !m_bbo_ready`, the controller does not accept the next message.

The undo on a rejected add keeps the table and the levels consistent: an order is in the table if and only if its shares are in a level. The exception is the price change inside a Replace, where a failed step 4 leaves the old order already removed; that is the exchange's replace being only partly followed, and it is counted.

### 6.3 Counters (32 bits, saturating)

| Counter | Counts |
|---|---|
| `filtered_count` | Messages for stocks not on the watchlist (counted in `symbol_filter`) |
| `miss_count` | D, E, C, X, U for an order reference that is not in the table |
| `table_full_count` | Orders dropped because both ways of their set were taken (`order_table.overflow_count`) |
| `outside_count` | Orders dropped because the price was outside the window |
| `subtick_count` | Orders merged into the tick below |
| `dup_count` | Inserts of a reference that already existed (expect 0) |
| `tbl_underflow_count` | Reduces larger than the shares of the order (expect 0) |
| `lvl_underflow_count` | Removals larger than the total of a tick (expect 0) |

Cycles per message with the output always ready, measured by `test_order_book.py`: A, D and E take 26 (F, C and X follow the same paths as A, E and D); U takes 51; a message for an order that is not in the table takes 8. At 156.25 MHz these are 166.4, 326.4 and 51.2 ns; timing is met at 6.4 ns (`results/vivado_fit.md`). The counts grew from 14, 27 and 3 when the paths were split into register stages to close timing.

These are the numbers that say how faithful the book is to the exchange's true book. The README reports them for the replay day.

## 7. Worked example

Watchlist entry 0: locate 1, base 99,600 ($9.96), tick 100. Messages for locate 1:

| # | Message | order_table | price_levels (bid side) | BBO out |
|---|---|---|---|---|
| 1 | A: ref 7001, buy 500 @ 100000 | insert 7001 | tick 4 (100000) += 500 | bid 100000 × 500, no ask |
| 2 | A: ref 7002, buy 300 @ 100000 | insert 7002 | tick 4 = 800 | bid 100000 × 800 |
| 3 | A: ref 7003, buy 200 @ 99900 | insert 7003 | tick 3 = 200 | unchanged, nothing emitted |
| 4 | E: ref 7002, 100 shares | reduce to 200 left | tick 4 = 700 | bid 100000 × 700 |
| 5 | D: ref 7001 | delete (returns buy, 100000, 500) | tick 4 = 200 | bid 100000 × 200 |
| 6 | X: ref 7002, 200 shares | reduce to 0, removed | tick 4 = 0, so the best moves to tick 3 | bid 99900 × 200 |
| 7 | A: ref 7004, sell 300 @ 100500 | insert 7004 | ask: offset 900, tick 9 | ask 100500 × 300 added |
| 8 | A: ref 7005, buy 50 @ 100050 | insert (exact price kept) | offset 450, tick 4, off-tick: merged into tick 4 (100000); `subtick_count` + 1 | bid 100000 × 50 |

This sequence should be the first directed test in both the RTL testbench and `golden_book.py`.

## 8. Contract for `model/golden_book.py`

The model is a pure function of the message list and the configuration. It must reproduce, exactly:

1. The watchlist match and the filtering of other stocks.
2. The `order_table` capacity: 2^`ORDER_SETS_LOG2` sets of `ORDER_WAYS` ways, the set index of section 4.1 (low bits, or the hash), and the overflow drop. A plain dictionary would not overflow, so the model needs the same structure.
3. The tick rule of section 5.2, the saturating add, the clamped subtract.
4. The per-message steps of section 6.2, including the undo paths.
5. The "emit only on change" rule, and the content of each emitted `bbo_t`.
6. All counters of section 6.3.

What this check shows and what it does not: the RTL testbench model and `golden_book.py` both follow the rules of this document, so agreement means the RTL does what the document says. It does not show that the rules reproduce a real book, because the fixed window, the sub-tick merge, the 2-way table and the untracked Replace for an unknown order are shared by both. That is measured separately: an unbounded reference book (a plain dictionary per side, no window, no table limit) is replayed on the same data, and the README reports how often the best bid or ask differs, with `outside_count`, `miss_count` and `table_full_count`.

It does not model cycle timing; `latency_report.py` takes that from the RTL run.

## 9. Resources *(estimates)*

| Item | Size | Notes |
|---|---|---|
| `order_table` | 16,384 entries × 117 bits ≈ 1.9 Mbit | 1 valid + 51 tag + 1 side + 32 price + 32 shares |
| `price_levels`, per stock at 1,024 ticks | ≈ 67.6 Kbit RAM + about 64 summary flip-flops + about 100 state flip-flops | quantity 65,536 bits plus bitmap 2,048 bits |
| 16 stocks | ≈ 1.1 Mbit | |
| Total at 16 stocks | ≈ 3.0 Mbit | The XC7K70T has about 4.9 Mbit of block RAM (to be confirmed against the Vivado report) |

32 stocks would use about 4.1 Mbit, which is tight. The synthesis sweep (8, 16, 24, 32 stocks, and a 256-tick window) is a result for the README.

## 10. Verification

- `order_table`: its own cocotb tests and random test against a Python model (exist).
- `price_levels`: directed tests (window edges, sub-tick, saturation, underflow, empty sides, two stocks interleaved), a random test against a Python reference, and mutation testing (break the RTL one way at a time; every break must fail a test).
- `order_book_tob`: the worked example above, random message streams against `golden_book.py`, output back-pressure, overflow and rejection paths, `N_SYMBOLS = 1` and 16.
- End to end: a trimmed real NASDAQ day against `golden_book.py`, zero mismatches.
- Formal: not planned for the book in v1 (see architecture.md section 7.1).

## 11. Known limitations (to state in the README)

1. **The window is fixed per stock.** A stock that trades outside its window loses orders from the book, counted in `outside_count`. A moving window, or a sparse structure for deep levels, is future work.
2. **`cfg_base` comes from outside.** The replay script chooses it from the data; a real system would take a reference price at the start of the day.
3. **Sub-tick orders are reported at the tick below.** The BBO price is therefore rounded down for those orders.
4. **A Replace for an unknown order is not tracked,** since its side is unknown.
5. **The table can overflow.** Orders lost this way are missing from the book; `table_full_count` says how many. With the default table (32,768 entries) the three stocks of section 4.1 lose 3 orders in a whole day; a busier watchlist needs a bigger table.
6. **One message at a time.** The book does not keep up with the line rate during bursts of watched-stock messages; the parser is back-pressured, and the replay measures how long that takes.
7. **Watched stocks only.** Messages for other stocks are counted and dropped.
