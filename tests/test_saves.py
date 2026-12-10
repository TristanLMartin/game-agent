import json
import os
import struct
import tempfile
import unittest

import aiohttp
from aiohttp.test_utils import AioHTTPTestCase

import _path  # noqa: F401
from agent import Agent, make_app
from saves import SaveError, SaveSlot, check_spud
from security import FailureLimiter
from test_api import AUTH, PW, TOKEN, FakeDocker, FakeIP, pw

WORLD = "#1 Example World.sav"


def spud(body=b"world data"):
    payload = b"INFO" + body
    return b"SAVE" + struct.pack("<I", len(payload)) + payload


class SpudTest(unittest.TestCase):
    def test_check(self):
        good = spud()
        self.assertTrue(check_spud(good[:16], len(good)))
        self.assertFalse(check_spud(good[:16], len(good) + 1))        # truncated/extended
        self.assertFalse(check_spud(b"GVAS" + good[4:16], len(good)))  # another UE save type
        self.assertFalse(check_spud(b"SAVE", 4))


class SlotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "SaveGames")
        self.bak = os.path.join(self.tmp.name, "backups")
        os.makedirs(self.dir)
        os.makedirs(self.bak)
        self.slot = SaveSlot({"dir": self.dir, "file": WORLD, "backup_dir": self.bak})

    def write(self, name, data):
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(data)

    def test_read(self):
        self.write(WORLD, spud(b"old"))
        data, mtime = self.slot.read()
        self.assertEqual(data, spud(b"old"))
        self.assertGreater(mtime, 0)

    def test_read_missing_and_half_written(self):
        with self.assertRaises(SaveError) as cm:
            self.slot.read()
        self.assertEqual(cm.exception.code, "save_missing")
        self.write(WORLD, spud(b"x" * 100)[:50])
        with self.assertRaises(SaveError) as cm:
            self.slot.read(tries=2, wait_s=0)
        self.assertEqual(cm.exception.code, "save_in_progress")

    def test_open_stable_and_changed(self):
        self.write(WORLD, spud(b"old"))
        f, st = self.slot.open_stable()
        with f:
            self.assertEqual(f.read(), spud(b"old"))
            self.assertFalse(self.slot.changed(f, st))
            with open(os.path.join(self.dir, WORLD), "ab") as w:   # written in place while open
                w.write(b"more")
            self.assertTrue(self.slot.changed(f, st))

    def test_replace_backs_up_and_swaps(self):
        self.write(WORLD, spud(b"old"))
        self.write(WORLD + ".backup", spud(b"older"))
        tmp = self.slot.temp_path()
        with open(tmp, "wb") as f:
            f.write(spud(b"new"))
        name = self.slot.replace(tmp, now=1760000000.25)
        self.assertEqual(name, "20251009-085320-250000Z-upload")
        with open(os.path.join(self.dir, WORLD), "rb") as f:
            self.assertEqual(f.read(), spud(b"new"))
        self.assertEqual(sorted(os.listdir(self.dir)), [WORLD])
        with open(os.path.join(self.bak, name, WORLD), "rb") as f:
            self.assertEqual(f.read(), spud(b"old"))
        with open(os.path.join(self.bak, name, WORLD + ".backup"), "rb") as f:
            self.assertEqual(f.read(), spud(b"older"))

    def replace_new(self, now):
        tmp = self.slot.temp_path()
        with open(tmp, "wb") as f:
            f.write(spud(b"n"))
        return self.slot.replace(tmp, now=now)

    def test_backup_names_unique_within_the_same_instant(self):
        self.write(WORLD, spud(b"old"))
        names = [self.replace_new(1760000000.0) for _ in range(3)]
        self.assertEqual(len(set(names)), 3)
        self.assertEqual(names[1], names[0] + "-2")

    def test_old_backups_pruned(self):
        self.slot.keep_backups = 3
        os.makedirs(os.path.join(self.bak, "unrelated"))
        self.write(WORLD, spud(b"old"))
        names = [self.replace_new(1760000000.0 + i) for i in range(5)]
        self.assertEqual(self.slot.backups(), names[-3:])
        self.assertEqual(sorted(os.listdir(self.bak)), sorted(names[-3:] + ["unrelated"]))

    def test_keep_backups_validated(self):
        with self.assertRaises(ValueError):
            SaveSlot({"dir": self.dir, "file": WORLD, "backup_dir": self.bak, "keep_backups": 0})


