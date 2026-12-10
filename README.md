# game-agent

A small, locked-down HTTP API that reports the state of self-hosted game servers
running in Docker, and lets friends **start, reboot, get join details for, and download
or replace the world save** of a server, gated by that game's own join password.

It is meant to be called by a backend you control (a dashboard, a web page's server
side, a bot): that backend holds a shared bearer token and calls game-agent over a
private network, and players only ever type the game's join password. game-agent
itself is never exposed to the internet.

Supported out of the box:

| `kind` | Player list comes from | Notes |
|---|---|---|
| `dragonwilds` | RuneScape: Dragonwilds server log | no query API exists; log parsing |
| `unreal` | Any Unreal Engine server log with the stock `LogNet` join/leave lines, or A2S when the server answers it | optional, generic; game-specific world/save/ready lines are configurable |
| `a2s` | Steam A2S query port | Rust, ARK, most Steam dedicated servers |
| `container` | – (Docker state only) | player count unknown, so reboot is refused |
| `file` | a JSON file (`{"online": [...], ...}`) | **test/demo only** (used by `test-stack/`); whoever can write the file decides who is "online" |

## How it works

- **State** comes from the Docker Engine API through a dedicated
  [docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) with a
  custom HAProxy rule set (`dockerproxy/haproxy.cfg.template`). It only allows
  `GET /containers/<name>/json` and `POST /containers/<name>/{start,stop,restart,pause,unpause}`
  for the containers named in `GA_CONTAINERS`; everything else (exec, create, kill,
  delete, list, logs, other containers) gets 403. The proxy's network is internal.
- **Players** come from the game's log (followed like `tail -F`, including rotated
  backups so a restart of game-agent doesn't lose who's online) or from a Steam A2S
  query. Raw log lines never leave the parser: they contain join passwords and IPs.
- **Status** values reported per server: `running`, `booting`, `paused` (`docker pause`),
  `stopped`, `down` (no container / disabled), `unknown`.
- **Idle manager** (optional, per server): it pauses an idle server (`docker pause`) or
  stops it once nobody has been connected for `idle_minutes` *and* a successful save is
  newer than the last player leaving. Any unknown input means no action.

### API

Every request needs `Authorization: Bearer $GAME_AGENT_TOKEN`. Actions also need the
server's join password in the `X-Server-Password` header. The save routes take the
server's `save_password` instead, when one is configured.

| Method & path | Request body | Result |
|---|---|---|
| `GET /health` | – | `{"ok": true}` |
| `GET /servers` | – | `{"as_of", "servers": [...]}`, one object per server (below) |
| `POST /servers/<key>/start` | – | unpause or start; no-op when running |
| `POST /servers/<key>/reboot` | – | `docker restart`; **409** while players are connected or the count is unknown; at most one per `restart_min_interval_s` |
| `POST /servers/<key>/join-info` | – | `{"host", "port"}`: `connect_host` (the public IP only with `connect_lookup_public_ip: true`); **503** `join_host_not_set` when neither is set |
| `GET /servers/<key>/save` | – | the save file, streamed from disk (`application/octet-stream`, `X-Save-Modified`); works while people play, waits until the file is stable and aborts the transfer if it changes mid-download |
| `PUT /servers/<key>/save` | the save file as the raw body, or multipart with a `file` part (other parts are ignored, in any order) | replaces the save; save upload is blocked while players are connected; at most one per `save.min_interval_s` |

Each entry of `servers`:

```json
{
  "key": "rsdw", "title": "Dragonwilds", "status": "running", "world": "Example World",
  "players": {"online": 1, "limit": 4, "names": ["Alice"]},
  "uptime_seconds": 5400, "last_saved_at": 1765400000, "last_active_at": 1765400100,
  "actions": {"start": false, "save": true},
  "checked_at": 1765400100, "clock_pauses_when_empty": true
}
```

`actions.start` is true when the server is paused or stopped; `actions.save` when it has a
`save` slot. Timestamps are Unix seconds.

