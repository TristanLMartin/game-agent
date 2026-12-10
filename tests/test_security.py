import os
import tempfile
import unittest

import _path  # noqa: F401
from security import (LIMITER_DEFAULTS, FailureLimiter, PasswordUnavailable, check_bearer, client_bucket,
                      get_password, limiter_from_config,
                      password_matches, read_compose_env, read_env_file)


class BearerTest(unittest.TestCase):
    def test_accepts_exact_token(self):
        self.assertTrue(check_bearer("Bearer s3cret-token-value", "s3cret-token-value"))
        self.assertTrue(check_bearer("bearer s3cret-token-value", "s3cret-token-value"))

    def test_rejects_wrong_missing_or_malformed(self):
        for header in (None, "", "Bearer", "Bearer ", "Bearer s3cret", "Basic s3cret-token-value",
                       "s3cret-token-value", "Bearer s3cret-token-valuex"):
            self.assertFalse(check_bearer(header, "s3cret-token-value"), header)

    def test_empty_configured_token_rejects_everything(self):
        self.assertFalse(check_bearer("Bearer ", ""))
        self.assertFalse(check_bearer("Bearer x", None))


class PasswordTest(unittest.TestCase):
    def test_matches(self):
        self.assertTrue(password_matches("hunter2", "hunter2"))
        self.assertTrue(password_matches("pässwörd", "pässwörd"))

    def test_rejects(self):
        for given in ("hunter3", "Hunter2", "hunter22", "", None, 123, ["hunter2"]):
            self.assertFalse(password_matches(given, "hunter2"), given)
        self.assertFalse(password_matches("", ""))
        self.assertFalse(password_matches("x", None))


class PasswordSourceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def write(self, name, text):
        p = os.path.join(self.dir.name, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_env_file(self):
        p = self.write(".env", "# c\nOWNER_ID=abc\nSERVER_PASSWORD=plain\nOTHER='q v'\nexport X=\"dq\"\nC=val # note\n")
        self.assertEqual(read_env_file(p, "SERVER_PASSWORD"), "plain")
        self.assertEqual(read_env_file(p, "OTHER"), "q v")
        self.assertEqual(read_env_file(p, "X"), "dq")
        self.assertEqual(read_env_file(p, "C"), "val")
        self.assertIsNone(read_env_file(p, "MISSING"))

    def test_env_file_last_wins(self):
        p = self.write(".env", "K=one\nK=two\n")
        self.assertEqual(read_env_file(p, "K"), "two")

    def test_env_file_read_at_call_time(self):
        p = self.write(".env", "K=one\n")
        spec = {"env_file": p, "key": "K"}
        self.assertEqual(get_password(spec), "one")
        self.write(".env", "K=changed\n")
        self.assertEqual(get_password(spec), "changed")

    def test_compose_list_and_mapping(self):
        p = self.write("c.yml", "services:\n  a:\n    environment:\n      - Port=7777\n      - JOIN_PASSWORD=pw=x\n"
                                "  b:\n    environment:\n      JOIN_PASSWORD: other\n")
        self.assertEqual(read_compose_env(p, "JOIN_PASSWORD", "a"), "pw=x")
        self.assertEqual(read_compose_env(p, "JOIN_PASSWORD", "b"), "other")
        self.assertIsNone(read_compose_env(p, "Nope", "a"))

    def test_unavailable(self):
        p = self.write(".env", "K=\nP=CHANGE_ME\nV=${SOMETHING}\n")
        for spec in ({"env_file": p, "key": "K"}, {"env_file": p, "key": "P"}, {"env_file": p, "key": "V"},
                     {"env_file": p, "key": "MISSING"}, {"env_file": p + ".nope", "key": "K"},
                     {"value": ""}, {"value": "CHANGE_ME"}, {}, None):
            with self.assertRaises(PasswordUnavailable, msg=spec):
                get_password(spec)

    def test_literal_value(self):
        self.assertEqual(get_password({"value": "lit"}), "lit")

    def test_environment_variable(self):
        os.environ["GA_TEST_JOIN_PW"] = "from env"
        self.addCleanup(os.environ.pop, "GA_TEST_JOIN_PW", None)
        self.assertEqual(get_password({"env": "GA_TEST_JOIN_PW"}), "from env")
        with self.assertRaises(PasswordUnavailable):
            get_password({"env": "GA_TEST_UNSET_VARIABLE"})


class LimiterTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.lim = FailureLimiter(max_failures=3, window_s=600, lockout_s=600, clock=lambda: self.now)

    def test_trips_at_threshold_and_expires(self):
        self.assertFalse(self.lim.record_failure())
        self.assertFalse(self.lim.record_failure())
        self.assertEqual(self.lim.locked_for(), 0)
        self.assertTrue(self.lim.record_failure())
        self.assertEqual(self.lim.locked_for(), 600)
        self.now += 599
        self.assertGreater(self.lim.locked_for(), 0)
        self.now += 1
        self.assertEqual(self.lim.locked_for(), 0)

    def test_old_failures_age_out(self):
        self.lim.record_failure()
        self.lim.record_failure()
        self.now += 600
        self.assertFalse(self.lim.record_failure())
        self.assertEqual(self.lim.locked_for(), 0)

    def test_counter_resets_after_lockout(self):
        for _ in range(3):
            self.lim.record_failure()
        self.now += 600
        self.assertFalse(self.lim.record_failure())
        self.assertEqual(self.lim.locked_for(), 0)


class PerClientLimiterTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.lim = FailureLimiter(max_failures=10, window_s=600, lockout_s=300, clock=lambda: self.now,
                                  per_client_max_failures=3, max_clients=2)

    def test_one_client_locked_others_open(self):
        self.assertIsNone(self.lim.record_failure("198.51.100.1"))
        self.assertIsNone(self.lim.record_failure("198.51.100.1"))
        self.assertEqual(self.lim.record_failure("198.51.100.1"), "client")
        self.assertEqual(self.lim.locked_for("198.51.100.1"), 300)
        self.assertEqual(self.lim.locked_for("198.51.100.2"), 0)
        self.assertEqual(self.lim.locked_for(), 0)
        self.now += 300
        self.assertEqual(self.lim.locked_for("198.51.100.1"), 0)

    def test_global_backstop_across_clients(self):
        for i in range(9):
            self.assertIsNone(self.lim.record_failure(f"198.51.100.{i}"))
        self.assertEqual(self.lim.record_failure("198.51.100.99"), "global")
        self.assertEqual(self.lim.locked_for("203.0.113.1"), 300)

    def test_client_table_is_bounded(self):
        for c in ("a", "b", "c"):
            self.lim.record_failure(c)
        self.assertEqual(list(self.lim.clients), ["b", "c"])

    def test_per_client_can_be_turned_off(self):
        lim = FailureLimiter(max_failures=3, per_client_max_failures=0, clock=lambda: self.now)
        self.assertIsNone(lim.record_failure("x"))
        self.assertIsNone(lim.record_failure("x"))
        self.assertEqual(lim.locked_for("x"), 0)
        self.assertEqual(lim.clients, {})


class DefaultLimiterTest(unittest.TestCase):
    """Out of the box: per-client limiting only; the global backstop is off."""

    def setUp(self):
        self.now = 1000.0

    def check_defaults(self, lim):
        self.assertEqual((lim.per_client_max, lim.max_failures, lim.window_s, lim.lockout_s), (8, 0, 900, 300))
        for _ in range(7):
            self.assertIsNone(lim.record_failure("198.51.100.1"))
        self.assertEqual(lim.record_failure("198.51.100.1"), "client")
        self.assertEqual(lim.locked_for("198.51.100.1"), 300)
        self.assertEqual(lim.locked_for("198.51.100.2"), 0)
        # many wrong guesses spread over many clients never lock anyone else out
        for i in range(500):
            self.assertNotEqual(lim.record_failure(f"203.0.113.{i % 250}/{i}"), "global")
        self.assertEqual(lim.locked_for("198.51.100.2"), 0)
        self.assertEqual(lim.locked_for(), 0)
        self.assertEqual(len(lim.failures), 0)

    def test_class_defaults(self):
        self.check_defaults(FailureLimiter(clock=lambda: self.now))

    def test_config_defaults(self):
        self.check_defaults(limiter_from_config(None, clock=lambda: self.now))
        self.check_defaults(limiter_from_config({}, clock=lambda: self.now))

    def test_defaults_differ_from_the_old_values(self):
        d = LIMITER_DEFAULTS
        self.assertEqual((d["per_client_max_failures"], d["global_max_failures"], d["window_s"], d["lockout_s"]),
                         (8, 0, 900, 300))

    def test_global_backstop_is_opt_in(self):
        lim = limiter_from_config({"global_max_failures": 3}, clock=lambda: self.now)
        lim.record_failure("a")
        lim.record_failure("b")
        self.assertEqual(lim.record_failure("c"), "global")
        self.assertEqual(lim.locked_for("d"), 300)
        # max_failures is accepted as an alias; global_max_failures wins when both are set
        self.assertEqual(limiter_from_config({"max_failures": 5}).max_failures, 5)
        self.assertEqual(limiter_from_config({"max_failures": 5, "global_max_failures": 0}).max_failures, 0)

    def test_config_overrides(self):
        lim = limiter_from_config({"per_client_max_failures": 0, "window_s": 60, "lockout_s": 30,
                                   "max_lockout_s": 120, "strike_reset_s": 600})
        self.assertEqual((lim.per_client_max, lim.window_s, lim.lockout_s, lim.max_lockout_s, lim.strike_reset_s),
                         (0, 60, 30, 120, 600))


class BackoffTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.lim = FailureLimiter(max_failures=100, window_s=600, lockout_s=60, clock=lambda: self.now,
                                  per_client_max_failures=2, max_lockout_s=300, strike_reset_s=3600)

    def trip(self, client="c"):
        self.lim.record_failure(client)
        self.assertEqual(self.lim.record_failure(client), "client")
        left = self.lim.locked_for(client)
        self.now += left
        return left

    def test_lockouts_double_up_to_the_cap(self):
        self.assertEqual([self.trip() for _ in range(5)], [60, 120, 240, 300, 300])

    def test_strikes_reset_after_quiet_period(self):
        self.assertEqual([self.trip() for _ in range(3)], [60, 120, 240])
        self.now += 3601
        self.assertEqual(self.trip(), 60)

    def test_global_backstop_escalates_too(self):
        lim = FailureLimiter(max_failures=2, lockout_s=10, max_lockout_s=1000, clock=lambda: self.now)
        lengths = []
        for _ in range(3):
            lim.record_failure()
            self.assertEqual(lim.record_failure(), "global")
            lengths.append(lim.locked_for())
            self.now += lengths[-1]
        self.assertEqual(lengths, [10, 20, 40])


class ClientBucketTest(unittest.TestCase):
    def test_buckets(self):
        self.assertEqual(client_bucket("198.51.100.7"), "198.51.100.7")
        self.assertEqual(client_bucket("2001:db8:1:2::1"), "2001:db8:1:2::/64")
        self.assertEqual(client_bucket("2001:db8:1:2:aaaa:bbbb:cccc:dddd"), "2001:db8:1:2::/64")
        self.assertNotEqual(client_bucket("2001:db8:1:3::1"), client_bucket("2001:db8:1:2::1"))
        self.assertEqual(client_bucket("::ffff:198.51.100.7"), "198.51.100.7")
        self.assertEqual(client_bucket("-"), "-")


if __name__ == "__main__":
    unittest.main()
