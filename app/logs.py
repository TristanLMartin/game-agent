"""Unreal Engine server-log followers. Raw lines never leave this module: they carry join passwords and IPs.

Dragonwilds parsing is dwstatus.Tracker (vendored from the dragonwilds-status project); this adds the
last-leave time, the "session ready" marker and activity that survives server restarts.
"""
import glob
import os
import re
from urllib.parse import unquote

import dwstatus

LINE = dwstatus.LINE
parse_ts = dwstatus.parse_ts


class LogFollower:
    """Tails one log file; a new file (inode change / shrink) means the server restarted."""

    def __init__(self, path, tracker, backups_glob=None):
        self.path, self.t, self.backups_glob = path, tracker, backups_glob
        self.f, self.ino, self.buf = None, None, b""

    def replay_backups(self):
        """Feed rotated logs (oldest first) so activity from earlier runs is known."""
        if not self.backups_glob:
            return
        for p in sorted(glob.glob(self.backups_glob)):
            try:
                with open(p, "rb") as f:
                    for line in f:
                        self.t.feed(line.decode("utf-8", "replace"))
            except OSError:
                continue
            self.t.end_run()
        self.t.reset(None)

    def _open(self):
        try:
            f = open(self.path, "rb")
        except OSError:
            return False
        self.f, self.ino, self.buf = f, os.fstat(f.fileno()).st_ino, b""
        return True

    def _drain(self):
        while True:
            chunk = self.f.read(1 << 20)
            if not chunk:
                return
            self.buf += chunk
            *lines, self.buf = self.buf.split(b"\n")
            for line in lines:
                self.t.feed(line.decode("utf-8", "replace"))

    def poll(self):
        if self.f is None:
            if not self._open():
                return
            self.t.reset(None)
        self._drain()
        try:
            st = os.stat(self.path)
        except OSError:
            return   # mid-rotation
        if st.st_ino != self.ino or st.st_size < self.f.tell():
            self._drain()
            self.t.end_run()
            self.f.close()
            self.f = None
            if self._open():
                self.t.reset(None)
                self._drain()


class DragonwildsTracker(dwstatus.Tracker):
    READY = "LogDomMatcherSession: START SESSION - Success"

    def __init__(self):
        self.last_seen = None   # survives restarts: latest join/leave seen in any replayed run
        self.generation = 0
        super().__init__(dwstatus.History())

    def reset(self, started):
        super().reset(started)
        self.last_leave = None
        self.ready = False
        self.generation += 1

    def feed(self, line):
        before, gen = len(self.online), self.generation
        super().feed(line)
        if self.generation != gen:
            return
        if len(self.online) != before:
            self.last_seen = self.last_ts
            if len(self.online) < before:
                self.last_leave = self.last_ts
        if self.READY in line:
            self.ready = True
        if len(self.history.sessions) > 50:
            del self.history.sessions[:-50]

    def end_run(self):
        if self.online:
            self.last_leave = self.last_seen = self.last_ts
        super().end_run()


class UnrealTracker:
    """Any Unreal Engine dedicated server, from the stock UE LogNet lines: Login request (name + userId),
    Join succeeded, UNetConnection::Close (UniqueId). Same interface as DragonwildsTracker.

    Game-specific lines are optional: `world` is a regex whose first group is the world name, `save` and
    `ready` are substrings marking a finished save and "server ready". Without a `ready` marker the server
    counts as ready once its log has a timestamped line. Only the match is used; lines are never kept."""

    LOGIN = re.compile(r"LogNet: Login request: .*?[?]Name=([^?\s]*).*?\buserId: (\S+)")
    JOINED = re.compile(r"LogNet: Join succeeded: (.+?)\s*$")
    CLOSE = re.compile(r"LogNet: UNetConnection::Close: .*?\bUniqueId: ([^,\s]+)")

    def __init__(self, world=None, save=None, ready=None):
        self.world_re = re.compile(world) if world else None
        self.save_marker, self.ready_marker = save or None, ready or None
        self.last_seen = None
        self.reset(None)

    def reset(self, started):
        self.started, self.last_ts = started, started
        self.online, self.ids, self.pending = {}, {}, []
        self.world = self.last_save = self.last_leave = None
        self.ready = False
        self.player_limit = None

    def feed(self, line):
        line = line.rstrip("\r\n").lstrip("﻿")
        m = LINE.match(line)
        if not m:
            t = dwstatus.open_ts(line)
            if t is not None:
                self.reset(t)
            return
        ts, msg = parse_ts(m), m.group(8)
        self.last_ts = ts
        if self.started is None:
            self.started = ts
        if self.ready_marker is None:
            self.ready = True
        if (lg := self.LOGIN.search(msg)):
            self.pending.append((lg.group(2), unquote(lg.group(1))))
            del self.pending[:-16]
        elif (j := self.JOINED.search(msg)):
            name = j.group(1)
            match = next((p for p in self.pending if p[1] == name), self.pending[0] if self.pending else None)
            if match:
                self.pending.remove(match)
                self.ids[match[0]] = name
            if name not in self.online:
                self.online[name] = ts
                self.last_seen = ts
        elif (c := self.CLOSE.search(msg)):
            uid = c.group(1)
            self.pending = [p for p in self.pending if p[0] != uid]
            name = self.ids.pop(uid, None)
            if name is not None and self.online.pop(name, None) is not None:
                self.last_leave = self.last_seen = ts
        elif self.save_marker and self.save_marker in msg:
            self.last_save = ts
        elif self.ready_marker and self.ready_marker in msg:
            self.ready = True
        elif self.world_re and (w := self.world_re.search(msg)):
            self.world = w.group(1)

    def end_run(self):
        if self.online:
            self.last_leave = self.last_seen = self.last_ts
        self.online.clear()
        self.ids.clear()
        self.pending.clear()
