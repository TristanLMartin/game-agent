"""dw_session.log: a Dragonwilds server log excerpt in the real format, with synthetic player names, ids and addresses."""
import os
import tempfile
import unittest

import _path  # noqa: F401
from logs import DragonwildsTracker, LogFollower, LINE, UnrealTracker, parse_ts

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dw_session.log")
with open(FIXTURE, encoding="utf-8") as _f:
    SESSION = _f.read().splitlines()


def ts(line):
    return parse_ts(LINE.match(line))


def ue(t, msg):
    return f"[2025.03.06-{t}:000][  1]{msg}"


class DragonwildsTrackerTest(unittest.TestCase):
    def feed(self, tracker, lines):
        for line in lines:
            tracker.feed(line)

    def test_real_session_last_leave_and_save(self):
        t = DragonwildsTracker()
        self.feed(t, SESSION)
        self.assertEqual(t.online, {})
        self.assertEqual(t.world, "#1 Example World")
        self.assertEqual(t.last_leave, ts("[2025.03.06-17.47.12:599][239]x"))
        self.assertEqual(t.last_save, ts("[2025.03.06-17.47.12:436][234]x"))
        self.assertLess(t.last_save, t.last_leave)   # the exit save lands just before the leave line
        self.assertEqual(t.last_seen, t.last_leave)
        self.assertFalse(t.ready)

    def test_ready_marker_and_reset_on_new_run(self):
        t = DragonwildsTracker()
        self.feed(t, ["﻿Log file open, 03/06/25 08:10:44",
                      ue("08.10.52", "LogDomMatcherSession: START SESSION - Success")])
        self.assertTrue(t.ready)
        self.assertEqual(t.started, ts(ue("08.10.44", "")))
        t.feed("Log file open, 03/06/25 09:00:00")
        self.assertFalse(t.ready)
        self.assertIsNone(t.last_leave)

    def test_end_run_counts_as_leave(self):
        t = DragonwildsTracker()
        self.feed(t, SESSION[:12])
        self.assertEqual(list(t.online), ["Alice"])
        t.feed(ue("18.20.00", "LogPersistence: [DedicatedServer] operator()() : Save completed SUCCESSFULLY (slot: w)"))
        t.end_run()
        self.assertEqual(t.online, {})
        self.assertEqual(t.last_leave, ts(ue("18.20.00", "")))


class UnrealTrackerTest(unittest.TestCase):
    MARKERS = dict(world=r"LogGame: World loaded: (.+?)\s*$", save="LogGame: Autosave finished",
                   ready="LogGame: Server ready, invite code:")

    LINES = [
        "Log file open, 03/06/25 10:00:00",
        ue("10.00.01", "LogGame: World loaded: Riverside"),
        ue("10.00.03", "LogGame: Server ready, invite code: ABCDE"),
        ue("10.05.00", "LogNet: Login request: ?Password=REDACTED?Name=Alice userId: EOS:0002aaa platform: EOS"),
        ue("10.05.02", "LogNet: Join succeeded: Alice"),
        ue("10.06.00", "LogNet: Login request: ?Name=Bob%20B userId: EOS:0002bbb platform: EOS"),
        ue("10.06.02", "LogNet: Join succeeded: Bob B"),
        ue("10.10.00", "LogGame: Autosave finished"),
        ue("10.20.00", "LogNet: UNetConnection::Close: [UNetConnection] RemoteAddr: 203.0.113.7:7777, Name: IpConnection_1, "
                       "Driver: Name:GameNetDriver, IsServer: YES, PC: BP_PC_C_1, Owner: BP_PC_C_1, UniqueId: EOS:0002aaa, Channels: 9"),
        ue("10.20.01", "LogNet: UNetConnection::Close: [UNetConnection] RemoteAddr: 203.0.113.7:7777, Name: IpConnection_1, "
                       "Driver: Name:GameNetDriver, IsServer: YES, PC: NULL, Owner: NULL, UniqueId: EOS:0002aaa, Channels: 9"),
        ue("10.21.00", "LogNet: UNetConnection::Close: [UNetConnection] RemoteAddr: 203.0.113.9:7777, Name: IpConnection_2, "
                       "Driver: Name:GameNetDriver, IsServer: YES, PC: NULL, Owner: NULL, UniqueId: INVALID, Channels: 2"),
    ]

    def test_join_leave_save(self):
        t = UnrealTracker(**self.MARKERS)
        for line in self.LINES:
            t.feed(line)
        self.assertEqual(list(t.online), ["Bob B"])
        self.assertEqual(t.world, "Riverside")
        self.assertTrue(t.ready)
        self.assertEqual(t.last_leave, ts(ue("10.20.00", "")))
        self.assertEqual(t.last_save, ts(ue("10.10.00", "")))
        self.assertFalse(any("ABCDE" in str(v) for v in vars(t).values()))

    def test_without_markers_only_players(self):
        t = UnrealTracker()
        t.feed(self.LINES[0])
        self.assertFalse(t.ready)
        for line in self.LINES[1:]:
            t.feed(line)
        self.assertEqual(list(t.online), ["Bob B"])
        self.assertTrue(t.ready)   # no ready marker: ready once the log has a timestamped line
        self.assertIsNone(t.world)
        self.assertIsNone(t.last_save)

    def test_new_run_clears_players(self):
        t = UnrealTracker(**self.MARKERS)
        for line in self.LINES:
            t.feed(line)
        t.end_run()
        t.feed("Log file open, 03/06/25 12:00:00")
        self.assertEqual(t.online, {})
        self.assertFalse(t.ready)
        self.assertEqual(t.last_seen, ts(ue("10.21.00", "")))


class FollowerTest(unittest.TestCase):
    def test_rotation_starts_new_run(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "Game.log")
            with open(path, "w") as f:
                f.write("Log file open, 03/06/25 10:00:00\n"
                        + ue("10.00.01", "LogNet: Login request: ?Name=Alice userId: EOS:1 platform: EOS") + "\n"
                        + ue("10.00.02", "LogNet: Join succeeded: Alice") + "\n")
            t = UnrealTracker(save="LogGame: Autosave finished")
            fol = LogFollower(path, t, os.path.join(d, "Game-backup-*.log"))
            fol.poll()
            self.assertEqual(list(t.online), ["Alice"])
            with open(path, "a") as f:
                f.write(ue("10.00.05", "LogGame: Autosave finished") + "\n" + ue("10.00.06", "partial"))
            fol.poll()
            self.assertEqual(t.last_save, ts(ue("10.00.05", "")))
            os.rename(path, os.path.join(d, "Game-backup-1.log"))
            with open(path, "w") as f:
                f.write("Log file open, 03/06/25 11:00:00\n")
            fol.poll()
            self.assertEqual(t.online, {})
            self.assertEqual(t.started, ts(ue("11.00.00", "")))
            self.assertEqual(t.last_leave, None)
            self.assertEqual(t.last_seen, ts(ue("10.00.05", "")))

            t2 = UnrealTracker(save="LogGame: Autosave finished")
            fol2 = LogFollower(path, t2, os.path.join(d, "Game-backup-*.log"))
            fol2.replay_backups()
            fol2.poll()
            self.assertEqual(t2.online, {})
            self.assertEqual(t2.last_seen, ts(ue("10.00.06", "")))   # replay also reads the unterminated last line


if __name__ == "__main__":
    unittest.main()
