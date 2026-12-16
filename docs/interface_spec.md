# Interface specification

Status: implemented and tested. Sections 2 to 6 describe `itch_parser.sv`, the symbol filter, the order book and the deframer, and the types in `rtl/pkg/itch_pkg.sv`.

The Ethernet front end, `symbol_directory`, `cfg_regs`, `system_top` and the other new blocks are in [`design_frontend.md`](design_frontend.md). They are built around the blocks of this document and change none of its interfaces.

The source of truth for widths, types and message lengths is [`rtl/pkg/itch_pkg.sv`](../rtl/pkg/itch_pkg.sv). Byte offsets of every ITCH field are in [`itch_field_map.md`](itch_field_map.md). MoldUDP64 receive rules are in architecture.md section 3.1.

## 1. Conventions

| Item | Rule |
|---|---|
| Clock, reset | One `clk` (156.25 MHz target), synchronous active-high `rst`. Control registers reset; data registers need not |
| Byte order | ITCH and MoldUDP64 numbers are big-endian. Byte 0 of a message is in lane 0, `tdata[7:0]`, of its first beat |
| Bus | 64-bit data, 8-bit keep: `AXIS_DATA_W` = 64, `AXIS_KEEP_W` = 8 |
| Prices | 32-bit unsigned, price x 10,000 |
| Counters | 32 bits, saturating at `0xFFFFFFFF`, cleared by reset |

**Handshake rules** (every valid/ready link below; these are the AXI-Stream rules):

1. A transfer happens in a cycle where valid and ready are both 1.
2. Once valid is 1 and ready is 0, the sender keeps valid at 1 and holds the data (and `tkeep`, `tlast`) unchanged until the transfer.
3. valid must not depend on ready. ready may depend on valid.
4. `tlast` marks the last beat of a packet.

## 2. Deframer to parser: AXI-Stream, one ITCH message per packet

| Signal | Width | Direction (parser) | Rule |
|---|---|---|---|
| `s_axis_tdata` | 64 | in | Message bytes, byte 0 in lane 0 |
| `s_axis_tkeep` | 8 | in | All ones on every beat except the last. On the last beat the valid bytes are contiguous from lane 0 (`0x01`, `0x03`, `0x07`, ... `0xFF`), at least one |
| `s_axis_tvalid` | 1 | in | |
| `s_axis_tlast` | 1 | in | Last beat of the message |
| `s_axis_tready` | 1 | out | High when the output register is empty or being emptied this cycle |

One packet is exactly one ITCH message. The message length in bytes is `8 x (beats - 1) + popcount(tkeep on the last beat)`. `tdata`, `tkeep` and `tlast` are ignored while `tvalid` is low.

## 3. `itch_parser`

### 3.1 Ports

| Port | Dir | Width | Meaning |
|---|---|---|---|
| `clk`, `rst` | in | 1 | |
| `s_axis_*` | | | Section 2 |
| `m_msg` | out | 265 | Decoded message, type `itch_msg_t` (section 4) |
| `m_msg_valid` | out | 1 | `m_msg` holds a message |
| `m_msg_ready` | in | 1 | The downstream block takes `m_msg` this cycle |
| `unknown_count` | out | 32 | Messages dropped for an unsupported type |
| `len_err_count` | out | 32 | Messages dropped for a wrong length |

### 3.2 Behaviour

When the `tlast` beat is accepted, the parser looks at the type byte (byte 0) and the message length:

| Case | Condition | Result |
|---|---|---|
| Good | Type is S, R, A, F, E, C, X, D or U and the length equals the field-map length for that type | Decoded message goes to the output register. No counter changes |
| Unsupported type | Any other type byte, whatever the length | Dropped. `unknown_count` + 1 |
| Wrong length | Supported type, other length (shorter or longer, any number of beats) | Dropped. `len_err_count` + 1 |

Nothing is forwarded for a dropped message. A good message following a dropped one decodes normally. Expected lengths: S 12, R 39, A 36, F 40, E 31, C 36, X 23, D 19, U 35 bytes.

### 3.3 Timing and back-pressure

| Property | Value |
|---|---|
| Latency | `m_msg_valid` is 1 in the cycle after the `tlast` beat is accepted |
| Throughput | One beat per cycle, including back-to-back messages. With a downstream that is always ready, the input is never stalled |
| Back-pressure | While `m_msg_valid` is 1 and `m_msg_ready` is 0, `s_axis_tready` is 0. A message waiting at the output is never overwritten and never changes |
| Reset | Clears `m_msg_valid`, both counters, and any message half-collected |

This version stalls every beat while the output is blocked, although only the `tlast` beat needs the output register. A tighter ready condition is described in a comment in `itch_parser.sv`; it can be adopted later if measurements show it matters, without changing any port.

