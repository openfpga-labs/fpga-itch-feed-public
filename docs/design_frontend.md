# Front end, profiles and system top: design

Status: implemented and tested (see `make test`). The ports and rules below are what the RTL implements.

Scope: the Ethernet front end, the stock directory, the day clear, the register bus and the system top, and how they attach to the existing blocks. **Rule of this document: an existing RTL block is edited only when leaving it alone would cost speed, correctness or a feature.** Otherwise the new feature is a new block wired around the blocks that already pass their tests. Any edit that is needed is switched by a parameter whose default is today's behaviour, so the existing tests pass unchanged. Conventions (clock, reset, AXI-Stream rules, byte order, 32-bit saturating counters) are those of `interface_spec.md` section 1 and are not repeated.

## 1. The system

```
 Ethernet frames (no FCS)
        │ s_axis_*
        ▼
 [eth_ip_udp_rx] ─▶ [moldudp64_deframer] ─▶ [itch_parser] ─▶ [symbol_filter | symbol_lookup] ─▶ [order_book_tob] ─▶ [bbo_udp_tx] ─▶ Ethernet frames
        ▲                   │ read-only tap                          ▲                               ▲  ▲               m_axis_*
        │                   ▼                                        │ watchlist                     │  └ book reset
   MAC / IP / port    [deframer_tap] ─▶ [symbol_directory] ──────────┘                               │
        ▲                   └────────▶ [day_clear] ─────────────────────────────────────────────────┘
        └────────────────── [cfg_regs] ◀── cfg bus ─── base prices and addresses ─────────────────────┘
```

`system_top` joins them. It instantiates the deframer, parser, filter and book directly (not `feed_handler_top`, which stays as it is for the block tests), so that the book can have its own reset (section 6.3).

New blocks: `eth_ip_udp_rx`, `bbo_udp_tx`, `deframer_tap`, `symbol_directory`, `day_clear`, `symbol_lookup`, `cfg_regs`, `system_top`. **Existing blocks changed: none planned; one possible, see the base price row of section 3.**

## 2. Profiles

One codebase, two parameter sets (architecture.md section 4.1). A profile file in `config/` sets the parameters and the make variables for tests and synthesis.

| Parameter | Fit (`config/fit.mk`) | Full (`config/full.mk`) |
|---|---|---|
| Purpose | Vivado timing and utilisation on XC7A100T-1 | Whole-market replay in simulation |
| `N_SYMBOLS` (book entries) | 4 | 9,216 (the 30 Jul 2019 file has 8,841 stocks with orders) |
| Filter block | `symbol_filter` (parallel compare of `cfg_locate`) | `symbol_lookup` (RAM indexed by stock locate) |
| `cfg_base` | one price per watch entry, from `cfg_regs` | same vector (the full profile is simulation only, so its width does not matter) |
| Watchlist source | tickers in `cfg_regs`, resolved by `symbol_directory` | every stock (`watch_all` = 1) |
| `ORDER_SETS_LOG2` x `ORDER_WAYS` | 11 x 16 | 18 x 16 |
| `PRICE_WINDOW_LOG2` | 10 | 10 |
| Verified by | RTL replay of SPY, AMD and ZION, whole day | RTL replay of every stock, whole day |

`system_top` picks the filter block with a generate on the profile parameter; the two blocks have the same message-side ports.

Size of the full profile, which is why it is simulation only:

| State | Size |
|---|---|
| Order table, 2^18 x 16 entries x 112 bits (tag is 46 bits at 18 set bits) | about 470 Mbit |
| Price levels, 9,216 stocks x 67.6 Kbit (`design_order_book.md` 5.3) | about 623 Mbit |
| Base price RAMs (65,536 x 32 by locate, 9,216 x 32 by index), lookup RAM (65,536 x 15) | about 4 Mbit |
| Total | about 1.1 Gbit, about 137 MB of simulator memory |

