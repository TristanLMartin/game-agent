import asyncio
import json
import os
import tempfile
import unittest

from aiohttp.test_utils import AioHTTPTestCase

import _path  # noqa: F401
from agent import Agent, load_config, make_app, make_game
from security import FailureLimiter, limiter_from_config

TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-Client-IP": "198.51.100.4"}
PW = "correct horse"
SERVER_KEYS = ["key", "title", "status", "world", "players", "uptime_seconds", "last_saved_at", "last_active_at",
               "actions", "checked_at", "clock_pauses_when_empty"]


def pw(password, headers=AUTH):
    return dict(headers, **{"X-Server-Password": password})


class FakeDocker:
    def __init__(self, states):
        self.states, self.calls = states, []

    async def inspect(self, name):
        st = self.states.get(name)
        return None if st is None else {"State": dict(st, StartedAt="2025-03-06T08:00:00.0Z")}

    async def action(self, name, action, timeout_s=None):
        self.calls.append((name, action))
        st = self.states[name]
        if action == "unpause":
            st["Paused"] = False
        elif action == "pause":
            st["Paused"] = True
        elif action in ("start", "restart"):
            st.update(Running=True, Paused=False)
        elif action == "stop":
            st.update(Running=False, Paused=False)


class FakeIP:
    calls = 0

    async def get(self):
        self.calls += 1
        return "203.0.113.9"


