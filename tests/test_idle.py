import unittest

import _path  # noqa: F401
from idle import decide

NOW = 100_000.0
BASE = dict(action="freeze", idle_minutes=30, state="running", player_count=0,
            empty_since=NOW - 31 * 60, last_leave=NOW - 31 * 60, last_save=NOW - 26 * 60, now=NOW)


def d(**kw):
    return decide(**dict(BASE, **kw))


class IdleDecisionTest(unittest.TestCase):
    def test_acts_when_idle_long_enough_and_saved_after_leave(self):
        self.assertEqual(d(), "freeze")
        self.assertEqual(d(action="stop"), "stop")

    def test_none_action_never_acts(self):
        self.assertIsNone(d(action="none"))
        self.assertIsNone(d(action="bogus"))

    def test_never_acts_with_players_or_unknown_count(self):
        self.assertIsNone(d(player_count=1))
        self.assertIsNone(d(player_count=None))

    def test_waits_for_idle_minutes(self):
        self.assertIsNone(d(empty_since=NOW - 29 * 60))
        self.assertEqual(d(empty_since=NOW - 30 * 60), "freeze")
        self.assertIsNone(d(empty_since=None))

    def test_needs_save_newer_than_last_leave(self):
        self.assertIsNone(d(last_save=BASE["last_leave"]))
        self.assertIsNone(d(last_save=BASE["last_leave"] - 1))
        self.assertIsNone(d(last_save=None))

    def test_no_leave_yet_still_needs_a_save(self):
        self.assertEqual(d(last_leave=None), "freeze")
        self.assertIsNone(d(last_leave=None, last_save=None))

    def test_only_from_running(self):
        for state in ("paused", "stopped", "booting", "down", "unknown", None):
            self.assertIsNone(d(state=state), state)


if __name__ == "__main__":
    unittest.main()