Save replacement steps: unpause if paused, graceful `docker stop` (the game writes its
final save into the old file), copy the old save (and the game's `.backup`) to a new
`backup_dir/<UTC time with microseconds>-upload[-N]/` folder, atomically rename the new
file into place, start the server again, then delete the oldest backup folders beyond
`save.keep_backups`. A stopped server stays stopped. Dragonwilds saves are checked for the
expected magic bytes and declared length (`format: spud`); `format: any` accepts any
non-empty file.

Errors are JSON `{"ok": false, "error": "..."}`:

| Code | Status | Meaning |
|---|---|---|
| `invalid_token` | 401 | missing or wrong bearer token |
| `wrong_password` | 401 | missing or wrong `X-Server-Password` |
| `locked_out` | 429 | too many wrong passwords; `retry_in_seconds` and `Retry-After` say when to retry |
| `too_soon` | 429 | reboot or save upload repeated before its minimum interval; `retry_in_seconds` |
| `server_in_use` | 409 | players are connected (`players` = how many) |
| `player_count_unknown` | 409 | the player count can't be determined, so the action is refused |
| `server_disabled` | 409 | `enabled: false` |
| `no_such_server` | 404 | unknown key |
| `save_missing` | 404 | no `save` slot configured, or the file isn't there |
| `save_in_progress` | 409 | the save kept changing; try again |
| `invalid_save` | 422 | the upload isn't a valid save for this `format` |
| `save_too_big` | 413 | larger than `save.max_mb` (`limit_bytes`) |
| `bad_request` | 400 | upload without a file |
| `not_controllable` | 503 | no container to act on |
| `join_host_not_set` | 503 | `join-info` with no `connect_host` (and `connect_lookup_public_ip` off) |
| `host_lookup_failed` | 503 | `connect_host` is empty, `connect_lookup_public_ip` is on and the public-IP lookup failed |
| `password_not_set` | 503 | the join (or save) password is empty, a placeholder or unresolved |
| `engine_error` | 502 | the Docker API call failed |

## Quick start (Docker Compose)

1. `cp .env.example .env && chmod 600 .env`, then set `GAME_AGENT_TOKEN`
   (`openssl rand -hex 32`) and `GA_CONTAINERS`.
2. `cp config.example.yaml config.yaml` and describe your games (container names,
   log directories, where each join password lives). Disable or delete the examples
   you don't run.
3. In `compose.yaml`, mount each game's directory read-only under `/games/<key>` (and
   the save + backup folders read-write if you use save upload). Paths inside the
   container must match `config.yaml`.
4. Choose where the API listens with `GAME_AGENT_BIND` / `GAME_AGENT_PORT`: loopback,
   or a VPN address only your backend can reach.
5. `docker compose up -d --build`, then check:
   ```sh
   curl -s -H "Authorization: Bearer $GAME_AGENT_TOKEN" http://127.0.0.1:8085/servers
   ```

