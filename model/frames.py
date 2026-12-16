"""MoldUDP64 packets to Ethernet / IPv4 / UDP frames, with fault injection and models of the
two blocks that read them. Replaces the old model/moldudp64.py.

What is here:

  - MoldUDP64 packets (docs/architecture.md section 3.1): mold_packet, heartbeat,
    end_of_session, and packetize (ITCH messages -> packets with consecutive sequence numbers,
    random packet sizes, optional heartbeats and zero-length messages).
  - Frames (docs/design_frontend.md section 4.1): build_frame wraps a UDP payload in the 42-byte
    header that eth_ip_udp_rx accepts. Keyword arguments change single fields to make a frame
    that must be dropped for one chosen cause (wrong MAC, EtherType, IHL, total length,
    fragment flags, protocol, IP checksum, destination IP, port, UDP length), cut short, or
    padded. FAULTS names one fault per drop cause; faulty_frame builds it.
  - to_beats: a frame as 64-bit AXI-Stream beats (byte 0 in lane 0, tkeep contiguous on the
    last beat), as eth_ip_udp_rx takes it.
  - rx_check: the rules of eth_ip_udp_rx for one frame: which counter goes up and which payload
    bytes are forwarded. deliver runs it over a list of frames.
  - corrupt_stream: loss, duplicates and faulty frames applied to a good stream.
  - MoldModel: the receive rules of moldudp64_deframer (architecture.md section 3.1, plus the decisions
    in the header of rtl/moldudp64_deframer.sv): which messages come out and the values of
    gap_count, dup_count, err_count, session_err_count and expected_seq.

Everything is plain Python with no dependency on the simulator. Frames are `bytes`.
"""
import random
import struct
from dataclasses import dataclass

# ------------------------------------------------------------------------------ configuration


@dataclass
class Config:
    """What the receiver is configured to accept (cfg_mac, cfg_dst_ip, cfg_udp_port) and the
    source fields the sender puts in its frames (not checked by the receiver)."""
    mac: bytes = bytes.fromhex("0200000000aa")          # destination MAC
    dst_ip: int = 0xEF010203                            # 239.1.2.3
    udp_port: int = 26477
    src_mac: bytes = bytes.fromhex("0200000000bb")
    src_ip: int = 0x0A000001
    src_port: int = 40000


HEADER_LEN = 42             # 14 Ethernet + 20 IPv4 + 8 UDP
MOLD_HEADER_LEN = 20
SESSION_LEN = 10
END_OF_SESSION = 0xFFFF
MAX_UDP_PAYLOAD = 1472      # 1500 - 28: one frame without fragmenting

COUNTERS = ["mac_drop", "type_drop", "ip_drop", "len_drop", "frag_drop", "proto_drop",
            "csum_drop", "port_drop", "trunc", "frames_ok"]


# ------------------------------------------------------------------------------ MoldUDP64


def mold_packet(session, seq, blocks, count=None):
    """One MoldUDP64 packet. session: 10 bytes. blocks: list of message bytes (empty is a
    legal zero-length message). count defaults to len(blocks); it can be given to build a
    packet whose count disagrees with its blocks."""
    assert len(session) == SESSION_LEN
    if count is None:
        count = len(blocks)
    out = bytearray(session)
    out += struct.pack(">QH", seq, count)
    for b in blocks:
        out += struct.pack(">H", len(b)) + b
    return bytes(out)


def heartbeat(session, seq):
    """Count 0: carries the next sequence number."""
    return mold_packet(session, seq, [])


def end_of_session(session, seq):
    """Count 0xFFFF, no blocks."""
    return mold_packet(session, seq, [], count=END_OF_SESSION)


@dataclass
class MoldPacket:
    seq: int
    count: int              # number of messages (blocks); 0 for a heartbeat
    data: bytes             # the UDP payload


