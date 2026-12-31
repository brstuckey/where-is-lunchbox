# Deploying Lunchbox

How to run the Lunchbox boat tracker — from a quick local start to the
hardened systemd service it runs as in production.

Lunchbox is standalone by design: **Python 3 standard library** on the
backend and **one HTML file** on the front. There is no build step, no
package manager, and nothing to `pip install`. Deploying it is copying a
handful of files and running one command.

## What you need

- **Python 3.9 or newer** (stdlib only; developed and tested on 3.14).
- An **Open Waters AIS API key** — see [The API key](#the-api-key) below.
- For the production setup: a Linux host with **systemd**.

## The files

Copy these beside each other (they import each other by name, so they must
stay in the same directory):

| file | what it is |
|---|---|
| `lunchbox.py` | the app's core — serving cache, background logger, routes, entry point |
| `config.py` | every env-var-derived constant |
| `httpapp.py` | the shared HTTP plumbing |
| `openwaters.py` | the Open Waters AIS client |
| `history.py` | the persisted 24 h store |
| `index.html` | the page (Leaflet + OpenStreetMap tiles, SRI-pinned) |
| `favicon.svg` | the icon |
| `lunchbox.service` | the systemd unit (production only) |

## The API key

Open Waters asks every request to identify the app (a `User-Agent` naming
it — this app already does), and a personal token raises the anonymous
rate limits. The key is read from, in order:

1. the `OW_API_KEY` environment variable, or
2. an `apikey` file next to `lunchbox.py` (mode 600, **never committed** —
   it is in `.gitignore`).

Create a personal token at <https://openwaters.io/account/ais/tokens>, or
over the API with a signed `POST /v1/keys` (see
<https://openwaters.io/api/ais/#post-v1-keys>). Tokens never expire unless
you ask for a `ttl`.

```sh
# mode 600, owned by whoever runs the app
printf '%s' 'ak1.your-token' > apikey
chmod 600 apikey
```

## Run it (development)

```sh
git clone https://github.com/brstuckey/where-is-lunchbox.git
cd where-is-lunchbox
# put your key in ./apikey (mode 600), or:  export OW_API_KEY=ak1....
python3 lunchbox.py
# open http://localhost:8105
```

That is the whole dev setup. The background logger starts with the process
and begins filling the 24 h store immediately; the first run backfills the
window from the API (one or two track requests), then it polls once a
minute.

## Run it as a service (production)

The production shape this app is tuned for: bind all interfaces so the LAN
can reach it, serve on port 8004, run as a dedicated unprivileged user, and
persist the history store in a state directory (the unit's hardening makes
`/opt` and the home directory read-only, so the logger needs one writable
place).

```sh
# 1. install the code
sudo mkdir -p /opt/lunchbox
sudo cp *.py index.html favicon.svg /opt/lunchbox/

# 2. the key — mode 600, owned by the service user
sudo cp apikey /opt/lunchbox/apikey
sudo chown lunchbox:lunchbox /opt/lunchbox/apikey
sudo chmod 600 /opt/lunchbox/apikey

# 3. the unit
sudo cp lunchbox.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lunchbox

# 4. check it
curl -fsS http://127.0.0.1:8004/healthz          # -> ok
journalctl -u lunchbox -n 20 --no-pager          # loaded N stored fixes
```

The unit (`lunchbox.service`) carries the two lines that make persistence
work under its sandbox:

```ini
Environment=LUNCHBOX_DATA=/var/lib/lunchbox/history.json
StateDirectory=lunchbox
```

`StateDirectory=lunchbox` gives the service a writable `/var/lib/lunchbox`
even though `ProtectSystem=strict` mounts the rest read-only.

### Changing the service user

The shipped unit runs as a dedicated `lunchbox` user. If you would rather
run it as an existing user, edit `User=` in the unit and make sure that
user owns `/opt/lunchbox/apikey` (mode 600) — systemd creates
`/var/lib/lunchbox` for `StateDirectory` automatically.

## Configuration

Every setting is an environment variable (defaults in `config.py`):

| env var | default | meaning |
|---|---|---|
| `OW_API_KEY` | *(required)* | Open Waters Bearer token — secret, never commit |
| `LUNCHBOX_MMSI` | `367776270` | vessel MMSI to track |
| `LUNCHBOX_TTL` | `300` | cache freshness, seconds |
| `LUNCHBOX_TRACK_LIMIT` | `20` | recent positions to fetch |
| `LUNCHBOX_TRACK_MAX_AGE` | `3600` | hide trail fixes older than this |
| `LUNCHBOX_LOG_INTERVAL` | `60` | background logger poll seconds |
| `LUNCHBOX_HISTORY_HOURS` | `24` | how much history to keep/scrub |
| `LUNCHBOX_DATA` | `history.json` | history file path |
| `PORT` | `8105` | listen port |
| `BIND` | `127.0.0.1` | listen address |

Set them in the unit with `Environment=` (or `EnvironmentFile=`), or in the
shell for a dev run. To keep more than 24 h, raise `LUNCHBOX_HISTORY_HOURS`
— the store prunes by time, so it holds whatever the window contains.

## Updating a running instance

There is no build, so an update is: copy the new files, restart.

```sh
sudo cp *.py index.html /opt/lunchbox/
sudo systemctl restart lunchbox
```

The history store is untouched by a restart — the service re-reads it and
only backfills from the API if the window has a gap.

### Scripted updates (the pattern this app's server uses)

For a repeatable, low-risk update on an existing host, stage the new code
in a writable directory and run a small root-owned helper that backs up the
current code, installs the new files, and restarts:

```sh
# as a normal user: stage the new code + a helper script in ~/lunchbox-deploy
# the helper (run as root) does:
#   cp -a /opt/lunchbox/*.py ~/lunchbox-deploy/backup/   # back up
#   install -m 644 -o root -g root ~/lunchbox-deploy/*.py \
#         ~/lunchbox-deploy/index.html /opt/lunchbox/    # install
#   systemctl daemon-reload && systemctl restart lunchbox
#   curl -fsS http://127.0.0.1:8004/healthz              # verify
```

Granting the normal user a narrow `NOPASSWD` sudoers entry for exactly that
one helper path (`username ALL=(root) NOPASSWD: /usr/local/sbin/lunchbox-deploy`)
lets an agent or CI run updates without a password, without opening up any
other root action. Revoke it any time with
`sudo rm /etc/sudoers.d/lunchbox-deploy`.

## Verify

```sh
curl -fsS http://127.0.0.1:8004/healthz                 # ok
curl -fsS http://127.0.0.1:8004/api/history | head -c 120   # the window
curl -fsS http://127.0.0.1:8004/api/position            # cached position
journalctl -u lunchbox -n 20 --no-pager                 # logger activity
```

`/api/history` returning a `count` greater than zero means the store loaded
and the logger is filling it. The journal logs one `poll ok` line per
logger cycle.

## Rollback

Keep the previous files. Because updates are just file copies, rolling back
is copying the old ones back and restarting:

```sh
sudo cp /path/to/old/*.py /path/to/old/index.html /opt/lunchbox/
sudo systemctl restart lunchbox
```

The history store format is versioned (`version: 1` in `history.json`) and
additive, so an older build reads a store written by a newer one.

## Notes

- **Read-only `/opt`:** under `ProtectSystem=strict`, Python cannot write
  `__pycache__` into `/opt/lunchbox`; it silently skips the bytecode cache
  and runs from source. That is fine — set
  `Environment=PYTHONPYCACHEPREFIX=/var/lib/lunchbox/pycache` in the unit if
  you would rather keep the cache out of the read-only tree entirely.
- **Firewall:** the production unit binds `0.0.0.0`; keep the host firewall
  LAN-only if the box is internet-facing.
- **No database:** the only state is `history.json`. Back it up (or just let
  it rebuild — a restart backfills any gap from the API).