The whole-market peak is 1,964,977 live orders (`results/market_accuracy.md`), under half of the 4.19M entries, and the full day drops 142 orders for a full set in 282 million messages. The table size stays at 2^18 x 16.

**Accuracy of the full profile (measured).** The model of the design, with a 1,024-tick window of $0.01, gives the same best bid and ask as an exact book on 98.97% of 276.8M book messages (`results/market_accuracy.md`). The 1.03% comes from the price window (placeholder quotes at $0.00 and $199,999.99, and a few stocks with a real range wider than the window) and from sub-penny stocks merged by the $0.01 tick, not from the table. v1 keeps the window and the tick as they are and quotes 98.97% with these causes; a window that follows the price, or a finer tick for cheap stocks, changes the book and is a v2 item.

## 3. Existing blocks: what is left alone, and where that is a trade

Four needs would normally mean editing a block that already passes its tests. Each is checked against three costs: speed, correctness, lost features.

| Need | Left alone? | Why |
|---|---|---|
| Ticker for the directory | Yes | A tap loses nothing and risks nothing in the parser |
| Filter at 9,216 stocks | Yes | A separate block is faster in simulation than a 9,216-way compare, and `symbol_filter` keeps its tests |
| New-day clear | Yes, with a trade | Exact message order across a day boundary is not kept (limit 1 below). An exact clear needs edits to the parser, filter and book, new formal proof runs for the parser and new tests, for a feature that a one-day run never uses |
| Base prices at 9,216 stocks | Yes | One vector port from `cfg_regs` to the book (295,000 bits in the full profile). It simulates fast enough because `cfg_regs` writes the table by index instead of copying it every cycle |

The four needs and how the new blocks meet them:

| Need | How it is met | Existing block left alone |
|---|---|---|
| The directory needs the ticker of each Stock Directory (R) message | `deframer_tap` reads the deframer output without touching it (6.1) | `itch_parser`, `itch_msg_t` |
| Clear the book at the start of a new day (System Event `O`) | `day_clear` sees the event on the tap and resets the book, which already sweeps its RAMs after reset (6.3) | `itch_parser`, `symbol_filter`, `order_book_tob`, `order_table`, `price_levels` |
| A filter that works at 9,216 stocks | `symbol_lookup` replaces `symbol_filter` in the full profile (6.4) | `symbol_filter` and its tests |
| Base prices for 9,216 stocks | The existing `cfg_base` vector is driven from an array in `cfg_regs`; its simulation speed is checked first, see below | `order_book_tob` (unless the check fails) |

Limits that follow from this, to state in the README:

1. **The clear is not in message order.** `day_clear` acts when the event leaves the deframer; up to about three earlier messages can still be inside the parser, filter and book and are applied after the clear. In a real feed the start of messages follows hours of silence, so nothing is in flight. A test that joins two days back to back leaves a gap of at least 20 cycles before the event.
2. **The clear keeps the counters.** The book and the lookup have two inputs: `rst` (everything, counters included) and `clear` (tables and pipeline only), so `miss`, `table_full`, `filtered` and the rest count across a day boundary and the System Event `O` that causes the clear is itself counted by the filter.
3. **`feed_handler_top` is not used by `system_top`.** The five-block chain is wired a second time. `feed_handler_top` and its tests are unchanged.

Verilator builds the book with `N_SYMBOLS` = 9,216 and the 295,000-bit `cfg_base` port. The whole-day full-profile replay runs in about 35 minutes (`results/system_replay.md`).

## 4. `eth_ip_udp_rx`

Takes Ethernet frames, checks the headers, and hands the UDP payload (one MoldUDP64 packet) to the deframer as an AXI-Stream packet with byte 0 in lane 0.

### 4.1 Frame format accepted

