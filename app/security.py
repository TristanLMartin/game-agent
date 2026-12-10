"""Bearer-token check, per-server password lookup + compare, and the per-client (+ optional global) failure
limiter."""
import hmac
import ipaddress
import os
import re
import time
from collections import OrderedDict, deque

import yaml

PLACEHOLDER = "CHANGE_ME"


class PasswordUnavailable(Exception):
    """The game's join password could not be read (missing file/key, placeholder, or unresolved ${VAR})."""


def check_bearer(header, token):
    """Constant-time check of an `Authorization: Bearer <token>` header."""
    if not token or not header:
        return False
    scheme, _, given = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(given.strip().encode("utf-8"), token.encode("utf-8"))


def password_matches(given, expected):
    if not isinstance(given, str) or not given or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def read_env_file(path, key):
    """Value of KEY in a docker-compose style .env file (last occurrence wins); None if absent."""
    value = None
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            k, sep, v = line.partition("=")
            if not sep or k.strip() != key:
                continue
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            else:
                v = re.split(r"\s+#", v, maxsplit=1)[0].rstrip()
            value = v
    return value


def read_compose_env(path, key, service=None):
    """Value of KEY in a compose file's `environment:` (list or mapping form); None if absent."""
    with open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    services = doc.get("services") or {}
    candidates = [services.get(service) or {}] if service else list(services.values())
    for svc in candidates:
        env = (svc or {}).get("environment")
        if isinstance(env, dict) and key in env:
            return None if env[key] is None else str(env[key])
        if isinstance(env, list):
            for item in env:
                k, sep, v = str(item).partition("=")
                if sep and k.strip() == key:
                    return v
    return None


def get_password(spec):
    """Read a game's join password now, from the source its config names. Raises PasswordUnavailable."""
    spec = spec or {}
    try:
        if "env_file" in spec:
            value = read_env_file(spec["env_file"], spec["key"])
        elif "compose_file" in spec:
            value = read_compose_env(spec["compose_file"], spec["key"], spec.get("service"))
        elif "env" in spec:
            value = os.environ.get(spec["env"])
        elif "value" in spec:
            value = spec["value"]
        else:
            raise PasswordUnavailable("no password source configured")
    except (OSError, yaml.YAMLError, KeyError) as ex:
        raise PasswordUnavailable(type(ex).__name__) from None
    if not value or value == PLACEHOLDER or "${" in str(value):
        raise PasswordUnavailable("empty, placeholder or unresolved")
    return str(value)


def client_bucket(addr):
    """Limiter key for a client address: IPv6 addresses are grouped by their /64 (one host usually holds a
    whole /64), IPv4-mapped IPv6 is unwrapped to IPv4, and anything unparsable is used as is."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return addr
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


# Limiter defaults (also what config.yaml's `limiter:` falls back to). Per-client limiting is the protection;
# the global backstop is off unless configured, because once it trips it locks out every caller.
LIMITER_DEFAULTS = {"per_client_max_failures": 8, "global_max_failures": 0, "window_s": 900, "lockout_s": 300,
                    "max_lockout_s": 86400, "strike_reset_s": 86400}


class FailureLimiter:
    """Bad-password limiter with two layers:

    - per client (the main protection): `per_client_max_failures` bad passwords from one client within
      `window_s` lock that client out (off when None/0). Clients beyond `max_clients` evict the least
      recently seen one.
    - optional global backstop: `max_failures` bad passwords from anyone within `window_s` lock every caller
      out (off when None/0, the default).

    Lockouts escalate: the first lasts `lockout_s`, each further one within `strike_reset_s` of the previous
    doubles, up to `max_lockout_s`.
    """

    def __init__(self, max_failures=0, window_s=900, lockout_s=300, clock=time.monotonic,
                 per_client_max_failures=8, max_clients=4096, max_lockout_s=86400, strike_reset_s=86400):
        self.max_failures = max_failures or 0
        self.window_s, self.lockout_s, self.clock = window_s, lockout_s, clock
        self.max_lockout_s, self.strike_reset_s = max(max_lockout_s, lockout_s), strike_reset_s
        self.per_client_max = per_client_max_failures or 0
        self.max_clients = max_clients
        self.failures = deque()
        self.locked_until = 0.0
        self.strikes, self.last_trip = 0, None
        self.clients = OrderedDict()   # client -> [deque of failure times, locked_until, strikes, last trip]

    def locked_for(self, client=None):
        """Seconds left on the lockout that applies to `client` (0 when open)."""
        now = self.clock()
        left = self.locked_until - now
        entry = self.clients.get(client) if client is not None else None
        if entry is not None:
            left = max(left, entry[1] - now)
        return max(0.0, left)

    def _trim(self, q, now):
        while q and q[0] <= now - self.window_s:
            q.popleft()

    def _lockout(self, strikes, last_trip, now):
        """(lockout seconds, new strike count) for a lockout starting now."""
        if last_trip is None or now - last_trip > self.strike_reset_s:
            strikes = 0
        return min(self.lockout_s * 2 ** min(strikes, 32), self.max_lockout_s), strikes + 1

    def record_failure(self, client=None):
        """Count one bad password. Returns "global" or "client" when this failure starts a lockout, else None."""
        now = self.clock()
        tripped = None
        if self.per_client_max and client is not None:
            entry = self.clients.pop(client, None) or [deque(), 0.0, 0, None]
            self.clients[client] = entry   # most recently seen last
            q = entry[0]
            q.append(now)
            self._trim(q, now)
            if len(q) >= self.per_client_max:
                length, entry[2] = self._lockout(entry[2], entry[3], now)
                entry[1], entry[3] = now + length, now
                q.clear()
                tripped = "client"
            while len(self.clients) > self.max_clients:
                self.clients.popitem(last=False)
        if not self.max_failures:
            return tripped
        self.failures.append(now)
        self._trim(self.failures, now)
        if len(self.failures) >= self.max_failures:
            length, self.strikes = self._lockout(self.strikes, self.last_trip, now)
            self.locked_until, self.last_trip = now + length, now
            self.failures.clear()
            tripped = "global"
        return tripped


def limiter_from_config(lim, clock=time.monotonic):
    """FailureLimiter from config.yaml's `limiter:` mapping (missing keys use LIMITER_DEFAULTS). The global
    backstop is `global_max_failures` (`max_failures` is accepted as an alias when that is absent)."""
    lim = dict(lim or {})
    if "global_max_failures" not in lim and "max_failures" in lim:
        lim["global_max_failures"] = lim["max_failures"]
    v = dict(LIMITER_DEFAULTS, **{k: lim[k] for k in LIMITER_DEFAULTS if lim.get(k) is not None})
    return FailureLimiter(int(v["global_max_failures"]), float(v["window_s"]), float(v["lockout_s"]), clock=clock,
                          per_client_max_failures=int(v["per_client_max_failures"]),
                          max_lockout_s=float(v["max_lockout_s"]), strike_reset_s=float(v["strike_reset_s"]))
