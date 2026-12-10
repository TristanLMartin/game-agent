"""game-agent: game-server status + password-gated start/reboot/join-info/save, called by a backend you control.

  GET  /health                     {"ok": true}
  GET  /servers                    {"as_of", "servers": [...]}
  POST /servers/<key>/start        unpause / start / no-op
  POST /servers/<key>/reboot       docker restart; blocked while players are connected
  POST /servers/<key>/join-info    host (connect_host; the looked-up public IP only with
                                   connect_lookup_public_ip: true) + game port
  GET  /servers/<key>/save         the world save file, streamed from disk (servers with a `save:` config)
  PUT  /servers/<key>/save         raw body, or multipart with a "file" part; blocked while players are
                                   connected. Stops the server, backs up the old save, swaps, starts it.

Every request needs `Authorization: Bearer $GAME_AGENT_TOKEN`; actions also need the join password (or the
save password, for save routes when one is configured) in `X-Server-Password`. Never logs passwords, the
token or raw game logs.
"""
import asyncio
import ipaddress
import json
import logging
import os
import re
import signal
import sys
import time
import urllib.parse

import aiohttp
import yaml
from aiohttp import web

import a2s
import idle
from docker_api import DockerClient, DockerError, container_state, parse_iso
from logs import DragonwildsTracker, LogFollower, UnrealTracker
from saves import SaveError, SaveSlot
from security import (PasswordUnavailable, check_bearer, client_bucket, get_password, limiter_from_config,
                      password_matches)

log = logging.getLogger("game-agent")


# ------------------------------------------------------------------ games
class Game:
    """A container-backed game with no player source (online count unknown)."""

    tracks_runs = False

    def __init__(self, gid, cfg):
        self.id, self.cfg = gid, cfg
        self.name = cfg.get("name", gid)
        self.enabled = bool(cfg.get("enabled", True))
        self.container = cfg.get("container")
        self.player_limit = cfg.get("player_limit")
        self.port = cfg.get("port")
        self.idle_action = cfg.get("idle_action", "none")
        if self.idle_action not in idle.ACTIONS:
            raise ValueError(f"{gid}: idle_action must be one of {idle.ACTIONS}")
        self.idle_minutes = float(cfg.get("idle_minutes", 30))
        self.clock_pauses_when_empty = bool(cfg.get("clock_pauses_when_empty", True))
        self.start_grace_s = float(cfg.get("start_grace_minutes", 15)) * 60
        self.restart_timeout_s = int(cfg.get("restart_timeout_s", 120))
        self.stop_timeout_s = int(cfg.get("stop_timeout_s", 300))
        self.restart_min_interval_s = float(cfg.get("restart_min_interval_s", 300))
        self.connect_host = cfg.get("connect_host")
        self.save = SaveSlot(cfg["save"]) if self.enabled and cfg.get("save") else None
        self.save_password = cfg.get("save_password")
        if self.save_password is not None and not (isinstance(self.save_password, dict)
                                                   and set(self.save_password) == {"env"}):
            raise ValueError(f"{gid}: save_password must be {{env: NAME}}")
        self.last_resumed = self.last_restart = self.last_upload = None
        self.lock = asyncio.Lock()
        self.obs = {}
        self.view = None

    def setup(self):
        pass

    async def observe(self, now):
        return {"online": None}


class DragonwildsGame(Game):
    tracks_runs = True

    def __init__(self, gid, cfg):
        super().__init__(gid, cfg)
        self.tracker = DragonwildsTracker()
        log_dir = cfg["log_dir"]
        self.follower = LogFollower(os.path.join(log_dir, "RSDragonwilds.log"), self.tracker,
                                    os.path.join(log_dir, "RSDragonwilds-backup-*.log"))

    def setup(self):
        self.follower.replay_backups()
        self.follower.poll()

    async def observe(self, now):
        self.follower.poll()
        t = self.tracker
        return {"online": sorted(t.online, key=t.online.get), "world": t.world, "last_save": t.last_save,
                "last_leave": t.last_leave, "last_seen": t.last_seen, "run_started": t.started,
                "ready": t.ready, "player_limit": t.player_limit}