| Bytes | Field | Rule |
|---|---|---|
| 0-5 | destination MAC | equals `cfg_mac`, else drop (`mac_drop_count`) |
| 12-13 | EtherType | `0x0800`, else drop (`type_drop_count`). No VLAN tags in v1 |
| 14 | version / IHL | `0x45` (IPv4, no options), else drop (`ip_drop_count`) |
| 16-17 | IP total length | at least 28, else drop (`len_drop_count`). Whether the frame really holds that many bytes is only known at its last beat; see 4.2 (`trunc_count`) |
| 20-21 | flags / fragment offset | more-fragments = 0 and offset = 0, else drop (`frag_drop_count`) |
| 23 | protocol | 17 (UDP), else drop (`proto_drop_count`) |
| 24-25 | IP header checksum | the ones'-complement sum of the ten header words is `0xFFFF`, else drop (`csum_drop_count`) |
| 30-33 | destination IP | equals `cfg_dst_ip`, else drop (`ip_drop_count`) |
| 36-37 | UDP destination port | equals `cfg_udp_port`, else drop (`port_drop_count`) |
| 38-39 | UDP length | at least 8 and equal to IP total length minus 20, else drop (`len_drop_count`) |
| 40-41 | UDP checksum | **not checked** (see 4.3) |
| 42 onward | payload | `UDP length - 8` bytes |

Bytes of the frame beyond the IP total length (Ethernet padding) are discarded. The frame has no FCS: the MAC (or the test driver) removes it, and it signals bad frames by not delivering them.

### 4.2 Behaviour

- The header is 42 bytes, so the payload starts in beat 5, lane 2. All header checks are decided when beat 5 arrives. If they pass, the block starts `byte_realign` with `cfg_offset` = 2 and `cfg_len` = UDP length - 8, and forwards beat 5 onward. Beats 0 to 4 never reach the realigner. This is cut-through: the payload is not buffered.
- If a check fails, the rest of the frame is dropped and its cause counter goes up. If several checks fail, the first in the table order is counted.
- A frame that ends before the payload is as long as the UDP length says is forwarded as far as it goes and `trunc_count` goes up; the deframer rejects the short MoldUDP64 packet with its own `err_count`.
- A frame shorter than 42 bytes: dropped, `trunc_count` + 1.
- Latency: 6 cycles to the decision plus the realigner's cycle; throughput one beat per cycle.

### 4.3 Limit to state in the README

The UDP checksum is not verified. It covers the payload, which cut-through forwards before the end of the frame; checking it would need a buffer for a whole frame. The IP header checksum is checked. A corrupt payload is caught by the Ethernet FCS in the MAC (v2) and, in v1, by the deframer's length and sequence rules only.

### 4.4 Ports

| Port | Dir | Width | Meaning |
|---|---|---|---|
| `clk`, `rst` | in | 1 | |
| `s_axis_*` | in | 64 / 8 / 1 / 1 / 1 | One Ethernet frame (no FCS) per packet |
| `m_axis_*` | out | 64 / 8 / 1 / 1 / 1 | One MoldUDP64 packet per packet |
| `cfg_mac` | in | 48 | Destination MAC to accept |
| `cfg_dst_ip` | in | 32 | Destination IP to accept |
| `cfg_udp_port` | in | 16 | UDP destination port to accept |
| counters | out | 32 each | `mac_drop`, `type_drop`, `ip_drop`, `len_drop`, `frag_drop`, `proto_drop`, `csum_drop`, `port_drop`, `trunc`, and `frames_ok` |

Tests: a good frame; each drop cause on its own; padding; a frame cut short at each header byte; back-to-back frames; back-pressure from the deframer; random frames from `model/frames.py` against its model of the same rules.

## 5. `bbo_udp_tx`

Turns each `bbo_t` into one Ethernet / IPv4 / UDP frame.

### 5.1 Frame

Fixed 66 bytes, 9 beats (the last has `tkeep` = `0x03`). No VLAN, no FCS, no padding (the frame is over 60 bytes).

