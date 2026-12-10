"""Docker Engine API through game-agent's own socket proxy (GET inspect + POST start/stop/restart/pause/unpause)."""
import calendar
import re

import aiohttp

ACTIONS = ("start", "stop", "restart", "pause", "unpause")


class DockerError(Exception):
    pass


class DockerClient:
    def __init__(self, base_url, session):
        self.base, self.session = base_url.rstrip("/"), session

    async def inspect(self, name):
        """Container inspect JSON, or None when the container does not exist."""
        try:
            async with self.session.get(f"{self.base}/containers/{name}/json",
                                        timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status == 404:
                    return None
                if r.status != 200:
                    raise DockerError(f"inspect {name}: HTTP {r.status}")
                return await r.json()
        except (aiohttp.ClientError, TimeoutError) as ex:
            raise DockerError(f"inspect {name}: {type(ex).__name__}") from None

    async def action(self, name, action, timeout_s=None):
        if action not in ACTIONS:
            raise ValueError(action)
        params = {"t": str(int(timeout_s))} if timeout_s is not None and action in ("stop", "restart") else None
        total = (timeout_s or 0) + 60
        try:
            async with self.session.post(f"{self.base}/containers/{name}/{action}", params=params,
                                         timeout=aiohttp.ClientTimeout(total=total)) as r:
                if r.status not in (204, 304):
                    raise DockerError(f"{action} {name}: HTTP {r.status}")
        except (aiohttp.ClientError, TimeoutError) as ex:
            raise DockerError(f"{action} {name}: {type(ex).__name__}") from None


def parse_iso(s):
    if not s or s.startswith("0001"):
        return None
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", s)
    return float(calendar.timegm(tuple(int(x) for x in m.groups()))) if m else None


def container_state(info):
    """running | paused (docker pause) | booting (restarting / health starting) | stopped | down (no container)."""
    if info is None:
        return "down"
    st = info.get("State") or {}
    if st.get("Paused"):
        return "paused"
    if st.get("Restarting"):
        return "booting"
    if st.get("Running"):
        if (st.get("Health") or {}).get("Status") == "starting":
            return "booting"
        return "running"
    return "stopped"
