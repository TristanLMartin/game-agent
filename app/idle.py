"""Idle manager decision: a pure function of the observed state."""

ACTIONS = ("none", "freeze", "stop")


def decide(action, idle_minutes, state, player_count, empty_since, last_leave, last_save, now):
    """Return "freeze", "stop" or None.

    Acts only when the server is running, nobody has been online for `idle_minutes`, and a
    successful save is newer than the last player leaving. Any unknown input means no action.
    `empty_since` is the latest of: last player leaving, server start, last start/unpause via the API, game-agent start.
    """
    if action not in ("freeze", "stop"):
        return None
    if state != "running":
        return None
    if player_count is None or player_count != 0:
        return None
    if empty_since is None or idle_minutes is None or now - empty_since < idle_minutes * 60:
        return None
    if last_save is None:
        return None
    if last_leave is not None and last_save <= last_leave:
        return None
    return action