| Bytes | Field | Value |
|---|---|---|
| 0-5 | destination MAC | `cfg_out_dst_mac` |
| 6-11 | source MAC | `cfg_out_src_mac` |
| 12-13 | EtherType | `0x0800` |
| 14 | version / IHL | `0x45` |
| 15 | DSCP / ECN | 0 |
| 16-17 | total length | 52 |
| 18-19 | identification | 0 |
| 20-21 | flags / fragment | `0x4000` (don't fragment) |
| 22 | TTL | 64 |
| 23 | protocol | 17 |
| 24-25 | header checksum | computed from the other header fields (they are static while `cfg` is stable) |
| 26-29 | source IP | `cfg_out_src_ip` |
| 30-33 | destination IP | `cfg_out_dst_ip` |
| 34-35 | UDP source port | `cfg_out_port` |
| 36-37 | UDP destination port | `cfg_out_port` |
| 38-39 | UDP length | 32 |
| 40-41 | UDP checksum | 0 (none, legal for IPv4) |
| 42-65 | payload | section 5.2 |

### 5.2 Payload (24 bytes, big-endian)

| Bytes | Field |
|---|---|
| 0-3 | output sequence number, starts at 0, +1 per frame, wraps |
| 4 | flags: bit 0 `bid_valid`, bit 1 `ask_valid`, other bits 0 |
| 5 | 0 |
| 6-7 | `stock_locate` |
| 8-11 | `bid_px` (0 if the bid is not valid) |
| 12-15 | `bid_qty` (0 if the bid is not valid) |
| 16-19 | `ask_px` (0 if the ask is not valid) |
| 20-23 | `ask_qty` (0 if the ask is not valid) |

The book does not clear the price and quantity of a side that has become empty; only the valid bit says whether to trust them. The transmitter sends 0 for both fields of a side that is not valid, so a frame never carries a stale number and the monitor can compare frames byte for byte with the model.

### 5.3 Behaviour

`s_bbo_ready` is low while a frame is being sent. One frame takes 9 cycles, the book needs 26 per message that changes the book (8 for a message of an unknown order), so the transmitter does not limit the pipeline. Latency: the first beat is valid the cycle after the `bbo_t` is accepted. Counter: `frames_sent`.

Tests: field-by-field check of a frame; the IP header checksum for several configurations; back-pressure; a stream of random `bbo_t` decoded back by a monitor and compared with the model.

## 6. Small new blocks

### 6.1 `deframer_tap`

Reads the deframer's output stream without affecting it: it only looks at `tdata`, `tkeep`, `tlast` in cycles where `tvalid` and `tready` are both 1. It has no `ready` output and never back-pressures.

| Port | Dir | Meaning |
|---|---|---|
| `clk`, `rst` | in | |
| `t_axis_tdata`, `t_axis_tkeep`, `t_axis_tvalid`, `t_axis_tready`, `t_axis_tlast` | in | The deframer's `m_axis_*`, connected in parallel with the parser |
| `ev_valid` | out | One-cycle pulse, the cycle after the last beat of a message was transferred |
| `ev_type` | out | 8 bits, message type (byte 0) |
| `ev_locate` | out | 16 bits, stock locate (bytes 1-2) |
| `ev_ticker` | out | 64 bits, bytes 11-18 (an R message: the stock name, ASCII, space padded) |
| `ev_code` | out | 8 bits, byte 11 (an S message: the event code) |

The fields come from fixed places: byte 0 and 1-2 are in beat 0; byte 11 is beat 1, lane 3; bytes 11-15 are beat 1 lanes 3-7 and bytes 16-18 are beat 2 lanes 0-2. `ev_ticker` and `ev_code` are meaningful only for R and S. Tests: each message type of the field map, a message cut short, back-to-back messages, and `ev_*` stable for the whole pulse.

### 6.2 `symbol_directory`

Fills the filter from Stock Directory (R) messages, using `ev_*` of the tap.

| Port | Dir | Meaning |
|---|---|---|
| `ev_*` | in | From `deframer_tap` |
| `clear` | in | From `day_clear`: forget all entries (the watch list in `cfg_regs` stays) |
| `cfg_watch_all` | in | 1 = full profile |
| `cfg_watch_ticker`, `cfg_watch_valid` | in | `N_WATCH` x 64 bits and `N_WATCH` bits (fit profile), from `cfg_regs` |
| `cfg_enable`, `cfg_locate` | out | `N_SYMBOLS` bits and `N_SYMBOLS` x 16: the existing inputs of `symbol_filter` (fit profile) |
| `lut_wr_valid`, `lut_wr_locate`, `lut_wr_idx` | out | Write port of `symbol_lookup` (full profile) |
| `base_rd_locate`, `base_rd_px` | out, in | Read of the base price by locate in `cfg_regs`, answered one cycle later (full profile) |
| `base_wr_valid`, `base_wr_idx`, `base_wr_px` | out | Writes `cfg_base[idx]` in `cfg_regs` (full profile) |
| `dir_full_count`, `dir_dup_count`, `dir_missing_count` | out | 32-bit saturating counters |

- **Fit** (`cfg_watch_all` = 0): on an R message whose ticker equals watch entry `i`, set `locate[i]` and `enable[i]`. A ticker that never appears leaves its entry disabled; when the tap sees the first Add (A or F) message, `dir_missing_count` is set to the number of watch entries still disabled.
- **Full** (`cfg_watch_all` = 1): every R message gets the next free index `k` (a counter). The directory writes `lut_wr_*` with the locate and `k`, reads the base price of that locate and writes it to `cfg_base[k]`. When the counter reaches `N_SYMBOLS`, the stock is not added and `dir_full_count` goes up.
- A second R message for a locate already seen keeps its first entry and counts in `dir_dup_count`.
- The lookup RAM is not swept at a clear: every stock that has messages in a day has its R message the same day, which overwrites its entry.

Tests: R messages in each mode; a ticker missing; a duplicate locate; more R messages than `N_SYMBOLS`; an R message in the middle of a stream; a clear and a refill.

### 6.3 `day_clear`

| Port | Dir | Meaning |
|---|---|---|
| `clk`, `rst` | in | |
| `ev_*` | in | From `deframer_tap` |
| `day_rst` | out | `rst` or the clear: connected to the `clear` input of `order_book_tob`, `symbol_lookup` and `symbol_directory`; the counters of the book and the lookup are reset by `rst` only |
| `clear_count` | out | 32-bit saturating: clears done |

On an S message with event code `O` (start of messages), `day_rst` is high for 2 cycles. `order_book_tob` then does what it does after any reset, except that its counters keep their values: `order_table` and `price_levels` sweep their RAMs (2,048 cycles for the fit profile; about 1,048,576 for the full one, set by `price_levels`, which clears 2 x 16,384 x 32 words, while the order table needs 262,144) and the book is not ready until they finish. Other event codes (`S`, `Q`, `M`, `E`, `C`) do nothing. The limits of section 3 apply.

Tests: each event code; a book with live orders cleared and then shown empty by a lookup; a message that arrives during the sweep waits and is applied after it; the 20-cycle gap rule.

### 6.4 `symbol_lookup`

Same job as `symbol_filter`, for the full profile: a RAM indexed by the stock locate instead of one comparator per entry.

| Port | Dir | Meaning |
|---|---|---|
| `clk`, `rst` | in | |
| `s_msg`, `s_msg_valid`, `s_msg_ready` | in, in, out | Same as `symbol_filter` |
| `m_msg`, `m_sym`, `m_msg_valid`, `m_msg_ready` | out, out, out, in | Same as `symbol_filter` |
| `lut_wr_valid`, `lut_wr_locate`, `lut_wr_idx` | in | Write port, from `symbol_directory` |
| `filtered_count` | out | Messages dropped (stock not in the table, or S / R) |

The RAM has 65,536 entries of valid + `SYM_W` bits, read at `s_msg.stock_locate`. Latency is 2 cycles where `symbol_filter` has 1. S and R are dropped and counted, as in `symbol_filter`. A write that arrives in the same cycle as a read of the same locate is seen by the read of the following message.

Tests: the existing `symbol_filter` tests, run against this block through the same driver (each entry matches, an unlisted locate, back-pressure, a random stream against the model, the counter), plus writes during traffic.

## 7. `cfg_regs`

A simple register bus for everything that is static at run time, and the counter readout.

### 7.1 Bus

| Port | Dir | Width | Meaning |
|---|---|---|---|
| `cfg_wr_valid` | in | 1 | Write in this cycle (always accepted) |
| `cfg_wr_addr`, `cfg_wr_data` | in | 20 / 32 | |
| `cfg_rd_valid`, `cfg_rd_addr` | in | 1 / 20 | Read request |
| `cfg_rd_data`, `cfg_rd_data_valid` | out | 32 / 1 | Data one cycle after the request |

It also holds the array `cfg_base[N_SYMBOLS]` that drives the book's `cfg_base` vector, and has the read port `base_rd_*` and write port `base_wr_*` used by `symbol_directory`.

### 7.2 Address map (word addresses, byte address = 4 x word)

| Words | Contents | Access |
|---|---|---|
| `0x00000` | control: bit 0 `watch_all`, bit 1 `enable` (data path is held while 0) | rw |
| `0x00001` - `0x00002` | `cfg_mac` high 16 / low 32 | rw |
| `0x00003`, `0x00004` | `cfg_dst_ip`, `cfg_udp_port` | rw |
| `0x00005` - `0x00006` | `cfg_out_src_mac` high 16 / low 32 | rw |
| `0x00007` - `0x00008` | `cfg_out_dst_mac` high 16 / low 32 | rw |
| `0x00009` - `0x0000A` | `cfg_out_src_ip`, `cfg_out_dst_ip` | rw |
| `0x0000B` | `cfg_out_port` | rw |
| `0x00100` + 3 x i | watch entry `i` (fit): ticker high 32, ticker low 32, base price (written to `cfg_base[i]`) | rw |
| `0x00400` + k | counter `k`, section 7.3 | read only |
| `0x10000` + locate | base price of the stock with this locate (full); the directory copies it to `cfg_base[k]` | rw |

### 7.3 Counters

Read-only, in this order from `0x00400`: `eth_ip_udp_rx` counters (section 4.4), `bbo_udp_tx.frames_sent`, deframer counters (`gap`, `dup`, `err`, `session_err`), parser (`unknown`, `len_err`), `filtered`, the seven book counters of `design_order_book.md` 6.3, `dir_full`, `dir_dup`, `dir_missing`, `clear_count`. The numbers are fixed in `config/counters.txt`, which `system_top`, the monitor and the README table all read, so nobody types an index twice.

### 7.4 Ports (as implemented in `rtl/cfg_regs.sv`)

`system_top` connects `cfg_regs` to the rest of the design through these ports. Parameters: `N_SYMBOLS` (book entries), `N_WATCH` (watch entries of the fit profile), `N_COUNTERS` (29), `LOCATE_BASE` (1: the base price RAM by locate exists, full profile; 0: no RAM, fit profile).

| Port | Dir | Width | Meaning |
|---|---|---|---|
| `clk`, `rst` | in | 1 | |
| `cfg_wr_valid`, `cfg_wr_addr`, `cfg_wr_data` | in | 1 / 20 / 32 | Write bus, section 7.1 |
| `cfg_rd_valid`, `cfg_rd_addr` | in | 1 / 20 | Read request |
| `cfg_rd_data`, `cfg_rd_data_valid` | out | 32 / 1 | Read data, one cycle after the request |
| `cfg_dp_enable` | out | 1 | Control bit 1. Low: `system_top` holds the data path |
| `cfg_watch_all` | out | 1 | Control bit 0 |
| `cfg_mac`, `cfg_dst_ip`, `cfg_udp_port` | out | 48 / 32 / 16 | To `eth_ip_udp_rx` |
| `cfg_out_src_mac`, `cfg_out_dst_mac`, `cfg_out_src_ip`, `cfg_out_dst_ip`, `cfg_out_port` | out | 48 / 48 / 32 / 32 / 16 | To `bbo_udp_tx` |
| `cfg_base` | out | `N_SYMBOLS` x 32 | Price of tick 0 of each book entry, to `order_book_tob` |
| `cfg_watch_ticker`, `cfg_watch_valid` | out | `N_WATCH` x 64 / `N_WATCH` | Watch entries (fit profile), to `symbol_directory` |
| `base_rd_locate` | in | `LOCATE_W` (16) | Stock locate whose base price `symbol_directory` wants (full profile) |
| `base_rd_px` | out | 32 | That base price, one cycle after `base_rd_locate` |
| `base_wr_valid`, `base_wr_idx`, `base_wr_px` | in | 1 / `SYM_W` / 32 | `symbol_directory` writes `cfg_base[idx]` |
| `counters` | in | `N_COUNTERS` x 32 | Every counter of the design, in the order of 7.5; counter `k` reads at word `0x00400` + k |

In the fit profile a bus write to watch entry `i` (word `0x00100` + 3 x i + 2) also sets `cfg_base[i]`. In the full profile only `base_wr_*` writes `cfg_base`.

### 7.5 Counter order (`config/counters.txt` is the single source; this table must match it)

| k | Counter | k | Counter |
|---|---|---|---|
| 0 | `eth.mac_drop` | 15 | `par.unknown` |
| 1 | `eth.type_drop` | 16 | `par.len_err` |
| 2 | `eth.ip_drop` | 17 | `flt.filtered` |
| 3 | `eth.len_drop` | 18 | `bk.miss` |
| 4 | `eth.frag_drop` | 19 | `bk.table_full` |
| 5 | `eth.proto_drop` | 20 | `bk.outside` |
| 6 | `eth.csum_drop` | 21 | `bk.subtick` |
| 7 | `eth.port_drop` | 22 | `bk.dup` |
| 8 | `eth.trunc` | 23 | `bk.tbl_underflow` |
| 9 | `eth.frames_ok` | 24 | `bk.lvl_underflow` |
| 10 | `tx.frames_sent` | 25 | `dir.full` |
| 11 | `dfr.gap` | 26 | `dir.dup` |
| 12 | `dfr.dup` | 27 | `dir.missing` |
| 13 | `dfr.err` | 28 | `day.clear_count` |
| 14 | `dfr.session_err` | | |

Tests: write and read back every register; a counter read while it counts; an address outside the map reads 0; a watch entry and a base price reaching the book.

## 8. `system_top`

Ports: `s_axis_*` (frames in), `m_axis_*` (frames out), the cfg bus. It contains the new blocks and, directly, the deframer, parser, filter (or lookup) and book. Resets: all blocks use `rst`, except that the book, the directory and the lookup also take `day_rst` (`rst` or the clear) as `clear`, which empties their tables but not their counters.

Reset, then start-up: each RAM sweeps (2,048 cycles for the fit profile; about 1,048,576 for the full one, set by `price_levels`, which clears 2 x 16,384 x 32 words, while the order table needs 262,144); `s_axis_tready` is low until all sweeps are done and `enable` is 1.

Tests (system, Python): a day slice as frames, each fault of `model/frames.py` (wrong MAC, port, checksum, length, loss, duplicate), back-pressure on the output, a System Event `O` in the middle of the stream that clears the book (with the gap of section 3), both profiles. The whole-market run uses the fast driver (no cocotb) and the same checks.