## 4. Parser to order book: `itch_msg_t`

Valid/ready link, rules in section 1. `itch_msg_t` is a packed struct, 265 bits, first field most significant:

| Field | Bits | Width | Source byte offsets |
|---|---|---|---|
| `msg_type` | [264:257] | 8 | 0 (ASCII letter) |
| `stock_locate` | [256:241] | 16 | 1-2 |
| `timestamp` | [240:193] | 48 | 5-10, ns since midnight |
| `order_ref` | [192:129] | 64 | 11-18 (for U: the original order) |
| `new_order_ref` | [128:65] | 64 | 19-26 (U only) |
| `side` | [64] | 1 | byte 19 (A, F): 1 for `B` (buy), 0 for `S` or any other byte |
| `shares` | [63:32] | 32 | see below |
| `price` | [31:0] | 32 | see below |

Fields a message does not carry are 0. The tracking number is dropped.

| Type | `order_ref` | `new_order_ref` | `side` | `shares` | `price` |
|---|---|---|---|---|---|
| A, F | order added | 0 | from byte 19 | 20-23 | 32-35 |
| E | order executed | 0 | 0 | executed shares, 19-22 | 0 |
| C | order executed | 0 | 0 | executed shares, 19-22 | 0 (the book uses the stored price) |
| X | order | 0 | 0 | cancelled shares, 19-22 | 0 |
| D | order | 0 | 0 | 0 | 0 |
| U | original order | new order | 0 (the book copies the side from the original) | new total, 27-30 | new price, 31-34 |
| S, R | 0 | 0 | 0 | 0 | 0 |

For S and R only `msg_type`, `stock_locate` and `timestamp` are set. The book ignores S and R.

The parser does not filter by stock: `stock_locate` is passed on. The `symbol_filter` between the parser and the book (section 5.1) keeps the watched stocks. The order book ignores E, C, X, D and U for an order reference it does not hold.

## 5. Order book (implemented: `rtl/order_book_tob.sv`)

| Port | Dir | Width | Meaning |
|---|---|---|---|
| `clk`, `rst` | in | 1 | |
| `s_msg`, `s_sym`, `s_msg_valid`, `s_msg_ready` | in, in, in, out | 265, `SYM_W`, 1, 1 | `itch_msg_t` link from section 4, plus the stock index from `symbol_filter` |
| `cfg_base` | in | `N_SYMBOLS` x 32 | Price of tick 0 of each watchlist entry. Static |
| `m_bbo`, `m_bbo_valid`, `m_bbo_ready` | out, out, in | 146, 1, 1 | `bbo_t`: `stock_locate` [145:130], `bid_px` [129:98], `bid_qty` [97:66], `ask_px` [65:34], `ask_qty` [33:2], `bid_valid` [1], `ask_valid` [0]. One transfer per change of a best bid or ask. Valid/ready rules of section 1: an output not yet taken is never overwritten |
| `miss_count`, `table_full_count`, `dup_count`, `tbl_underflow_count`, `outside_count`, `subtick_count`, `lvl_underflow_count` | out | 32 each | Meaning in `docs/design_order_book.md`, section 6.3 |

Rules per message, parameters and measured cycles: `docs/design_order_book.md`.

### 5.1 `symbol_filter` (implemented: `rtl/symbol_filter.sv`)

Ports in `docs/design_order_book.md`, section 6.0. It keeps messages whose stock locate is on the watchlist, gives the stock index, drops S and R, and counts the messages it drops in `filtered_count`.

### 5.2 `feed_handler_top` (implemented: `rtl/feed_handler_top.sv`)

`s_axis_*` (MoldUDP64 packets in), `cfg_enable`, `cfg_locate`, `cfg_base` (static), `m_bbo` with valid/ready, and the counters of every block, named with the prefixes `dfr_`, `par_`, `flt_` and `bk_`. Chain: deframer, parser, symbol filter, order book, joined by the valid/ready links above with no FIFO.

## 6. Deframer (architecture.md section 5.3)

| Port | Dir | Width | Meaning |
|---|---|---|---|
| `clk`, `rst` | in | 1 | |
| `s_axis_*` | in | 64 / 8 / 1 / 1 / 1 | One MoldUDP64 packet per AXI-Stream packet |
| `m_axis_*` | out | 64 / 8 / 1 / 1 / 1 | One ITCH message per packet, in the format of section 2 |
| `expected_seq` | out | 64 | Next expected sequence number |
| `gap_count`, `dup_count`, `err_count`, `session_err_count` | out | 32 | Receive rules in architecture.md section 3.1 |
