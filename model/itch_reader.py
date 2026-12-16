"""Reading and trimming NASDAQ ITCH 5.0 sample files.

A sample file is a stream of messages, each preceded by its length in two bytes (big-endian).
The file may be gzip-compressed (`.gz`). A daily file is several GB, so trim it to a few stocks
before replaying or committing anything (only slices under 1 MB go in data/small/).

    for msg in read_messages("data/01302019.NASDAQ_ITCH50.gz"):   # msg is the raw bytes
        ...
    stocks = stock_directory(read_messages(path))                  # {"AAPL": locate, ...}
    trim(path, "data/small/slice.itch", locates=[stocks["AAPL"]], max_messages=200_000)
"""
import gzip

from model.itch_messages import MSG_LEN


def _open(path):
    return gzip.open(path, "rb") if str(path).endswith(".gz") else open(path, "rb")


def read_messages(path, limit=None):
    """Yield the raw bytes of each message (without the length prefix). A file that is cut short
    (for example the first part of a daily file) ends at the last complete message."""
    n = 0
    with _open(path) as f:
        while limit is None or n < limit:
            try:
                head = f.read(2)
                if len(head) < 2:
                    return
                length = int.from_bytes(head, "big")
                data = f.read(length)
            except EOFError:        # a .gz cut short (a partial download): stop at the cut
                return
            if len(data) < length:
                return              # the last message of a cut file is incomplete: drop it
            yield data
            n += 1


def write_messages(path, messages):
    """Write messages in the sample file format."""
    with (gzip.open(path, "wb") if str(path).endswith(".gz") else open(path, "wb")) as f:
        for m in messages:
            f.write(len(m).to_bytes(2, "big") + m)


def locate_of(msg):
    return int.from_bytes(msg[1:3], "big")


def stock_directory(messages):
    """{ticker: stock locate} from the Stock Directory (R) messages."""
    out = {}
    for m in messages:
        if m[0] == ord("R") and len(m) == MSG_LEN[ord("R")]:
            out[m[11:19].decode("ascii").strip()] = locate_of(m)
    return out


def trim(src, dst, locates, max_messages=None):
    """Keep the messages of the given stock locates (all of their messages, so every order
    stays consistent), plus no system messages. Returns the number of messages written."""
    keep = set(locates)
    out = []
    for m in read_messages(src):
        if m[0] in (ord("S"),):
            continue
        if len(m) >= 3 and locate_of(m) in keep:
            out.append(m)
            if max_messages and len(out) >= max_messages:
                break
    write_messages(dst, out)
    return len(out)


def suggest_base(prices, window_ticks=1024, tick=100):
    """A starting price of tick 0 for a stock: the median of the given prices, centred in the
    window and rounded to a tick. The replay script uses the prices of the first messages."""
    ps = sorted(prices)
    if not ps:
        return 0
    median = ps[len(ps) // 2]
    return max(0, (median // tick - window_ticks // 2) * tick)
