"""Plain-Python tests of model/itch_reader.py and model/golden_book.py (run with `make pytest`).

The golden model is checked against the worked example of docs/design_order_book.md section 7
and, on random streams, against the book model of tb/test_order_book.py. The two were written
separately from the same document, so agreement is a real cross-check of the rules.
"""
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tb")]

import pytest

from model.golden_book import GoldenFeed
from model.itch_messages import encode
from model.itch_reader import (read_messages, stock_directory, suggest_base, trim,
                               write_messages)
from test_order_book import BookModel
from test_price_levels import BUY, EMPTY, N_SYMBOLS, SELL, TICK, WINDOW, WINDOW_LOG2, base_of, px

LOCATE0 = 100


# ----------------------------------------------------------------------------- reader
def sample_messages():
    return [
        encode("R", dict(stock_locate=7, stock=b"AAPL    ")),
        encode("R", dict(stock_locate=9, stock=b"MSFT    ")),
        encode("A", dict(stock_locate=7, order_ref=1, side="B", shares=10, price=1000000)),
        encode("A", dict(stock_locate=9, order_ref=2, side="S", shares=20, price=2000000)),
        encode("S", dict(stock_locate=0)),
        encode("D", dict(stock_locate=7, order_ref=1)),
    ]


@pytest.mark.parametrize("name", ["a.itch", "a.itch.gz"])
def test_reader_round_trip(tmp_path, name):
    msgs = sample_messages()
    p = tmp_path / name
    write_messages(p, msgs)
    assert list(read_messages(p)) == msgs
    assert list(read_messages(p, limit=2)) == msgs[:2]


def test_reader_truncated_file(tmp_path):
    p = tmp_path / "t.itch"
    write_messages(p, sample_messages())
    p.write_bytes(p.read_bytes()[:-3])
    # a file cut inside its last message ends at the last complete message
    assert list(read_messages(p)) == sample_messages()[:-1]


def test_stock_directory_and_trim(tmp_path):
    p = tmp_path / "a.itch"
    write_messages(p, sample_messages())
    assert stock_directory(read_messages(p)) == {"AAPL": 7, "MSFT": 9}
    out = tmp_path / "slice.itch"
    assert trim(p, out, locates=[7]) == 3                # R, A, D of stock 7; S is dropped
    assert all(m[1:3] == (7).to_bytes(2, "big") for m in read_messages(out))
    assert trim(p, out, locates=[7, 9], max_messages=2) == 2


def test_suggest_base():
    assert suggest_base([]) == 0
    b = suggest_base([1000000] * 5, window_ticks=1024, tick=100)
    assert b % 100 == 0 and b < 1000000 < b + 1024 * 100
    assert suggest_base([100], window_ticks=1024, tick=100) == 0      # never below zero


# ------------------------------------------------------------------------ golden model
def wire(t, locate, **f):
    side = f.pop("side", BUY)
    return encode(t, dict(f, stock_locate=locate, side="B" if side == BUY else "S"))


def test_worked_example():
    feed = GoldenFeed([(1, 99_600)], sets_log2=13, window_log2=10, tick=100)
    out = [
        feed.process_bytes(wire("A", 1, order_ref=7001, side=BUY, price=100000, shares=500)),
        feed.process_bytes(wire("A", 1, order_ref=7002, side=BUY, price=100000, shares=300)),
        feed.process_bytes(wire("A", 1, order_ref=7003, side=BUY, price=99900, shares=200)),
        feed.process_bytes(wire("E", 1, order_ref=7002, shares=100)),
        feed.process_bytes(wire("D", 1, order_ref=7001)),
        feed.process_bytes(wire("X", 1, order_ref=7002, shares=200)),
        feed.process_bytes(wire("A", 1, order_ref=7004, side=SELL, price=100500, shares=300)),
        feed.process_bytes(wire("A", 1, order_ref=7005, side=BUY, price=100050, shares=50)),
    ]
    assert out == [
        (1, (1, 100000, 500), EMPTY),
        (1, (1, 100000, 800), EMPTY),
        None,
        (1, (1, 100000, 700), EMPTY),
        (1, (1, 100000, 200), EMPTY),
        (1, (1, 99900, 200), EMPTY),
        (1, (1, 99900, 200), (1, 100500, 300)),
        (1, (1, 100000, 50), (1, 100500, 300)),
    ]
    assert feed.counters() == (0, 0, 0, 0, 0, 0, 0, 0, 1, 0)


def test_filter_and_parser_drops():
    feed = GoldenFeed([(1, 99_600)], sets_log2=4, window_log2=6, tick=100)
    assert feed.process_bytes(b"Z" + bytes(11)) is None                     # unknown type
    assert feed.process_bytes(wire("D", 1, order_ref=1) + b"\x00") is None  # wrong length
    assert feed.process_bytes(wire("A", 5, order_ref=1, price=100000, shares=5)) is None
    assert feed.process_bytes(encode("S", dict(stock_locate=1))) is None
    assert feed.counters()[:3] == (1, 1, 2)