class A2SPoller:
    """Steam A2S query with backoff (15 s doubling to 5 min) while the server does not answer."""

    def __init__(self, gid, query):
        self.id, self.query = gid, query
        self.fails, self.next, self.ok = 0, 0.0, None

    async def poll(self, now):
        """The A2S result, or None when not configured, backing off, or the query failed."""
        if not self.query or now < self.next:
            return None
        try:
            res = await a2s.query(self.query["host"], int(self.query["port"]), float(self.query.get("timeout", 2)))
        except a2s.A2SError as ex:
            self.fails += 1
            self.next = now + min(300, 15 * 2 ** min(self.fails, 5))
            if self.ok is not False:
                log.info("%s: A2S query failed (%s)", self.id, ex)
            self.ok = False
            return None
        if self.ok is not True:
            log.info("%s: A2S query answering", self.id)
        self.fails, self.next, self.ok = 0, 0.0, True
        return res


class A2SGame(Game):
    """Any Steam game server that answers A2S (Rust, ARK, ...): players from the query port.
    While the query fails the online count is unknown, so restart and save upload are refused."""

    def __init__(self, gid, cfg):
        super().__init__(gid, cfg)
        if not cfg.get("query"):
            raise ValueError(f"{gid}: kind a2s needs a query: {{host, port}} block")
        self.a2s = A2SPoller(gid, cfg["query"])
        self.last = None

    async def observe(self, now):
        res = await self.a2s.poll(now)
        if res:
            self.last = res
        elif self.a2s.ok is not True:
            self.last = None
        if not self.last:
            return {"online": None}
        info = self.last["info"]
        return {"online": [p["name"] for p in self.last["players"] if p["name"]],
                "player_count": max(len(self.last["players"]), info["players"]),
                "player_limit": info["player_limit"] or None, "world": info.get("map") or None}


class UnrealGame(Game):
    """Any Unreal Engine dedicated server that writes the stock LogNet join/leave lines to a log file.
    Optional: rotated-log glob, game-specific world/save/ready log markers, a world-save folder for the
    last-save time, and an A2S query that is preferred for the player list whenever the server answers it."""

    tracks_runs = True

    def __init__(self, gid, cfg):
        super().__init__(gid, cfg)
        if not cfg.get("log_file"):
            raise ValueError(f"{gid}: kind unreal needs log_file")
        markers = cfg.get("log_markers") or {}
        self.tracker = UnrealTracker(markers.get("world"), markers.get("save"), markers.get("ready"))
        self.follower = LogFollower(cfg["log_file"], self.tracker, cfg.get("log_backups"))
        self.save_dir = cfg.get("save_dir")
        self.a2s = A2SPoller(gid, cfg.get("query"))

    def setup(self):
        self.follower.replay_backups()
        self.follower.poll()

    def newest_save(self, world):
        """Newest *.sav in save_dir/<world> (or save_dir itself when no world is known)."""
        if not self.save_dir:
            return None
        try:
            with os.scandir(os.path.join(self.save_dir, world) if world else self.save_dir) as it:
                times = [e.stat().st_mtime for e in it if e.name.endswith(".sav") and e.is_file()]
        except OSError:
            return None
        return max(times) if times else None

    async def observe(self, now):
        self.follower.poll()
        t = self.tracker
        world = t.world or self.cfg.get("world")
        saves = [x for x in (t.last_save, self.newest_save(world)) if x]
        obs = {"online": sorted(t.online, key=t.online.get), "world": world,
               "last_save": max(saves) if saves else None, "last_leave": t.last_leave,
               "last_seen": t.last_seen, "run_started": t.started, "ready": t.ready, "player_limit": None}
        res = await self.a2s.poll(now)   # preferred when the server answers; the log otherwise
        if res:
            obs["online"] = [p["name"] for p in res["players"] if p["name"]]
            obs["player_count"] = max(len(res["players"]), res["info"]["players"])
            obs["player_limit"] = res["info"]["player_limit"] or None
            obs["ready"] = True
        return obs


