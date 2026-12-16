# ITCH 5.0 Field Map

Source: NASDAQ TotalView-ITCH 5.0 specification. Data types p.4, S p.4-5, R pp.5-8, A and F p.13, E p.14, C pp.14-15, X and D p.15, U p.16.
Status: every offset, size and length below was checked against the spec, field by field (2026-10-21).

## Conventions

- **Offsets and sizes in this document and in the spec are in bytes, not bits.** A size of 1 means 8 bits, and one ASCII character is one byte. See "Bytes versus bits" below.
- Offsets are in bytes from the start of the message. Byte 0 is the message type.
- Integers are big-endian (first byte is the most significant).
- Text fields are ASCII, left-justified, space padded on the right.
- Price: 4-byte integer with 4 implied decimal places (1234500 = 123.4500).
- Timestamp: 6 bytes, nanoseconds since midnight.
- Total length = last offset + last size. The spec does not list totals.
- On the AXI-Stream bus, byte k of the message is at `tdata[8*(k%8) +: 8]` in beat `k/8`.

### Bytes versus bits

Multiply a size in bytes by 8 for the width in RTL:

| Size (bytes) | Width (bits) | Used for |
|---|---|---|
| 1 | 8 | message type, side (`B` = `0x42`, `S` = `0x53`), flags |
| 2 | 16 | stock locate |
| 4 | 32 | shares, price |
| 6 | 48 | timestamp |
| 8 | 64 | order reference, stock symbol (8 ASCII characters) |

The side field is 8 bits on the wire. The RTL may reduce it to 1 bit internally (1 = buy) after decoding.

## Common header (all messages)

| Offset | Size | Field | Notes |
|---|---|---|---|
| 0 | 1 | message_type | ASCII letter |
| 1 | 2 | stock_locate | Per-stock id for the day |
| 3 | 2 | tracking_number | Ignored |
| 5 | 6 | timestamp | ns since midnight |

Header is 11 bytes. Message-specific fields start at offset 11.

## Messages the book uses (v1)

### A - Add Order, no attribution (36 bytes, 5 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 8 | order_ref | yes |
| 19 | 1 | side ('B' or 'S') | yes |
| 20 | 4 | shares | yes |
| 24 | 8 | stock | yes (for filter) |
| 32 | 4 | price | yes |

### F - Add Order, with attribution (40 bytes, 5 beats)

Same as A for offsets 11 to 35.

| Offset | Size | Field | Keep |
|---|---|---|---|
| 36 | 4 | attribution (MPID) | no |

### E - Order Executed (31 bytes, 4 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 8 | order_ref | yes |
| 19 | 4 | executed_shares | yes |
| 23 | 8 | match_number | no |

### C - Order Executed with Price (36 bytes, 5 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 8 | order_ref | yes |
| 19 | 4 | executed_shares | yes |
| 23 | 8 | match_number | no |
| 31 | 1 | printable | no |
| 32 | 4 | execution_price | no |

Book update uses the order's stored price, not execution_price.

### X - Order Cancel (23 bytes, 3 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 8 | order_ref | yes |
| 19 | 4 | cancelled_shares | yes |

### D - Order Delete (19 bytes, 3 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 8 | order_ref | yes |

### U - Order Replace (35 bytes, 5 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 8 | old_order_ref | yes |
| 19 | 8 | new_order_ref | yes |
| 27 | 4 | shares (new total) | yes |
| 31 | 4 | price (new) | yes |

Side is not in the message. Copy it from the old order.

## Messages parsed but not used by the book

### S - System Event (12 bytes, 2 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 1 | event_code | yes |

`stock_locate` in S is always 0. Event codes:

| Code | Meaning |
|---|---|
| O | Start of messages (first message of the day) |
| S | Start of system hours |
| Q | Start of market hours |
| M | End of market hours |
| E | End of system hours |
| C | End of messages (last message of the day) |

### R - Stock Directory (39 bytes, 5 beats)

| Offset | Size | Field | Keep |
|---|---|---|---|
| 11 | 8 | stock | yes |
| 19 | 1 | market_category | no |
| 20 | 1 | financial_status | no |
| 21 | 4 | round_lot_size | no |
| 25 | 1 | round_lots_only | no |
| 26 | 1 | issue_classification | no |
| 27 | 2 | issue_subtype | no |
| 29 | 1 | authenticity | no |
| 30 | 1 | short_sale_threshold | no |
| 31 | 1 | ipo_flag | no |
| 32 | 1 | luld_ref_price_tier | no |
| 33 | 1 | etp_flag | no |
| 34 | 4 | etp_leverage | no |
| 38 | 1 | inverse_indicator | no |

## Summary

| Type | Name | Length | Beats |
|---|---|---|---|
| S | System Event | 12 | 2 |
| R | Stock Directory | 39 | 5 |
| A | Add Order | 36 | 5 |
| F | Add Order (attrib.) | 40 | 5 |
| E | Order Executed | 31 | 4 |
| C | Order Executed (price) | 36 | 5 |
| X | Order Cancel | 23 | 3 |
| D | Order Delete | 19 | 3 |
| U | Order Replace | 35 | 5 |

## Unknown types and length checks

- **Unknown type:** any type not in the table above. The deframer outputs one ITCH message per AXI-Stream packet, so the parser skips the message by consuming beats up to `tlast`, and increments `unknown_count`.
- **Length check:** for a known type, the parser compares the expected length from the table with the actual byte count of the packet, `8 * (beats - 1) + popcount(tkeep on the last beat)`. On a mismatch it increments `len_err_count`.

## Where fields cross a beat boundary

| Field | Bytes | Beats |
|---|---|---|
| timestamp | 5-10 | 0 and 1 |
| order_ref (A, F, E, C, X, D, U) | 11-18 | 1 and 2 |
| U new_order_ref | 19-26 | 2 and 3 |
| R stock | 11-18 | 1 and 2 |
| E, C match_number | 23-30 | 2 and 3 |
| R round_lot_size | 21-24 | 2 and 3 |
| U price | 31-34 | 3 and 4 |

All other fields sit inside one beat.

## Verified against the spec

- [x] Every offset and size above, page by page
- [x] R message field list and total length (39 bytes)
- [x] S event code values
- [x] Side encoding in A and F (`B` buy, `S` sell)