def packetize(messages, session, first_seq=1, rng=None, max_msgs=8, max_bytes=MAX_UDP_PAYLOAD,
              heartbeat_p=0.0, zero_len_p=0.0):
    """Cut messages (list of bytes) into MoldUDP64 packets with consecutive sequence numbers.

    Every block, also a zero-length one, takes one sequence number. A packet holds 1 to
    max_msgs messages and at most max_bytes bytes. With probability zero_len_p a zero-length
    message is put before a message; with probability heartbeat_p a heartbeat (with the next
    sequence number) follows a packet. Returns a list of MoldPacket."""
    rng = rng or random.Random(0)
    out, seq, i = [], first_seq, 0
    while i < len(messages):
        want = rng.randint(1, max_msgs)
        blocks, size = [], MOLD_HEADER_LEN
        while i < len(messages) and len(blocks) < want:
            if rng.random() < zero_len_p and size + 2 <= max_bytes:
                blocks.append(b"")
                size += 2
                continue
            m = messages[i]
            if size + 2 + len(m) > max_bytes and blocks:
                break
            blocks.append(m)
            size += 2 + len(m)
            i += 1
        out.append(MoldPacket(seq, len(blocks), mold_packet(session, seq, blocks)))
        seq += len(blocks)
        if rng.random() < heartbeat_p:
            out.append(MoldPacket(seq, 0, heartbeat(session, seq)))
    return out


# ------------------------------------------------------------------------------- frames


def rfc1071(data):
    """Internet checksum: the ones'-complement of the ones'-complement sum of 16-bit words."""
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack(f">{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def build_frame(cfg, payload, *, ident=0, mac=None, ethertype=0x0800, ver_ihl=0x45,
                total_len=None, flags_frag=0x4000, proto=17, ip_csum=None, dst_ip=None,
                port=None, udp_len=None, udp_csum=0, pad=0, truncate=None):
    """Ethernet + IPv4 + UDP frame around `payload`, without FCS.

    All keyword arguments are overrides for making faulty frames:
      mac, ethertype, ver_ihl, flags_frag, proto, dst_ip, port: replace that field.
      total_len, udp_len: replace the IP total length / the UDP length field (the defaults are
          20 + 8 + len(payload) and 8 + len(payload)).
      ip_csum: an int replaces the checksum; "bad" flips bits of the correct one; None
          computes it over the header as built (so changing a field keeps the checksum valid).
      udp_csum: the UDP checksum field (never checked).
      pad: number of zero bytes after the payload (Ethernet padding, beyond the IP length).
      truncate: keep only the first n bytes of the finished frame.
    """
    ip_total = 28 + len(payload) if total_len is None else total_len
    ulen = 8 + len(payload) if udp_len is None else udp_len
    ip = struct.pack(">BBHHHBBHII", ver_ihl, 0, ip_total, ident & 0xFFFF, flags_frag, 64, proto,
                     0, cfg.src_ip, cfg.dst_ip if dst_ip is None else dst_ip)
    good = rfc1071(ip)
    if ip_csum is None:
        csum = good
    elif ip_csum == "bad":
        csum = good ^ 0x0101
    else:
        csum = ip_csum & 0xFFFF
    ip = ip[:10] + struct.pack(">H", csum) + ip[12:]
    udp = struct.pack(">HHHH", cfg.src_port, cfg.udp_port if port is None else port, ulen,
                      udp_csum)
    frame = ((cfg.mac if mac is None else mac) + cfg.src_mac + struct.pack(">H", ethertype)
             + ip + udp + payload + bytes(pad))
    return frame if truncate is None else frame[:truncate]


