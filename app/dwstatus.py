"""RuneScape: Dragonwilds server-log parsing, vendored from the companion dragonwilds-status project
(only the parser and session history; its HTTP server, Docker and Steam parts are not used here).

Raw log lines contain the join password and player IPs; nothing in here exposes them.
"""
import calendar
import json
import os
import re

KEEP_SESSIONS = 3000

# ------------------------------------------------------------------ log format
LINE = re.compile(r"^\[(\d{4})\.(\d\d)\.(\d\d)-(\d\d)\.(\d\d)\.(\d\d):(\d{3})\]\[\s*\d+\](.*)$")
OPEN = re.compile(r"Log file open, (\d\d)/(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d)")
# Joins name the *character*; leaves name the *account* (e.g. character "Bob", account "bob_account"),
# so the two are matched on the EOS account id they both carry.
JOIN = re.compile(r"LogDominionPlayerControllerBase: PlayerChar entered world \[Account\[(?:XP:)?([^\]]*)\] Character Name\[(.*?)\] Guid\[")
LEAVE = re.compile(r"LogDomMatcherSession: Player Removed from session \[([^\]]*)\]-\[(.*)\]\s*$")
CLEAN_EXIT = re.compile(r"RequestGameExit : Server saving World and Player state for Account\[[^\]]*\] Character Name\[(.*?)\] Guid\[")
WORLD = re.compile(r"LogDomServerGameMode: Loading configured world \[(.*?)\]")
VERSION = re.compile(r"IsNetworkCompatibleOverride: LocalVersion = (\d+)")
MAXP = re.compile(r"Maximum allowed player number by this build is (\d+)")
SAVED = "Save completed SUCCESSFULLY"
PAUSED = "LogDomGameMode: Requested pausing"
UNPAUSED = "LogDomGameMode: Requested unpausing"


def parse_ts(m):
    y, mo, d, h, mi, s, ms = (int(x) for x in m.groups()[:7])
    return calendar.timegm((y, mo, d, h, mi, s)) + ms / 1000   # log times are UTC


def open_ts(line):
    m = OPEN.search(line)
    if not m:
        return None
    mo, d, y, h, mi, s = (int(x) for x in m.groups())
    return float(calendar.timegm((2000 + y, mo, d, h, mi, s)))


# ------------------------------------------------------------------ history (persisted)
class History:
    """Finished sessions, deduped by (name, start) so replaying a log never double-counts."""

    def __init__(self, path=None):
        self.path = path
        self.sessions, self.peak = [], {"n": 0, "at": None}
        if path:
            try:
                with open(path) as f:
                    d = json.load(f)
                self.sessions, self.peak = d.get("sessions", []), d.get("peak") or self.peak
            except (OSError, ValueError):
                pass
        self.keys = {(s["name"], s["start"]) for s in self.sessions}
        self.dirty = False

    def add(self, name, start, end, how):
        if (name, start) in self.keys:
            return False
        self.keys.add((name, start))
        self.sessions.append({"name": name, "start": start, "end": end, "how": how})
        self.sessions.sort(key=lambda s: s["start"])
        del self.sessions[:-KEEP_SESSIONS]
        self.dirty = True
        return True

    def note_peak(self, n, at):
        if n > self.peak["n"]:
            self.peak = {"n": n, "at": at}
            self.dirty = True

    def save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"sessions": self.sessions, "peak": self.peak}, f)
        os.replace(tmp, self.path)
        self.dirty = False


# ------------------------------------------------------------------ state from log lines
class Tracker:
    """Feeds on log lines of one server run at a time."""

    def __init__(self, history):
        self.history = history
        self.reset(None)

    def reset(self, started):
        self.started = started
        self.online = {}          # character name -> join ts
        self.ids = {}             # EOS account id -> character name, for whoever is online
        self.clean = set()        # names that logged out from the menu (vs dropped)
        self.world = self.version = self.player_limit = None
        self.last_save, self.saves, self.paused, self.last_ts = None, 0, None, started

    def feed(self, line):
        line = line.rstrip("\r\n").lstrip("﻿")
        m = LINE.match(line)
        if not m:
            t = open_ts(line)
            if t is not None:
                self.reset(t)
            return
        ts, msg = parse_ts(m), m.group(8)
        self.last_ts = ts
        if self.started is None:
            self.started = ts
        if (j := JOIN.search(msg)):
            acct, name = j.groups()
            self.ids[acct] = name
            if name not in self.online:
                self.online[name] = ts
                self.clean.discard(name)
                self.history.note_peak(len(self.online), ts)
        elif (lv := LEAVE.search(msg)):
            name = self.ids.pop(lv.group(1), lv.group(2))
            start = self.online.pop(name, None)
            if start is not None:
                how = "left" if name in self.clean else "dropped"
                self.clean.discard(name)
                self.history.add(name, start, ts, how)
        elif (c := CLEAN_EXIT.search(msg)):
            self.clean.add(c.group(1))
        elif SAVED in msg:
            self.last_save, self.saves = ts, self.saves + 1
        elif msg.startswith(PAUSED):
            self.paused = True
        elif msg.startswith(UNPAUSED):
            self.paused = False
        elif (w := WORLD.search(msg)):
            self.world = w.group(1)
        elif (v := VERSION.search(msg)):
            self.version = int(v.group(1))
        elif (mp := MAXP.search(msg)):
            self.player_limit = int(mp.group(1))

    def end_run(self):
        """The server restarted (new log file): whoever was online got bumped at the last log line."""
        for name, start in self.online.items():
            self.history.add(name, start, max(self.last_ts or start, start), "server restart")
        self.online.clear()
        self.ids.clear()
