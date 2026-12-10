"""Steam A2S_INFO / A2S_PLAYER over UDP, with the S2C_CHALLENGE handshake. Single-packet replies only."""
import asyncio
import struct

HEADER = b"\xff\xff\xff\xff"
SPLIT = b"\xfe\xff\xff\xff"
INFO_REQUEST = HEADER + b"TSource Engine Query\x00"


class A2SError(Exception):
    pass


def info_request(challenge=None):
    return INFO_REQUEST + (challenge or b"")


def player_request(challenge=None):
    return HEADER + b"U" + (challenge or HEADER)


def challenge_of(data):
    """The 4-byte challenge from an S2C_CHALLENGE ('A') reply, else None."""
    if len(data) >= 9 and data[:4] == HEADER and data[4:5] == b"A":
        return data[5:9]
    return None


class _Reader:
    def __init__(self, data, pos):
        self.data, self.pos = data, pos

    def take(self, n):
        if self.pos + n > len(self.data):
            raise A2SError("truncated")
        chunk = self.data[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def byte(self):
        return self.take(1)[0]

    def short(self):
        return struct.unpack("<h", self.take(2))[0]

    def long(self):
        return struct.unpack("<l", self.take(4))[0]

    def float(self):
        return struct.unpack("<f", self.take(4))[0]

    def cstr(self):
        end = self.data.find(b"\x00", self.pos)
        if end < 0:
            raise A2SError("unterminated string")
        s = self.data[self.pos:end].decode("utf-8", "replace")
        self.pos = end + 1
        return s


def parse_info(data):
    if data[:4] != HEADER or data[4:5] != b"I":
        raise A2SError("not an A2S_INFO reply")
    r = _Reader(data, 5)
    r.byte()   # protocol
    info = {"name": r.cstr(), "map": r.cstr(), "folder": r.cstr(), "game": r.cstr(), "app_id": r.short() & 0xFFFF}
    info["players"], info["player_limit"], info["bots"] = r.byte(), r.byte(), r.byte()
    return info


def parse_players(data):
    if data[:4] != HEADER or data[4:5] != b"D":
        raise A2SError("not an A2S_PLAYER reply")
    r = _Reader(data, 5)
    count = r.byte()
    players = []
    for _ in range(count):
        r.byte()   # index
        players.append({"name": r.cstr(), "score": r.long(), "duration": r.float()})
    return players


class _Proto(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.queue.put_nowait(data)

    def error_received(self, exc):
        self.queue.put_nowait(exc)


async def _exchange(transport, proto, payload, timeout):
    transport.sendto(payload)
    try:
        reply = await asyncio.wait_for(proto.queue.get(), timeout)
    except asyncio.TimeoutError:
        raise A2SError("timeout") from None
    if isinstance(reply, Exception):
        raise A2SError(type(reply).__name__)
    if reply[:4] == SPLIT:
        raise A2SError("multi-packet reply not supported")
    return reply


async def query(host, port, timeout=2.0):
    """{"info": {...}, "players": [{"name", "score", "duration"}]} or raises A2SError."""
    loop = asyncio.get_running_loop()
    try:
        transport, proto = await loop.create_datagram_endpoint(_Proto, remote_addr=(host, port))
    except OSError as ex:
        raise A2SError(type(ex).__name__) from None
    try:
        reply = await _exchange(transport, proto, info_request(), timeout)
        if (c := challenge_of(reply)) is not None:
            reply = await _exchange(transport, proto, info_request(c), timeout)
        info = parse_info(reply)
        reply = await _exchange(transport, proto, player_request(), timeout)
        if (c := challenge_of(reply)) is not None:
            reply = await _exchange(transport, proto, player_request(c), timeout)
        return {"info": info, "players": parse_players(reply)}
    finally:
        transport.close()