# One fault per drop cause of eth_ip_udp_rx, plus the faults that must not matter.
# name -> (keyword arguments of build_frame, counter that must go up)
FAULTS = {
    "good": ({}, "frames_ok"),
    "mac": (dict(mac=bytes.fromhex("0200000000ab")), "mac_drop"),
    "ethertype": (dict(ethertype=0x86DD), "type_drop"),
    "vlan": (dict(ethertype=0x8100), "type_drop"),
    "ihl": (dict(ver_ihl=0x46), "ip_drop"),
    "version": (dict(ver_ihl=0x65), "ip_drop"),
    "dst_ip": (dict(dst_ip=0xEF010204), "ip_drop"),
    "total_len": (dict(total_len=27, udp_len=7), "len_drop"),
    "more_fragments": (dict(flags_frag=0x2000), "frag_drop"),
    "fragment_offset": (dict(flags_frag=0x0001), "frag_drop"),
    "proto": (dict(proto=6), "proto_drop"),
    "ip_csum": (dict(ip_csum="bad"), "csum_drop"),
    "port": (dict(port=26478), "port_drop"),
    "udp_len_small": (dict(udp_len=7), "len_drop"),
    "udp_len_mismatch": (dict(udp_len="+1"), "len_drop"),
    # these must still be accepted
    "udp_csum_garbage": (dict(udp_csum=0xBEEF), "frames_ok"),
    "padding": (dict(pad=6), "frames_ok"),
    "dont_fragment_clear": (dict(flags_frag=0x0000), "frames_ok"),
}


def faulty_frame(cfg, payload, name, **extra):
    """Frame with the fault `name` of FAULTS. Returns (frame, counter that must go up)."""
    kw, counter = FAULTS[name]
    kw = dict(kw)
    if kw.get("udp_len") == "+1":
        kw["udp_len"] = 8 + len(payload) + 1
    kw.update(extra)
    return build_frame(cfg, payload, **kw), counter


def to_beats(frame):
    """Frame as (tdata, tkeep, tlast) 64-bit beats: byte 0 in lane 0 (bits 7:0), tkeep a run
    of ones from lane 0 on the last beat. An empty frame has no beats."""
    beats = []
    for i in range(0, len(frame), 8):
        chunk = frame[i:i + 8]
        beats.append((int.from_bytes(chunk, "little"), (1 << len(chunk)) - 1,
                      i + 8 >= len(frame)))
    return beats


# --------------------------------------------------------------------------- receive rules


@dataclass
class RxResult:
    counter: str            # one of COUNTERS: the counter that goes up
    payload: bytes = b""    # bytes forwarded to the deframer (partial for a cut-short frame)

    @property
    def ok(self):
        return self.counter == "frames_ok"


def rx_check(cfg, frame):
    """The rules of eth_ip_udp_rx (design_frontend.md section 4) for one frame."""
    n = len(frame)
    if n < HEADER_LEN:
        return RxResult("trunc")                            # decided before the header is read
    u16 = lambda o: (frame[o] << 8) | frame[o + 1]
    if frame[0:6] != cfg.mac:
        return RxResult("mac_drop")
    if u16(12) != 0x0800:
        return RxResult("type_drop")
    if frame[14] != 0x45:
        return RxResult("ip_drop")
    total = u16(16)
    if total < 28:
        return RxResult("len_drop")
    if u16(20) & 0x3FFF:                                    # MF (bit 13) and offset (12:0)
        return RxResult("frag_drop")
    if frame[23] != 17:
        return RxResult("proto_drop")
    s = sum(u16(o) for o in range(14, 34, 2))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    if s != 0xFFFF:
        return RxResult("csum_drop")
    if int.from_bytes(frame[30:34], "big") != cfg.dst_ip:
        return RxResult("ip_drop")
    if u16(36) != cfg.udp_port:
        return RxResult("port_drop")
    ulen = u16(38)
    if ulen < 8 or ulen != total - 20:
        return RxResult("len_drop")
    want = ulen - 8
    payload = frame[HEADER_LEN:HEADER_LEN + want]
    if len(payload) < want:
        return RxResult("trunc", payload)                   # forwarded as far as it goes
    return RxResult("frames_ok", payload)