After editing `config.yaml`, run `docker compose restart game-agent`. Join passwords
are re-read on every request, so changing one needs no restart (but if you edit a
game's `.env` without recreating the game container, the two will disagree).

## Configuration

### Environment (`.env`)

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `GAME_AGENT_TOKEN` | yes | – | Bearer token for every request (min. 16 chars); refuses to start without it |
| `GA_CONTAINERS` | yes | – | Regex alternation of container names the proxy allows, e.g. `rust\|rsdw` |
| `GAME_AGENT_BIND` | no | `127.0.0.1` | Host address the API port is published on |
| `GAME_AGENT_PORT` | no | `8085` | Host port |
| `RSDW_DIR` | only with the rsdw mounts | – | Host directory of the example Dragonwilds server. Its mounts in compose.yaml are commented out; uncomment them (or add your own game's) and set this |
| `GAME_AGENT_CONFIG` | no | `/config/config.yaml` | Config path inside the container |
| any name | no | – | Join passwords referenced as `password: {env: NAME}`, and save passwords (`save_password: {env: NAME}`) |

### `config.yaml`

Top level:

| Key | Default | Purpose |
|---|---|---|
| `poll_seconds` | `15` | Observation / idle-check interval |
| `docker_url` | `http://dockerproxy:2375` | The restricted socket proxy |
| `listen` | `{host: 0.0.0.0, port: 8085}` | Listen address inside the container |
| `connect_host` | – | Host returned by `join-info` (e.g. `gameserver.example`); empty = `join-info` answers 503 `join_host_not_set` (see Security notes) |
| `connect_lookup_public_ip` | `false` | `true` = with `connect_host` empty, `join-info` looks up and returns this machine's public IP |
| `public_ip` | `{url: https://api.ipify.org, cache_s: 300}` | Public-IP lookup, used only with `connect_lookup_public_ip: true` |
| `limiter` | `{per_client_max_failures: 8, global_max_failures: 0, window_s: 900, lockout_s: 300, max_lockout_s: 86400, strike_reset_s: 86400}` | Lockout after too many wrong passwords. Per client (`X-Client-IP`, else the TCP peer; IPv6 counted per /64; `0` = off) is the main protection. `global_max_failures` is an optional backstop over all callers (`0` = off, the default; see Security notes). Repeat lockouts double, up to `max_lockout_s`; the doubling resets after `strike_reset_s` without a lockout |
| `games` | – | Map of server key → server settings (below) |

Per game:

| Key | Default | Purpose |
|---|---|---|
| `name` | the key | Display name (`title` in the API) |
| `enabled` | `true` | `false` lists it as `down` and refuses every action |
| `kind` | `container` | `container`, `a2s`, `dragonwilds`, `unreal` (`file` is test/demo only) |
| `container` | – | Docker container name (also in `GA_CONTAINERS`) |
| `password` | – | Join password source: `{env_file, key}`, `{compose_file, service, key}`, `{env: NAME}` or `{value}` |
| `save_password` | – | Optional `{env: NAME}`: when set, the save routes need this password instead of the join password |
| `port` | – | Game port returned by `join-info` |
| `connect_host` | top-level value | Per-game override |
| `player_limit` | – | Shown as `players.limit` when the game doesn't report it |
| `log_dir` | – | `dragonwilds`: the server's log folder |
| `log_file`, `log_backups` | – | `unreal`: the server's log file (required) and an optional glob of rotated logs |
| `log_markers` | – | `unreal`: optional `{world: <regex, group 1 = world name>, save: <text>, ready: <text>}` |
| `query` | – | `a2s` (required) / `unreal` (optional): `{host, port, timeout}` |
| `save_dir`, `world` | – | `unreal`: folder whose newest `*.sav` (in `<world>/` if known) is the last-save time, and a default world name |
| `state_file` | – | `file` (test/demo only): the JSON file players come from |
| `idle_action` | `none` | `none`, `freeze` (pause) or `stop` |
| `idle_minutes` | `30` | How long a server must be empty before the idle action |
| `clock_pauses_when_empty` | `true` | Informational, for the frontend: game time is frozen while the server is paused |
| `start_grace_minutes` | `15` | How long a fresh start may report `booting` |
| `stop_timeout_s` / `restart_timeout_s` | `300` / `120` | Graceful stop/restart timeouts |
| `restart_min_interval_s` | `300` | Minimum time between reboots |
| `save` | – | `{dir, file, backup_dir, format: spud\|any, max_mb: 64, keep_backups: 5, min_interval_s: 300}` enables save download/upload |

A join password that is empty, `CHANGE_ME` or an unresolved `${VAR}` is treated as
unavailable (`password_not_set`, 503), so a half-configured server can never be unlocked with an empty
password.

## Security notes

- Don't publish the API to the internet. Bind it to loopback or a private/VPN address
  and let a backend you control call it with the token.
- Wrong passwords are limited per client (`limiter`), with lockouts that double on each
  repeat. The per-client limit keys on the `X-Client-IP` header (IPv6 per /64), so have
  your backend set it to the visitor's address (and never pass through a value the
  visitor supplied); without it every visitor shares the backend's address and one bucket.
  Also rate-limit at the backend or a reverse proxy in front of it.
- The **global backstop** (`limiter.global_max_failures`) is off by default. When it trips it
  locks *everyone* out, so anyone who can reach your backend can lock all your players out
  just by guessing wrong. Enable it only if a lockout of everyone is better for you than
  unlimited guessing spread over many addresses, e.g. when your backend can't pass a
  trustworthy `X-Client-IP` and the API is reachable by few people.
- Passwords travel in the `X-Server-Password` header, so make sure your backend and any
  proxy in between don't log request headers.
- `join-info` returns the host players should connect to, to anyone who knows that
  game's join password: `connect_host` (a DNS name or a relay/proxy address). It never
  hands out this machine's public IP unless you set `connect_lookup_public_ip: true`;
  without either, it answers 503 `join_host_not_set`.
- A server's join password authorizes every action on it, including **save download
  and save upload** (which replaces the world), unless you set a separate
  `save_password` for the save routes. Without one, anyone you give the join password
  to can do both; set `save_password`, or leave `save` unset, where that is not OK.
  Each upload keeps the previous save in `backup_dir` (the newest `keep_backups`).
- The bearer token and join passwords are compared in constant time. Passwords, the
  token and raw game log lines are never logged or returned.
- The container runs as uid 1000 with a read-only root filesystem, no capabilities and
  `no-new-privileges`. Game directories are mounted read-only; only the save and backup
  folders are writable, and only if you mount them.
- game-agent never talks to the Docker socket directly. The proxy limits it to five
  actions on the named containers. Keep `GA_CONTAINERS` to exactly your game containers.
- Reboot and save upload are refused whenever players are connected *or* the player
  count is unknown.
- The image's healthcheck reads the token from its environment inside Python, so the
  token never shows up in a process list.

## Tests

```sh
docker build -t game-agent:local .
docker run --rm --network none -u 1000:1000 -v "$PWD:/src:ro" -w /src/tests game-agent:local \
  python -m unittest discover -s /src/tests
```

`test-stack/compose.test.yaml` is a throwaway stack for exercising the real Docker control
path against a dummy container (instructions at the top of the file).

## Limitations

- Some Unreal Engine dedicated servers bind the A2S port without answering it; the
  `unreal` kind then uses its log parser, and A2S is retried with backoff. The parser
  only knows the stock Unreal `LogNet` lines; anything game-specific comes from
  `log_markers`.
- A2S multi-packet replies are not supported (fine for small servers).
- If the API is bound to a VPN address, Docker must start after the VPN interface has
  its address, or the port fails to bind until `docker compose up -d` is run again.

## License

MIT, see [LICENSE](LICENSE).