class FileGame(Game):
    """Test/demo kind: players/save state from a JSON file {"online": [...], "last_save": ts, "last_leave": ts}.
    Whoever can write that file decides who is "online" (and so whether restart/upload are allowed)."""

    async def observe(self, now):
        try:
            with open(self.cfg["state_file"]) as f:
                d = json.load(f)
        except (OSError, ValueError, KeyError):
            return {"online": None}
        return {"online": list(d.get("online") or []), "last_save": d.get("last_save"),
                "last_leave": d.get("last_leave"), "last_seen": d.get("last_leave"), "world": d.get("world")}


# "file" is a test/demo kind (players from a JSON file); see test-stack/.
KINDS = {"container": Game, "a2s": A2SGame, "dragonwilds": DragonwildsGame, "unreal": UnrealGame,
         "file": FileGame}


def make_game(gid, cfg):
    if not cfg.get("enabled", True):
        return Game(gid, cfg)
    kind = cfg.get("kind", "container")
    if kind not in KINDS:
        raise ValueError(f"{gid}: kind must be one of {sorted(KINDS)}")
    return KINDS[kind](gid, cfg)


# ------------------------------------------------------------------ public IP
class PublicIP:
    def __init__(self, session, url, ttl_s=300, clock=time.monotonic):
        self.session, self.url, self.ttl_s, self.clock = session, url, ttl_s, clock
        self.value, self.at = None, None
        self.lock = asyncio.Lock()

    async def get(self):
        async with self.lock:
            if self.value and self.clock() - self.at < self.ttl_s:
                return self.value
            try:
                async with self.session.get(self.url, timeout=aiohttp.ClientTimeout(total=6)) as r:
                    text = (await r.text()).strip()
                ip = str(ipaddress.ip_address(text))
                if ip != self.value:
                    log.info("public IP looked up")
                self.value, self.at = ip, self.clock()
            except (aiohttp.ClientError, TimeoutError, ValueError) as ex:
                if not self.value:
                    raise LookupError(type(ex).__name__) from None
                log.warning("public IP lookup failed (%s); using cached value", type(ex).__name__)
            return self.value