def deliver(cfg, frames):
    """Run rx_check over frames. Returns (payloads forwarded, counters dict). A payload of a
    cut-short frame is included (the deframer sees it and counts its own error)."""
    counters = dict.fromkeys(COUNTERS, 0)
    payloads = []
    for f in frames:
        r = rx_check(cfg, f)
        counters[r.counter] += 1
        if r.ok or (r.counter == "trunc" and r.payload):
            payloads.append(r.payload)
    return payloads, counters


# ------------------------------------------------------------------------- fault injection


@dataclass
class Sent:
    frame: bytes
    label: str              # "good", "dup", or the name of a FAULTS entry
    seq: int = -1           # first sequence number of the packet inside (-1 if unknown)


def corrupt_stream(cfg, packets, rng, p_loss=0.0, p_dup=0.0, p_fault=0.0, faults=None):
    """Frames for `packets` (a list of MoldPacket) with faults applied at random:

      loss:    with probability p_loss a packet is not sent at all (a gap for the deframer);
      dup:     with probability p_dup the frame is sent twice (stale messages);
      fault:   with probability p_fault the frame carries a fault from `faults` (default:
               every FAULTS entry that must be dropped); the packet is then lost to the
               deframer, which sees a gap if later packets follow.

    Returns a list of Sent in sending order. The receiver's view is deliver() over the frames.
    """
    faults = faults or [k for k, (_, c) in FAULTS.items() if c != "frames_ok"]
    out = []
    for p in packets:
        if rng.random() < p_loss:
            continue
        if rng.random() < p_fault:
            name = rng.choice(faults)
            frame, _ = faulty_frame(cfg, p.data, name, ident=rng.getrandbits(16))
            out.append(Sent(frame, name, p.seq))
            continue
        frame = build_frame(cfg, p.data, ident=rng.getrandbits(16))
        out.append(Sent(frame, "good", p.seq))
        if rng.random() < p_dup:
            out.append(Sent(frame, "dup", p.seq))
    return out


# ----------------------------------------------------------------------- deframer receive rules


@dataclass
class MoldModel:
    """moldudp64_deframer, packet by packet. feed() returns the messages forwarded.

    Rules of architecture.md section 3.1 and the decisions of the deframer header: the first packet after
    reset latches the session and adopts its sequence number (no gap); gap_count counts gap
    events, dup_count counts stale messages (zero-length ones too); expected_seq becomes
    max(expected_seq, seq + count) when the header is checked; err_count counts a packet
    shorter than 20 bytes or a block that runs past the end of the packet (the rest of that
    packet is dropped, messages before it were forwarded); bytes after the last of `count`
    blocks are ignored; a heartbeat or end-of-session packet forwards nothing."""
    session: bytes = None
    expected_seq: int = 0
    gap_count: int = 0
    dup_count: int = 0
    err_count: int = 0
    session_err_count: int = 0

    def feed(self, data):
        if len(data) < MOLD_HEADER_LEN:
            self.err_count += 1
            return []
        sess = data[:SESSION_LEN]
        seq, count = struct.unpack(">QH", data[SESSION_LEN:MOLD_HEADER_LEN])
        first = self.session is None
        if first:
            self.session = sess
            self.expected_seq = seq
        elif sess != self.session:
            self.session_err_count += 1
            return []
        exp = self.expected_seq
        if seq > exp:
            self.gap_count += 1
            exp = seq
        n_blocks = 0 if count == END_OF_SESSION else count
        self.expected_seq = max(exp, seq + n_blocks)
        out, pos = [], MOLD_HEADER_LEN
        for i in range(n_blocks):
            if pos + 2 > len(data):
                self.err_count += 1
                break
            ln = (data[pos] << 8) | data[pos + 1]
            if pos + 2 + ln > len(data):
                self.err_count += 1
                break
            msg = data[pos + 2:pos + 2 + ln]
            pos += 2 + ln
            if seq + i < exp:
                self.dup_count += 1
            elif ln:
                out.append(msg)
        return out