class SaveApiTest(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.env = os.path.join(t, ".env")
        with open(self.env, "w") as f:
            f.write(f"GAME_PW={PW}\n")
        self.state_file = os.path.join(t, "state.json")
        self.set_players([])
        self.saves, self.bak = os.path.join(t, "SaveGames"), os.path.join(t, "backups")
        os.makedirs(self.saves)
        os.makedirs(self.bak)
        with open(os.path.join(self.saves, WORLD), "wb") as f:
            f.write(spud(b"live world"))
        os.environ["GA_TEST_SAVE_PW"] = "save secret"
        self.addCleanup(os.environ.pop, "GA_TEST_SAVE_PW", None)
        game = {"kind": "file", "state_file": self.state_file, "password": {"env_file": self.env, "key": "GAME_PW"},
                "port": 7777, "player_limit": 6, "container": "c-dw",
                "save": {"dir": self.saves, "file": WORLD, "backup_dir": self.bak, "max_mb": 0.001,
                         "min_interval_s": 0}}
        cfg = {"connect_host": "play.example.com",
               "games": {"dw": dict(game, name="DW"), "nosave": dict(game, name="No save", save=None),
                         "sp": dict(game, name="Save PW", save_password={"env": "GA_TEST_SAVE_PW"}),
                         "spmissing": dict(game, name="Save PW unset", save_password={"env": "GA_TEST_UNSET_VAR"})}}
        self.docker = FakeDocker({"c-dw": {"Running": True, "Paused": True}})
        self.agent = Agent(cfg, self.docker, FakeIP())
        self.limiter = FailureLimiter(max_failures=3)
        await self.agent.refresh_all()
        return make_app(self.agent, TOKEN, self.limiter)

    def set_players(self, names):
        with open(self.state_file, "w") as f:
            json.dump({"online": names, "last_save": 1.0, "last_leave": 0.5}, f)

    def live(self):
        with open(os.path.join(self.saves, WORLD), "rb") as f:
            return f.read()

    async def upload(self, data, password=PW, game="dw", multipart=False, extra_first=False):
        if multipart:
            form = aiohttp.FormData()
            if extra_first:
                form.add_field("note", "ignored")
            form.add_field("file", data, filename="whatever.sav", content_type="application/octet-stream")
            if not extra_first:
                form.add_field("note", "ignored")
            body = form
        else:
            body = data
        return await self.client.put(f"/servers/{game}/save", data=body, headers=pw(password))

    async def test_save_action_in_servers(self):
        servers = {s["key"]: s for s in (await (await self.client.get("/servers", headers=AUTH)).json())["servers"]}
        self.assertTrue(servers["dw"]["actions"]["save"])
        self.assertFalse(servers["nosave"]["actions"]["save"])

    async def test_download_needs_password(self):
        r = await self.client.get("/servers/dw/save", headers=pw("wrong"))
        self.assertEqual((r.status, (await r.json())["error"]), (401, "wrong_password"))
        r = await self.client.get("/servers/dw/save", headers={"X-Server-Password": PW})
        self.assertEqual(r.status, 401)   # no bearer token

    async def test_download(self):
        self.set_players(["Alice"])   # allowed while people are connected
        r = await self.client.get("/servers/dw/save", headers=pw(PW))
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.read(), spud(b"live world"))
        self.assertEqual(r.headers["Content-Length"], str(len(spud(b"live world"))))
        self.assertIn("filename*=UTF-8''%231%20Example%20World.sav", r.headers["Content-Disposition"])
        self.assertIn("X-Save-Modified", r.headers)
        self.assertEqual(self.docker.calls, [])

    async def test_download_streams_large_save(self):
        g = self.agent.games["dw"]
        g.save.max_bytes = 4 * 1024 * 1024
        big = spud(os.urandom(3 * 1024 * 1024))
        with open(os.path.join(self.saves, WORLD), "wb") as f:
            f.write(big)
        r = await self.client.get("/servers/dw/save", headers=pw(PW))
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.read(), big)

    async def test_no_save_slot(self):
        r = await self.client.get("/servers/nosave/save", headers=pw(PW))
        self.assertEqual((r.status, (await r.json())["error"]), (404, "save_missing"))

    async def test_save_password_replaces_join_password(self):
        r = await self.client.get("/servers/sp/save", headers=pw(PW))
        self.assertEqual((r.status, (await r.json())["error"]), (401, "wrong_password"))
        r = await self.client.get("/servers/sp/save", headers=pw("save secret"))
        self.assertEqual(r.status, 200)
        r = await self.upload(spud(b"x"), password=PW, game="sp")
        self.assertEqual(r.status, 401)
        r = await self.upload(spud(b"via save pw"), password="save secret", game="sp")
        self.assertEqual(r.status, 200, await r.text())
        # the join password still gates the other actions
        r = await self.client.post("/servers/sp/join-info", headers=pw(PW))
        self.assertEqual(r.status, 200)
        r = await self.client.post("/servers/sp/join-info", headers=pw("save secret"))
        self.assertEqual(r.status, 401)

    async def test_save_password_unset_is_unavailable(self):
        r = await self.client.get("/servers/spmissing/save", headers=pw(PW))
        self.assertEqual((r.status, (await r.json())["error"]), (503, "password_not_set"))

    async def test_upload_replaces_and_restarts(self):
        r = await self.upload(spud(b"friend's world"))
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        self.assertTrue(body["backup_name"].endswith("-upload"))
        self.assertEqual(self.live(), spud(b"friend's world"))
        with open(os.path.join(self.bak, body["backup_name"], WORLD), "rb") as f:
            self.assertEqual(f.read(), spud(b"live world"))
        self.assertEqual(self.docker.calls, [("c-dw", "unpause"), ("c-dw", "stop"), ("c-dw", "start")])
        self.assertEqual([n for n in os.listdir(self.saves) if n.endswith(".tmp")], [])

    async def test_upload_multipart_any_field_order(self):
        for extra_first in (True, False):
            r = await self.upload(spud(b"mp"), multipart=True, extra_first=extra_first)
            self.assertEqual(r.status, 200, await r.text())
            self.assertEqual(self.live(), spud(b"mp"))

    async def test_two_quick_uploads_get_distinct_backups(self):
        names = []
        for i in range(2):
            r = await self.upload(spud(b"v%d" % i))
            self.assertEqual(r.status, 200, await r.text())
            names.append((await r.json())["backup_name"])
        self.assertNotEqual(names[0], names[1])

    async def test_upload_too_soon(self):
        self.agent.games["dw"].save.min_interval_s = 300
        r = await self.upload(spud(b"first"))
        self.assertEqual(r.status, 200)
        r = await self.upload(spud(b"second"))
        body = await r.json()
        self.assertEqual((r.status, body["error"]), (429, "too_soon"))
        self.assertGreater(body["retry_in_seconds"], 0)
        self.assertEqual(self.live(), spud(b"first"))

    async def test_upload_blocked_while_players_connected(self):
        self.set_players(["Alice"])
        r = await self.upload(spud(b"new"))
        self.assertEqual((r.status, (await r.json())["error"]), (409, "server_in_use"))
        self.assertEqual(self.live(), spud(b"live world"))
        self.assertEqual(self.docker.calls, [])
        self.assertEqual(os.listdir(self.bak), [])

    async def test_upload_rejects_bad_input(self):
        r = await self.upload(spud(b"new"), password="wrong")
        self.assertEqual((r.status, (await r.json())["error"]), (401, "wrong_password"))
        self.limiter.failures.clear()
        r = await self.upload(b"not a save at all")
        self.assertEqual((r.status, (await r.json())["error"]), (422, "invalid_save"))
        r = await self.upload(spud(b"x" * 2000))
        self.assertEqual((r.status, (await r.json())["error"]), (413, "save_too_big"))
        r = await self.upload(b"")
        self.assertEqual((r.status, (await r.json())["error"]), (422, "invalid_save"))
        form = aiohttp.FormData()
        form.add_field("other", "no file part")
        form.add_field("x", b"y", filename="y.bin")
        r = await self.client.put("/servers/dw/save", data=form, headers=pw(PW))
        self.assertEqual(r.status, 400)
        self.assertEqual(self.live(), spud(b"live world"))
        self.assertEqual(self.docker.calls, [])
        self.assertEqual([n for n in os.listdir(self.saves) if n != WORLD], [])