# ------------------------------------------------------------------ agent
class Agent:
    def __init__(self, cfg, docker, public_ip, clock=time.time):
        self.cfg, self.docker, self.public_ip, self.clock = cfg, docker, public_ip, clock
        self.games = {gid: make_game(gid, g or {}) for gid, g in (cfg.get("games") or {}).items()}
        self.poll_s = float(cfg.get("poll_seconds", 15))
        self.connect_host = cfg.get("connect_host")
        self.lookup_public_ip = cfg.get("connect_lookup_public_ip") is True
        self.started_at = clock()

    def setup(self):
        for g in self.games.values():
            if g.enabled:
                try:
                    g.setup()
                except Exception as ex:   # noqa: BLE001
                    log.warning("%s: setup failed: %s", g.id, type(ex).__name__)

    async def refresh(self, g):
        now = self.clock()
        if not g.enabled:
            g.obs = {"cstate": "down", "state": "down", "online": []}
            g.view = self.view(g, now)
            return g.view
        started = None
        try:
            info = await self.docker.inspect(g.container)
            cstate = container_state(info)
            if info is not None:
                started = parse_iso((info.get("State") or {}).get("StartedAt"))
        except DockerError as ex:
            log.warning("%s: %s", g.id, ex)
            cstate = "unknown"
        try:
            obs = await g.observe(now)
        except Exception as ex:   # noqa: BLE001
            log.warning("%s: observe failed: %s", g.id, type(ex).__name__)
            obs = {"online": None}
        alive = cstate in ("running", "paused", "booting")
        run_started = obs.get("run_started")
        current_run = not g.tracks_runs or (run_started is not None and started is not None
                                            and run_started >= started - 30)
        state = cstate
        if (cstate == "running" and g.tracks_runs and not (current_run and obs.get("ready"))
                and started is not None and now - started < g.start_grace_s):
            state = "booting"
        online = obs.get("online")
        count = None if online is None else obs.get("player_count", len(online))
        if cstate in ("stopped", "down") or (alive and not current_run):
            online, count = [], 0
        g.obs = dict(obs, cstate=cstate, state=state, online=online, player_count=count,
                     started=started if alive else None, run_started=run_started if current_run else None)
        g.view = self.view(g, now)
        return g.view

    def view(self, g, now):
        o = g.obs
        online = o.get("online") or []
        count = o.get("player_count") or 0
        state = o.get("state", "unknown")
        started = o.get("started")
        return {
            "key": g.id,
            "title": g.name,
            "status": state,
            "world": o.get("world") or None,
            "players": {"online": count, "limit": o.get("player_limit") or g.player_limit, "names": list(online)},
            "uptime_seconds": int(now - started) if started else None,
            "last_saved_at": _int(o.get("last_save")),
            "last_active_at": int(now) if count else _int(o.get("last_seen")),
            "actions": {"start": g.enabled and state in ("paused", "stopped"), "save": g.save is not None},
            "checked_at": int(now),
            "clock_pauses_when_empty": g.clock_pauses_when_empty,
        }

    async def refresh_all(self):
        await asyncio.gather(*(self.refresh(g) for g in self.games.values()))

    def servers_payload(self):
        now = self.clock()
        return {"as_of": int(now), "servers": [g.view or self.view(g, now) for g in self.games.values()]}

    async def idle_check(self, g):
        if not g.enabled or g.idle_action == "none":
            return
        decision = self._decide(g)
        if not decision:
            return
        async with g.lock:
            await self.refresh(g)           # re-observe right before acting
            decision = self._decide(g)
            if not decision:
                return
            action = "pause" if decision == "freeze" else "stop"
            log.info("%s: idle %g min with a save after the last leave -> %s", g.id, g.idle_minutes, decision)
            try:
                await self.docker.action(g.container, action, g.stop_timeout_s if action == "stop" else None)
            except DockerError as ex:
                log.warning("%s: idle %s failed: %s", g.id, decision, ex)
            await self.refresh(g)

    def _decide(self, g):
        o, now = g.obs, self.clock()
        marks = [x for x in (o.get("last_leave"), o.get("run_started"), o.get("started"), g.last_resumed,
                             self.started_at) if x]
        return idle.decide(g.idle_action, g.idle_minutes, o.get("state"), o.get("player_count"),
                           max(marks) if marks else None, o.get("last_leave"), o.get("last_save"), now)

    async def run(self):
        while True:
            await asyncio.sleep(self.poll_s)
            for g in self.games.values():
                try:
                    if not g.lock.locked():
                        await self.refresh(g)
                    await self.idle_check(g)
                except Exception:   # noqa: BLE001
                    log.exception("%s: poll failed", g.id)

    # ---- actions (caller has checked the password)
    async def start(self, g):
        async with g.lock:
            await self.refresh(g)
            cs = g.obs["cstate"]
            if cs == "paused":
                await self.docker.action(g.container, "unpause")
            elif cs == "stopped":
                await self.docker.action(g.container, "start")
            elif cs not in ("running", "booting"):
                return 503, {"ok": False, "error": "not_controllable"}
            if cs in ("paused", "stopped"):
                g.last_resumed = self.clock()
                log.info("%s: started (%s)", g.id, "unpause" if cs == "paused" else "start")
            await self.refresh(g)
            return 200, {"ok": True, "status": g.view["status"]}

    def _in_use(self, o):
        """None when nobody is connected, else the 409 error (count unknown or players connected)."""
        count = o.get("player_count")
        if count is None:
            return 409, {"ok": False, "error": "player_count_unknown"}
        if count:
            return 409, {"ok": False, "error": "server_in_use", "players": count}
        return None

    async def reboot(self, g):
        async with g.lock:
            now = self.clock()
            if g.last_restart and now - g.last_restart < g.restart_min_interval_s:
                return 429, {"ok": False, "error": "too_soon",
                             "retry_in_seconds": int(g.restart_min_interval_s - (now - g.last_restart)) + 1}
            await self.refresh(g)
            o = g.obs
            if o["cstate"] not in ("running", "paused", "booting", "stopped"):
                return 503, {"ok": False, "error": "not_controllable"}
            if (busy := self._in_use(o)) is not None:
                return busy
            if o["cstate"] == "paused":
                await self.docker.action(g.container, "unpause")
            if o["cstate"] == "stopped":
                await self.docker.action(g.container, "start")
            else:
                await self.docker.action(g.container, "restart", g.restart_timeout_s)
            g.last_restart = g.last_resumed = self.clock()
            log.info("%s: rebooted", g.id)
            await self.refresh(g)
            return 200, {"ok": True, "status": g.view["status"]}

    def upload_wait(self, g):
        """Seconds until another save upload is allowed for `g` (0 when allowed now)."""
        if not g.last_upload:
            return 0
        return max(0.0, g.save.min_interval_s - (self.clock() - g.last_upload))

    async def save_upload(self, g, tmp):
        """Swap in the uploaded save (already validated, at `tmp`). Only with nobody connected."""
        async with g.lock:
            if (wait := self.upload_wait(g)) > 0:
                return 429, {"ok": False, "error": "too_soon", "retry_in_seconds": int(wait) + 1}
            await self.refresh(g)
            o = g.obs
            cs = o["cstate"]
            if cs not in ("running", "paused", "booting", "stopped"):
                return 503, {"ok": False, "error": "not_controllable"}
            if (busy := self._in_use(o)) is not None:
                return busy
            was_up = cs != "stopped"
            if cs == "paused":
                await self.docker.action(g.container, "unpause")
            if was_up:
                # Graceful stop: the game writes its final save into the old file, which then gets backed up.
                await self.docker.action(g.container, "stop", g.stop_timeout_s)
            try:
                backup = await asyncio.to_thread(g.save.replace, tmp)
            finally:
                if was_up:
                    await self.docker.action(g.container, "start")
                    g.last_resumed = self.clock()
            g.last_upload = self.clock()
            log.info("%s: save replaced (old save backed up as %s)", g.id, backup)
            await self.refresh(g)
            return 200, {"ok": True, "status": g.view["status"], "backup_name": backup}

    async def join_info(self, g):
        host = g.connect_host or self.connect_host
        if not host:
            if not self.lookup_public_ip:   # never hand out this machine's IP unless explicitly opted in
                log.warning("%s join-info: no connect_host set (and connect_lookup_public_ip is off)", g.id)
                return 503, {"ok": False, "error": "join_host_not_set"}
            try:
                host = await self.public_ip.get()
            except LookupError:
                return 503, {"ok": False, "error": "host_lookup_failed"}
        return 200, {"ok": True, "host": host, "port": g.port}


