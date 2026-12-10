"""A2S fixtures are built byte-for-byte in Valve's documented reply format
(developer.valvesoftware.com/wiki/Server_queries)."""
import asyncio
import struct
import unittest

import _path  # noqa: F401
import a2s


def cstr(s):
    return s.encode() + b"\x00"


INFO_REPLY = (b"\xff\xff\xff\xffI\x11" + cstr("Example Server") + cstr("Meadows") + cstr("examplegame")
              + cstr("Example Game") + struct.pack("<h", 0) + bytes([2, 6, 0]) + b"dw\x01" + cstr("1.0.0.0")
              + b"\x00")
PLAYER_REPLY = (b"\xff\xff\xff\xffD\x03"
                + b"\x00" + cstr("Alice") + struct.pack("<lf", 5, 1234.5)
                + b"\x01" + cstr("bob_account") + struct.pack("<lf", 0, 3600.25)
                + b"\x02" + cstr("") + struct.pack("<lf", 0, 1.0))
CHALLENGE = b"\xff\xff\xff\xffA\x12\x34\x56\x78"


class ParseTest(unittest.TestCase):
    def test_info(self):
        info = a2s.parse_info(INFO_REPLY)
        self.assertEqual(info["name"], "Example Server")
        self.assertEqual(info["map"], "Meadows")
        self.assertEqual(info["game"], "Example Game")
        self.assertEqual((info["players"], info["player_limit"], info["bots"]), (2, 6, 0))

    def test_players(self):
        players = a2s.parse_players(PLAYER_REPLY)
        self.assertEqual([p["name"] for p in players], ["Alice", "bob_account", ""])
        self.assertEqual(players[0]["score"], 5)
        self.assertAlmostEqual(players[1]["duration"], 3600.25, places=2)

    def test_empty_player_list(self):
        self.assertEqual(a2s.parse_players(b"\xff\xff\xff\xffD\x00"), [])

    def test_challenge(self):
        self.assertEqual(a2s.challenge_of(CHALLENGE), b"\x12\x34\x56\x78")
        self.assertIsNone(a2s.challenge_of(INFO_REPLY))
        self.assertIsNone(a2s.challenge_of(b"\xff\xff\xff\xffA\x01"))
        self.assertEqual(a2s.info_request(b"\x12\x34\x56\x78"),
                         b"\xff\xff\xff\xffTSource Engine Query\x00\x12\x34\x56\x78")
        self.assertEqual(a2s.player_request(), b"\xff\xff\xff\xffU\xff\xff\xff\xff")
        self.assertEqual(a2s.player_request(b"\x12\x34\x56\x78"), b"\xff\xff\xff\xffU\x12\x34\x56\x78")

    def test_rejects_wrong_or_truncated(self):
        with self.assertRaises(a2s.A2SError):
            a2s.parse_info(PLAYER_REPLY)
        with self.assertRaises(a2s.A2SError):
            a2s.parse_players(INFO_REPLY)
        with self.assertRaises(a2s.A2SError):
            a2s.parse_players(PLAYER_REPLY[:-3])
        with self.assertRaises(a2s.A2SError):
            a2s.parse_info(INFO_REPLY[:12])


class FakeServer(asyncio.DatagramProtocol):
    """Demands the challenge for both queries, like current Source/Steam servers."""

    def __init__(self, silent=False):
        self.silent, self.seen = silent, []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.seen.append(data)
        if self.silent:
            return
        if data.startswith(a2s.INFO_REQUEST):
            reply = INFO_REPLY if data.endswith(b"\x12\x34\x56\x78") else CHALLENGE
        elif data.startswith(b"\xff\xff\xff\xffU"):
            reply = PLAYER_REPLY if data.endswith(b"\x12\x34\x56\x78") else CHALLENGE
        else:
            return
        self.transport.sendto(reply, addr)


class QueryTest(unittest.IsolatedAsyncioTestCase):
    async def serve(self, **kw):
        loop = asyncio.get_running_loop()
        transport, proto = await loop.create_datagram_endpoint(lambda: FakeServer(**kw), local_addr=("127.0.0.1", 0))
        self.addCleanup(transport.close)
        return transport.get_extra_info("sockname")[1], proto

    async def test_query_with_challenge(self):
        port, proto = await self.serve()
        res = await a2s.query("127.0.0.1", port, timeout=1)
        self.assertEqual(res["info"]["players"], 2)
        self.assertEqual([p["name"] for p in res["players"]], ["Alice", "bob_account", ""])
        self.assertEqual(len(proto.seen), 4)

    async def test_a2s_game_kind(self):
        from agent import A2SGame
        port, _ = await self.serve()
        g = A2SGame("v", {"container": "v", "query": {"host": "127.0.0.1", "port": port, "timeout": 1}})
        obs = await g.observe(0)
        self.assertEqual((obs["online"], obs["player_count"], obs["player_limit"]), (["Alice", "bob_account"], 3, 6))

    async def test_a2s_game_unknown_when_silent(self):
        from agent import A2SGame
        port, _ = await self.serve(silent=True)
        g = A2SGame("v", {"container": "v", "query": {"host": "127.0.0.1", "port": port, "timeout": 0.2}})
        self.assertEqual(await g.observe(0), {"online": None})

    async def test_timeout(self):
        port, _ = await self.serve(silent=True)
        with self.assertRaises(a2s.A2SError):
            await a2s.query("127.0.0.1", port, timeout=0.2)


if __name__ == "__main__":
    unittest.main()