def test_replace_unknown_and_duplicate():
    feed = GoldenFeed([(1, 99_600)], sets_log2=4, window_log2=6, tick=100)
    assert feed.process_bytes(wire("U", 1, order_ref=9, new_order_ref=10, price=100000, shares=5)) is None
    assert feed.counters()[3] == 1                                          # miss
    feed.process_bytes(wire("A", 1, order_ref=3, side=BUY, price=100000, shares=50))
    out = feed.process_bytes(wire("A", 1, order_ref=3, side=BUY, price=100000, shares=20))
    assert out == (1, (1, 100000, 20), EMPTY)       # the old 50 are removed, the new 20 added
    assert feed.counters()[5] == 1                                          # dup


def test_matches_the_testbench_model_on_random_streams():
    """GoldenFeed and BookModel (written separately from the same document) must agree."""
    for seed in range(8):
        rng = random.Random(f"model-{seed}")
        watch = [(LOCATE0 + n, base_of(n)) for n in range(N_SYMBOLS)]
        feed = GoldenFeed(watch, sets_log2=4, window_log2=WINDOW_LOG2, tick=TICK, ways=2, hashed=False)
        ref = BookModel()
        live, unknown, len_err, filtered, seen = [], 0, 0, 0, 0
        for _ in range(3000):
            k = rng.random()
            if k < 0.03:
                assert feed.process_bytes(b"Z" + bytes(rng.randint(0, 39))) is None
                unknown += 1
                continue
            if k < 0.06:
                full = wire("D", LOCATE0, order_ref=rng.randrange(1, 64))
                assert feed.process_bytes(full[:rng.randint(1, len(full) - 1)]) is None
                len_err += 1
                continue
            t = rng.choices("AFDECXUSR", [28, 5, 12, 12, 5, 12, 14, 3, 3])[0]
            if live and rng.random() < 0.6:
                oref, sym = rng.choice(live)
            else:
                oref, sym = rng.randrange(1, 64), rng.randrange(N_SYMBOLS)
            nref, side = rng.randrange(1, 64), rng.choice([BUY, SELL])
            off = (rng.choice([3, 4, 5, 6, 7]) + 8 * rng.randrange(WINDOW // 8)
                   if rng.random() < 0.9 else rng.choice([-2, WINDOW + 1]))
            price = px(sym, off)
            if rng.random() < 0.05 and price >= base_of(sym):
                price += rng.randint(1, TICK - 1)
            shares = rng.randint(1, 120)
            unwatched = rng.random() < 0.05
            locate = 999 if unwatched else LOCATE0 + sym
            got = feed.process_bytes(wire(t, locate, order_ref=oref, new_order_ref=nref,
                                          side=side, price=price, shares=shares))
            if unwatched or t in "SR":
                assert got is None
                filtered += 1
                continue
            exp = ref.process(t, sym, ref=oref, nref=nref, side=side, price=price, shares=shares)
            assert got == exp, (seed, t, got, exp)
            seen += exp is not None
            if t in "AFU":
                live.append((nref if t == "U" else oref, sym))
                live = live[-30:]
        assert feed.counters() == (unknown, len_err, filtered) + ref.counters()
        assert seen > 50


def test_reader_stops_at_a_cut_gzip(tmp_path):
    """A .gz cut short (a partial download) ends at the last complete message."""
    import gzip
    from model.itch_reader import read_messages, write_messages
    msgs = [bytes([ord("A")]) + bytes(35) for _ in range(2000)]
    full = tmp_path / "full.gz"
    write_messages(full, msgs)
    raw = full.read_bytes()
    cut = tmp_path / "cut.gz"
    cut.write_bytes(raw[:len(raw) // 2])
    got = list(read_messages(cut))
    assert 0 < len(got) < len(msgs) and got == msgs[:len(got)]


def test_hashed_set_index_keeps_references_distinct():
    """docs/design_order_book.md section 4.1: the set and the tag together identify the
    reference, so two different references can never be taken for each other."""
    rng = random.Random(7)
    for b in (4, 11, 13):
        seen = {}
        for _ in range(100_000):
            r = rng.getrandbits(40) if rng.random() < 0.5 else (rng.getrandbits(30) << 2) | rng.getrandbits(1)
            h = r ^ (r >> b) ^ (r >> (2 * b))
            key = (h & ((1 << b) - 1), r >> b)
            assert seen.setdefault(key, r) == r


def test_hashed_golden_book_spreads_references_that_are_never_2_or_3_mod_4():
    """Low-bit indexing leaves half of the sets unused for such references; the hash does not."""
    from model.golden_book import GoldenBook
    plain = GoldenBook([0], sets_log2=8, ways=2, hashed=False)
    hashed = GoldenBook([0], sets_log2=8, ways=2, hashed=True)
    for i in range(256):
        ref = 4 * i + (i & 1)
        plain._insert(ref, BUY, 1, 1)
        hashed._insert(ref, BUY, 1, 1)
    assert hashed.table_full < plain.table_full