def _int(x):
    return None if x is None else int(x)


# ------------------------------------------------------------------ HTTP
CLIENT_IP = re.compile(r"[0-9A-Fa-f:.]{2,45}")
PASSWORD_HEADER = "X-Server-Password"
ACTIONS = {"start": "start", "reboot": "reboot", "join-info": "join_info"}


def client_ip(request):
    v = request.headers.get("X-Client-IP", "").strip()
    return v if CLIENT_IP.fullmatch(v) else "-"


def limiter_key(request):
    """Who the per-client limiter counts: the visitor address the backend passes in X-Client-IP, else the
    TCP peer (which is the backend itself, so then every visitor shares one bucket). IPv6 clients are
    counted per /64, since one host usually controls a whole /64."""
    v = client_ip(request)
    return client_bucket(v if v != "-" else (request.remote or "-"))


def jr(status, body, headers=None):
    return web.json_response(body, status=status, headers=headers)


SAVE_ERRORS = {"save_missing": 404, "save_in_progress": 409, "save_read_failed": 500}
CHUNK = 256 * 1024
MAX_PARTS = 8


def attachment(name):
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip() or "save.sav"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{urllib.parse.quote(name)}'


def make_app(agent, token, limiter):
    @web.middleware
    async def middleware(request, handler):
        t0 = time.monotonic()
        if not check_bearer(request.headers.get("Authorization"), token):
            resp = jr(401, {"ok": False, "error": "invalid_token"}, {"WWW-Authenticate": "Bearer"})
        else:
            try:
                resp = await handler(request)
            except web.HTTPException as ex:
                resp = jr(ex.status, {"ok": False, "error": ex.reason.lower().replace(" ", "_")})
            except DockerError as ex:
                log.warning("docker: %s", ex)
                resp = jr(502, {"ok": False, "error": "engine_error"})
            except SaveError as ex:
                log.warning("save: %s", ex)
                resp = jr(SAVE_ERRORS.get(ex.code, 500), {"ok": False, "error": ex.code})
            except Exception:   # noqa: BLE001
                log.exception("handler failed")
                resp = jr(500, {"ok": False, "error": "internal"})
        if not (request.path == "/health" and request.remote in ("127.0.0.1", "::1")):
            log.info("%s %s %d client=%s %dms", request.method, request.path[:80], resp.status,
                     client_ip(request), (time.monotonic() - t0) * 1000)
        return resp

    async def health(request):
        return jr(200, {"ok": True})

    async def servers(request):
        return jr(200, agent.servers_payload())

    def find_server(request, need_save=False):
        """(game, None) or (None, error response): unknown/disabled server, no save slot, lockout."""
        g = agent.games.get(request.match_info["key"])
        if g is None:
            return None, jr(404, {"ok": False, "error": "no_such_server"})
        if not g.enabled:
            return None, jr(409, {"ok": False, "error": "server_disabled"})
        if need_save and g.save is None:
            return None, jr(404, {"ok": False, "error": "save_missing"})
        locked = limiter.locked_for(limiter_key(request))
        if locked:
            return None, jr(429, {"ok": False, "error": "locked_out", "retry_in_seconds": int(locked) + 1},
                            {"Retry-After": str(int(locked) + 1)})
        return g, None

    def check_password(request, g, act, for_save=False):
        """None when the X-Server-Password header is right, else the error response. Save routes use the
        server's save_password instead of the join password when one is configured."""
        spec = g.save_password if for_save and g.save_password is not None else g.cfg.get("password")
        try:
            expected = get_password(spec)
        except PasswordUnavailable as ex:
            log.warning("%s: %s password unavailable (%s)", g.id, "save" if spec is g.save_password else "join", ex)
            return jr(503, {"ok": False, "error": "password_not_set"})
        if not password_matches(request.headers.get(PASSWORD_HEADER), expected):
            tripped = limiter.record_failure(limiter_key(request))
            log.info("%s %s: bad password client=%s%s", g.id, act, client_ip(request),
                     f" -> {tripped} lockout" if tripped else "")
            return jr(401, {"ok": False, "error": "wrong_password"})
        log.info("%s %s: password ok client=%s", g.id, act, client_ip(request))
        return None

    async def action(request):
        act = request.match_info["action"]
        g, err = find_server(request)
        if err is not None:
            return err
        if (err := check_password(request, g, act)) is not None:
            return err
        status, out = await getattr(agent, ACTIONS[act])(g)
        return jr(status, out)

    async def save_download(request):
        g, err = find_server(request, need_save=True)
        if err is not None:
            return err
        if (err := check_password(request, g, "save-download", for_save=True)) is not None:
            return err
        f, st = await asyncio.to_thread(g.save.open_stable)
        try:
            resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream",
                                               "Content-Disposition": attachment(g.save.file),
                                               "X-Save-Modified": str(int(st.st_mtime)),
                                               "Cache-Control": "no-store"})
            resp.content_length = st.st_size
            await resp.prepare(request)
            left = st.st_size
            while left > 0:
                chunk = await asyncio.to_thread(f.read, min(CHUNK, left))
                if not chunk or (len(chunk) >= left and g.save.changed(f, st)):
                    break   # changed while streaming: hold back the end so the client sees a short body
                left -= len(chunk)
                await resp.write(chunk)
            if left > 0:
                log.warning("%s: save changed during download; aborted client=%s", g.id, client_ip(request))
                if request.transport is not None:
                    request.transport.close()
                return resp
            await resp.write_eof()
            log.info("%s: save downloaded (%d bytes) client=%s", g.id, st.st_size, client_ip(request))
            return resp
        finally:
            f.close()

    async def body_stream(request):
        """The upload's byte stream: the raw body, or the part named "file" of a multipart body (other
        parts, in any order, are skipped). None when there is no file."""
        if not request.content_type.startswith("multipart/"):
            return request.content
        try:
            reader = await request.multipart()
            for _ in range(MAX_PARTS):
                part = await reader.next()
                if part is None:
                    return None
                if part.name == "file":
                    return part
                await part.release()
        except (ValueError, KeyError, AssertionError, LookupError):
            return None
        return None

    async def read_chunk(stream):
        if isinstance(stream, aiohttp.BodyPartReader):
            return await stream.read_chunk(CHUNK)
        return await stream.read(CHUNK)

    async def save_upload(request):
        g, err = find_server(request, need_save=True)
        if err is not None:
            return err
        if (err := check_password(request, g, "save-upload", for_save=True)) is not None:
            return err
        if (wait := agent.upload_wait(g)) > 0:
            return jr(429, {"ok": False, "error": "too_soon", "retry_in_seconds": int(wait) + 1},
                      {"Retry-After": str(int(wait) + 1)})
        stream = await body_stream(request)
        if stream is None:
            return jr(400, {"ok": False, "error": "bad_request"})
        tmp, size, head = g.save.temp_path(), 0, b""
        try:
            with open(tmp, "wb") as f:
                while chunk := await read_chunk(stream):
                    size += len(chunk)
                    if size > g.save.max_bytes:
                        return jr(413, {"ok": False, "error": "save_too_big", "limit_bytes": g.save.max_bytes})
                    if len(head) < 16:
                        head += chunk[:16 - len(head)]
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            if not g.save.valid(head, size):
                log.info("%s: upload rejected, not a save (%d bytes) client=%s", g.id, size, client_ip(request))
                return jr(422, {"ok": False, "error": "invalid_save"})
            log.info("%s: save upload received (%d bytes) client=%s", g.id, size, client_ip(request))
            status, out = await agent.save_upload(g, tmp)
            return jr(status, out)
        finally:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass

    app = web.Application(middlewares=[middleware], client_max_size=16 * 1024)
    app.router.add_get("/health", health)
    app.router.add_get("/servers", servers)
    app.router.add_post(r"/servers/{key}/{action:start|reboot|join-info}", action)
    app.router.add_get("/servers/{key}/save", save_download)
    app.router.add_put("/servers/{key}/save", save_upload)
    return app


