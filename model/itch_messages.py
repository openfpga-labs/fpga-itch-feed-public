"""ITCH 5.0 message model: builds wire bytes and decodes them.

Offsets and lengths come from docs/itch_field_map.md. Integers are big-endian.
This module is independent of the RTL. `decode` is the reference the parser
output is compared with; `encode` builds test messages from field values.
"""

# Expected message length in bytes, keyed by the type byte.
MSG_LEN = {
    ord("S"): 12,
    ord("R"): 39,
    ord("A"): 36,
    ord("F"): 40,
    ord("E"): 31,
    ord("C"): 36,
    ord("X"): 23,
    ord("D"): 19,
    ord("U"): 35,
}

TYPES = [chr(t) for t in MSG_LEN]

# itch_msg_t in rtl/pkg/itch_pkg.sv, most significant field first: (name, bits).
STRUCT_LAYOUT = [
    ("msg_type", 8),
    ("stock_locate", 16),
    ("timestamp", 48),
    ("order_ref", 64),
    ("new_order_ref", 64),
    ("side", 1),
    ("shares", 32),
    ("price", 32),
]
STRUCT_BITS = sum(w for _, w in STRUCT_LAYOUT)

FIELD_NAMES = [n for n, _ in STRUCT_LAYOUT]


def pack_struct(fields):
    """Pack a dict of itch_msg_t fields into one integer (first field is the MSB)."""
    value = 0
    for name, width in STRUCT_LAYOUT:
        v = fields.get(name, 0)
        assert 0 <= v < (1 << width), f"{name}={v} does not fit in {width} bits"
        value = (value << width) | v
    return value


def unpack_struct(value):
    """Split an itch_msg_t integer into a dict of fields."""
    fields = {}
    shift = STRUCT_BITS
    for name, width in STRUCT_LAYOUT:
        shift -= width
        fields[name] = (value >> shift) & ((1 << width) - 1)
    return fields


def _be(value, nbytes):
    return value.to_bytes(nbytes, "big")


def encode(t, f, pad=None):
    """Build the wire bytes of one message.

    t:   type letter, one of TYPES
    f:   dict of field values (stock_locate, timestamp, order_ref, new_order_ref,
         side as 'B'/'S', shares, price, event_code, stock)
    pad: optional callable n -> bytes for fields the parser does not use
         (tracking number, match number, attribution ...); zeros if None
    """
    pad = pad or (lambda n: bytes(n))
    msg = bytes([ord(t)])
    msg += _be(f.get("stock_locate", 0), 2)
    msg += pad(2)                                   # tracking number
    msg += _be(f.get("timestamp", 0), 6)
    stock = f.get("stock", b"AAPL    ")

    if t == "S":
        msg += bytes([ord(f.get("event_code", "O"))])
    elif t == "R":
        msg += stock + pad(39 - len(msg) - 8)
    elif t in "AF":
        msg += _be(f["order_ref"], 8)
        msg += bytes([ord(f["side"])])
        msg += _be(f["shares"], 4)
        msg += stock
        msg += _be(f["price"], 4)
        if t == "F":
            msg += pad(4)                           # attribution
    elif t == "E":
        msg += _be(f["order_ref"], 8) + _be(f["shares"], 4) + pad(8)
    elif t == "C":
        msg += _be(f["order_ref"], 8) + _be(f["shares"], 4) + pad(8)
        msg += b"Y" + _be(f.get("exec_price", 0), 4)
    elif t == "X":
        msg += _be(f["order_ref"], 8) + _be(f["shares"], 4)
    elif t == "D":
        msg += _be(f["order_ref"], 8)
    elif t == "U":
        msg += _be(f["order_ref"], 8) + _be(f["new_order_ref"], 8)
        msg += _be(f["shares"], 4) + _be(f["price"], 4)
    else:
        raise ValueError(f"unknown type {t!r}")

    assert len(msg) == MSG_LEN[ord(t)], (t, len(msg))
    return msg


def _u(data, offset, size):
    return int.from_bytes(data[offset:offset + size], "big")


def decode(data):
    """Reference decode of one message (the parser's expected behaviour).

    Returns (status, fields):
      ("ok", dict of itch_msg_t fields)  known type, correct length
      ("unknown", None)                  type not in MSG_LEN
      ("len_err", None)                  known type, wrong length
    Fields a message does not carry are 0. `side` is 1 for 'B', else 0.
    """
    t = data[0]
    if t not in MSG_LEN:
        return "unknown", None
    if len(data) != MSG_LEN[t]:
        return "len_err", None

    f = {name: 0 for name in FIELD_NAMES}
    f["msg_type"] = t
    f["stock_locate"] = _u(data, 1, 2)
    f["timestamp"] = _u(data, 5, 6)

    letter = chr(t)
    if letter in "AF":
        f["order_ref"] = _u(data, 11, 8)
        f["side"] = 1 if data[19] == ord("B") else 0
        f["shares"] = _u(data, 20, 4)
        f["price"] = _u(data, 32, 4)
    elif letter in "ECX":
        f["order_ref"] = _u(data, 11, 8)
        f["shares"] = _u(data, 19, 4)
    elif letter == "D":
        f["order_ref"] = _u(data, 11, 8)
    elif letter == "U":
        f["order_ref"] = _u(data, 11, 8)
        f["new_order_ref"] = _u(data, 19, 8)
        f["shares"] = _u(data, 27, 4)
        f["price"] = _u(data, 31, 4)
    return "ok", f


def random_message(rng, t=None):
    """Random valid message. Returns (type letter, wire bytes)."""
    t = t or rng.choice(TYPES)
    f = {
        "stock_locate": rng.getrandbits(16),
        "timestamp": rng.getrandbits(48),
        "order_ref": rng.getrandbits(64),
        "new_order_ref": rng.getrandbits(64),
        "side": rng.choice("BS"),
        "shares": rng.getrandbits(32),
        "price": rng.getrandbits(32),
        "exec_price": rng.getrandbits(32),
        "event_code": rng.choice("OSQMEC"),
        "stock": bytes(rng.choice(b"ABCDEFGHIJ") for _ in range(4)) + b"    ",
    }
    return t, encode(t, f, pad=lambda n: bytes(rng.getrandbits(8) for _ in range(n)))