class ApiTest(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = os.path.join(self.tmp.name, ".env")
        with open(self.env, "w") as f:
            f.write(f"GAME_PW={PW}\n")
        self.state_file = os.path.join(self.tmp.name, "state.json")
        self.set_players([])
        game = {"kind": "file", "state_file": self.state_file, "password": {"env_file": self.env, "key": "GAME_PW"},
                "port": 7777, "player_limit": 6}
        cfg = {"games": {"idler": dict(game, name="Idler", container="c-idler"),
                         "busy": dict(game, name="Busy", container="c-busy"),
                         "nopw": dict(game, name="No PW", container="c-busy", password={"value": "CHANGE_ME"}),
                         "rust": {"name": "Rust", "enabled": False}}}
        self.docker = FakeDocker({"c-idler": {"Running": True, "Paused": True},
                                  "c-busy": {"Running": True, "Paused": False}})
        self.ip = FakeIP()
        self.agent = Agent(cfg, self.docker, self.ip)
        self.limiter = FailureLimiter(max_failures=3)
        await self.agent.refresh_all()
        return make_app(self.agent, TOKEN, self.limiter)

    def set_players(self, names):
        with open(self.state_file, "w") as f:
            json.dump({"online": names, "last_save": 1.0, "last_leave": 0.5}, f)

    async def post(self, path, password=PW, headers=AUTH):
        h = dict(headers) if password is None else pw(password, headers)
        return await self.client.post(path, headers=h)

    async def test_every_route_requires_the_token(self):
        for method, path in (("GET", "/health"), ("GET", "/servers"), ("POST", "/servers/idler/start"),
                             ("GET", "/servers/idler/save"), ("PUT", "/servers/idler/save"), ("GET", "/nope")):
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
                r = await self.client.request(method, path, headers=dict(headers, **{"X-Server-Password": PW}))
                self.assertEqual(r.status, 401, (method, path, headers))
                self.assertEqual(await r.json(), {"ok": False, "error": "invalid_token"})
        self.assertEqual(self.docker.calls, [])

    async def test_old_routes_are_gone(self):
        # Routes of the previous API, under both the old and the new prefix (built from path segments).
        old = [("GET", ("games",))] + [
            ("POST", (prefix, "idler") + tail) for prefix in ("games", "servers")
            for tail in (("wake",), ("restart",), ("connect",), ("save", "download"), ("save", "upload"))]
        for method, parts in old:
            path = "/" + "/".join(parts)
            r = await self.client.request(method, path, headers=pw(PW), json={"password": PW})
            self.assertEqual(r.status, 404, (method, path))
        self.assertEqual(self.docker.calls, [])

    async def test_health(self):
        r = await self.client.get("/health", headers=AUTH)
        self.assertEqual((r.status, await r.json()), (200, {"ok": True}))

    async def test_servers_shape(self):
        r = await self.client.get("/servers", headers=AUTH)
        body = await r.json()
        self.assertEqual(r.status, 200)
        self.assertEqual(list(body), ["as_of", "servers"])
        self.assertIsInstance(body["as_of"], int)
        servers = {s["key"]: s for s in body["servers"]}
        for s in servers.values():
            self.assertEqual(list(s), SERVER_KEYS)
            self.assertEqual(list(s["players"]), ["online", "limit", "names"])
            self.assertEqual(list(s["actions"]), ["start", "save"])
            self.assertTrue(s["clock_pauses_when_empty"])
        self.assertEqual(servers["idler"]["status"], "paused")
        self.assertTrue(servers["idler"]["actions"]["start"])
        self.assertEqual(servers["idler"]["players"], {"online": 0, "limit": 6, "names": []})
        self.assertEqual(servers["busy"]["status"], "running")
        self.assertFalse(servers["busy"]["actions"]["start"])
        self.assertEqual(servers["rust"]["status"], "down")
        self.assertFalse(servers["rust"]["actions"]["start"])
        self.assertNotIn(PW, await r.text())

    async def test_players_object(self):
        self.set_players(["Alice", "Bob"])
        await self.agent.refresh_all()
        s = {s["key"]: s for s in (await (await self.client.get("/servers", headers=AUTH)).json())["servers"]}
        self.assertEqual(s["busy"]["players"], {"online": 2, "limit": 6, "names": ["Alice", "Bob"]})
        self.assertIsInstance(s["busy"]["last_active_at"], int)

    async def test_clock_flag_from_config(self):
        g = make_game("x", {"container": "x", "clock_pauses_when_empty": False})
        self.assertEqual(self.agent.view(g, 0)["clock_pauses_when_empty"], False)

    async def test_start_unpauses_with_correct_password(self):
        r = await self.post("/servers/idler/start")
        self.assertEqual((r.status, await r.json()), (200, {"ok": True, "status": "running"}))
        self.assertEqual(self.docker.calls, [("c-idler", "unpause")])

    async def test_start_running_is_noop(self):
        r = await self.post("/servers/busy/start")
        self.assertEqual((r.status, await r.json()), (200, {"ok": True, "status": "running"}))
        self.assertEqual(self.docker.calls, [])

    async def test_start_starts_stopped(self):
        self.docker.states["c-busy"]["Running"] = False
        r = await self.post("/servers/busy/start")
        self.assertEqual(r.status, 200)
        self.assertEqual(self.docker.calls, [("c-busy", "start")])

    async def test_wrong_password(self):
        for password in ("wrong", "", None):
            r = await self.post("/servers/idler/start", password=password)
            self.assertEqual((r.status, await r.json()), (401, {"ok": False, "error": "wrong_password"}))
            self.limiter.failures.clear()
        # a JSON body password is not accepted any more
        r = await self.client.post("/servers/idler/start", json={"password": PW}, headers=AUTH)
        self.assertEqual(r.status, 401)
        self.assertEqual(self.docker.calls, [])

    async def test_password_change_applies_without_restart(self):
        self.agent.connect_host = "play.example.com"
        with open(self.env, "w") as f:
            f.write("GAME_PW=new one\n")
        r = await self.post("/servers/busy/join-info")
        self.assertEqual(r.status, 401)
        r = await self.post("/servers/busy/join-info", password="new one")
        self.assertEqual(r.status, 200)

    async def test_global_lockout(self):
        for _ in range(3):
            r = await self.post("/servers/idler/start", password="wrong")
            self.assertEqual(r.status, 401)
        r = await self.post("/servers/idler/start")
        self.assertEqual(r.status, 429)
        body = await r.json()
        self.assertEqual(body["error"], "locked_out")
        self.assertIn("retry_in_seconds", body)
        self.assertIn("Retry-After", r.headers)
        self.assertEqual(self.docker.calls, [])

    async def test_per_client_lockout(self):
        self.limiter.per_client_max, self.limiter.max_failures = 2, 100
        other = dict(AUTH, **{"X-Client-IP": "198.51.100.5"})
        for _ in range(2):
            r = await self.post("/servers/idler/start", password="wrong")
            self.assertEqual(r.status, 401)
        r = await self.post("/servers/idler/start")
        self.assertEqual((r.status, (await r.json())["error"]), (429, "locked_out"))
        r = await self.post("/servers/idler/start", headers=other)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.docker.calls, [("c-idler", "unpause")])

    async def test_default_limiter_locks_one_client_not_everyone(self):
        self.limiter.__dict__.update(limiter_from_config({}).__dict__)   # the defaults, in the running app
        def h(ip, password):
            return pw(password, dict(AUTH, **{"X-Client-IP": ip}))
        for _ in range(8):
            r = await self.client.post("/servers/idler/start", headers=h("198.51.100.10", "wrong"))
            self.assertEqual(r.status, 401)
        r = await self.client.post("/servers/idler/start", headers=h("198.51.100.10", PW))
        self.assertEqual((r.status, (await r.json())["error"]), (429, "locked_out"))
        for i in range(40):   # wrong guesses from many addresses: no global lockout by default
            await self.client.post("/servers/idler/start", headers=h(f"203.0.113.{i}", "wrong"))
        r = await self.client.post("/servers/idler/start", headers=h("198.51.100.11", PW))
        self.assertEqual(r.status, 200)

    async def test_ipv6_lockout_covers_the_whole_64(self):
        self.limiter.per_client_max, self.limiter.max_failures = 2, 100
        a = dict(AUTH, **{"X-Client-IP": "2001:db8:1:2::1"})
        b = dict(AUTH, **{"X-Client-IP": "2001:db8:1:2:ffff::9"})
        c = dict(AUTH, **{"X-Client-IP": "2001:db8:1:3::1"})
        await self.post("/servers/idler/start", password="wrong", headers=a)
        await self.post("/servers/idler/start", password="wrong", headers=b)
        r = await self.post("/servers/idler/start", headers=a)
        self.assertEqual(r.status, 429)
        r = await self.post("/servers/busy/start", headers=c)
        self.assertEqual(r.status, 200)

    async def test_disabled_unknown_and_unavailable(self):
        r = await self.post("/servers/rust/start", password="x")
        self.assertEqual((r.status, (await r.json())["error"]), (409, "server_disabled"))
        r = await self.post("/servers/nope/start", password="x")
        self.assertEqual((r.status, (await r.json())["error"]), (404, "no_such_server"))
        r = await self.post("/servers/nopw/start", password="CHANGE_ME")
        self.assertEqual((r.status, (await r.json())["error"]), (503, "password_not_set"))
        self.assertEqual(self.docker.calls, [])

    async def test_reboot_blocked_while_players_connected(self):
        self.set_players(["Alice"])
        r = await self.post("/servers/busy/reboot")
        self.assertEqual(r.status, 409)
        self.assertEqual(await r.json(), {"ok": False, "error": "server_in_use", "players": 1})
        self.assertEqual(self.docker.calls, [])

    async def test_reboot_when_empty_then_too_soon(self):
        r = await self.post("/servers/busy/reboot")
        self.assertEqual((r.status, await r.json()), (200, {"ok": True, "status": "running"}))
        self.assertEqual(self.docker.calls, [("c-busy", "restart")])
        r = await self.post("/servers/busy/reboot")
        body = await r.json()
        self.assertEqual((r.status, body["error"]), (429, "too_soon"))
        self.assertGreater(body["retry_in_seconds"], 0)
        self.assertEqual(len(self.docker.calls), 1)

    async def test_reboot_refused_when_player_count_unknown(self):
        os.remove(self.state_file)
        r = await self.post("/servers/busy/reboot")
        self.assertEqual((r.status, (await r.json())["error"]), (409, "player_count_unknown"))

    async def test_join_info_refused_without_connect_host(self):
        r = await self.post("/servers/busy/join-info")
        self.assertEqual((r.status, await r.json()), (503, {"ok": False, "error": "join_host_not_set"}))
        self.assertEqual(self.ip.calls, 0)   # the public IP is never looked up
        r = await self.post("/servers/busy/join-info", password="wrong")
        self.assertEqual(r.status, 401)      # the password is still checked first

    async def test_join_info_public_ip_only_when_opted_in(self):
        self.agent.lookup_public_ip = True
        r = await self.post("/servers/busy/join-info")
        self.assertEqual((r.status, await r.json()), (200, {"ok": True, "host": "203.0.113.9", "port": 7777}))
        self.assertEqual(self.ip.calls, 1)

    async def test_connect_host(self):
        self.agent.connect_host = "play.example.com"
        r = await self.post("/servers/busy/join-info")
        self.assertEqual((r.status, await r.json()), (200, {"ok": True, "host": "play.example.com", "port": 7777}))
        self.agent.games["busy"].connect_host = "busy.example.com"
        r = await self.post("/servers/busy/join-info")
        self.assertEqual((await r.json())["host"], "busy.example.com")
        self.agent.connect_host = None
        r = await self.post("/servers/busy/join-info")   # a per-game connect_host is enough
        self.assertEqual((await r.json())["host"], "busy.example.com")
        self.assertEqual(self.ip.calls, 0)

    def test_lookup_opt_in_must_be_true(self):
        for v, want in ((None, False), (False, False), ("true", False), ("yes", False), (1, False), (True, True)):
            cfg = {"games": {}} if v is None else {"games": {}, "connect_lookup_public_ip": v}
            self.assertIs(Agent(cfg, FakeDocker({}), FakeIP()).lookup_public_ip, want, v)