# ------------------------------------------------------------------ main
def load_config(path):
    with open(path) as f:
        return yaml.safe_load(f) or {}


async def amain():
    cfg = load_config(os.environ.get("GAME_AGENT_CONFIG", "/config/config.yaml"))
    token = os.environ.get("GAME_AGENT_TOKEN", "").strip()
    if len(token) < 16:
        log.error("GAME_AGENT_TOKEN missing or too short; refusing to start")
        sys.exit(2)
    limiter = limiter_from_config(cfg.get("limiter"))
    session = aiohttp.ClientSession()
    docker = DockerClient(cfg.get("docker_url", "http://dockerproxy:2375"), session)
    pip = cfg.get("public_ip") or {}
    agent = Agent(cfg, docker, PublicIP(session, pip.get("url", "https://api.ipify.org"),
                                        float(pip.get("cache_s", 300))))
    await asyncio.to_thread(agent.setup)
    await agent.refresh_all()
    runner = web.AppRunner(make_app(agent, token, limiter), access_log=None)
    await runner.setup()
    listen = cfg.get("listen") or {}
    await web.TCPSite(runner, listen.get("host", "0.0.0.0"), int(listen.get("port", 8085))).start()
    log.info("listening; servers: %s", ", ".join(f"{g.id}={g.view['status']}" for g in agent.games.values()))
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    poller = asyncio.create_task(agent.run())
    await stop.wait()
    poller.cancel()
    await runner.cleanup()
    await session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    asyncio.run(amain())