class ConfigTest(unittest.TestCase):
    def test_unknown_kind_and_idle_action_are_rejected(self):
        with self.assertRaises(ValueError):
            make_game("x", {"kind": "nope", "container": "x"})
        with self.assertRaises(ValueError):
            make_game("x", {"container": "x", "idle_action": "hibernate"})
        with self.assertRaises(ValueError):
            make_game("x", {"kind": "a2s", "container": "x"})   # needs query:
        with self.assertRaises(ValueError):
            make_game("x", {"kind": "unreal", "container": "x"})   # needs log_file:
        with self.assertRaises(ValueError):
            make_game("x", {"container": "x", "save_password": {"value": "literal"}})   # env only

    def test_unreal_game_from_log(self):
        with tempfile.TemporaryDirectory() as d:
            log_file, saves = os.path.join(d, "Server.log"), os.path.join(d, "saves")
            os.mkdir(saves)
            with open(os.path.join(saves, "world.sav"), "w") as f:
                f.write("x")
            os.utime(os.path.join(saves, "world.sav"), (1741000000, 1741000000))
            with open(log_file, "w") as f:
                f.write("Log file open, 03/06/25 10:00:00\n"
                        "[2025.03.06-10.05.00:000][  1]LogNet: Login request: ?Name=Bob userId: EOS:1 platform: EOS\n"
                        "[2025.03.06-10.05.02:000][  1]LogNet: Join succeeded: Bob\n")
            g = make_game("ue", {"kind": "unreal", "container": "ue", "log_file": log_file, "save_dir": saves})
            g.setup()
            obs = asyncio.run(g.observe(0))
            self.assertEqual(obs["online"], ["Bob"])
            self.assertEqual(obs["last_save"], 1741000000)
            self.assertTrue(obs["ready"])

    def test_example_config_loads(self):
        cfg = load_config(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.example.yaml"))
        agent = Agent(cfg, FakeDocker({}), FakeIP())
        self.assertEqual(sorted(agent.games), ["rsdw", "rust", "terraria"])
        self.assertEqual([g.id for g in agent.games.values() if g.enabled], ["rust", "rsdw"])
        rust = cfg["games"]["rust"]
        self.assertEqual((rust["kind"], rust["query"]["port"], rust["player_limit"]), ("a2s", 28017, 50))
        self.assertEqual(type(agent.games["rust"]).__name__, "A2SGame")
        # join-info never hands out the public IP unless explicitly enabled
        self.assertFalse(agent.connect_host)
        self.assertFalse(agent.lookup_public_ip)
        self.assertEqual(cfg["public_ip"]["cache_s"], 300)
        lim = limiter_from_config(cfg.get("limiter"))
        self.assertEqual((lim.per_client_max, lim.max_failures, lim.window_s, lim.lockout_s), (8, 0, 900, 300))
        for g in agent.games.values():
            self.assertTrue(g.name)
