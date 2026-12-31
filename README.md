# Lunchbox — where is the boat?

[whereislunchbox.com](http://whereislunchbox.com/)

A single-page web app that shows the last known AIS position of the boat
**Lunchbox** (MMSI 367776270, call sign WDJ4295) on a full-screen
OpenStreetMap map:

- a boat marker at the last-known position,
- a dotted trail of the last ~20 AIS fixes heard,
- a header with the vessel's registration (MMSI / call sign), when it was
  last seen and its speed, plus a refresh button,
- graceful degradation when the upstream API is slow, failing, or the boat
  simply hasn't reported.

Standalone by design: no frameworks, no build step, no pip installs —
Python 3 standard library on the backend, one HTML file with Leaflet 1.9.4
(SRI-pinned) on the front.

## Data

[Open Waters AIS](https://openwaters.io/ais/) — `GET
https://ais.openwaters.io/v1/vessels/367776270` returns the vessel's last
known state as a GeoJSON feature, however long ago it was heard. All
requests send a `User-Agent` naming this app, per their policy.

**API key:** read from the `OW_API_KEY` environment variable or from the
`apikey` file next to `lunchbox.py` (mode 600, **never committed** — it is
in `.gitignore`). Create a personal token with `POST
https://ais.openwaters.io/v1/keys` (signed Ed25519 request — see
<https://openwaters.io/api/ais/#post-v1-keys>). Tokens never expire.

## Configuration

| env var | default | meaning |
|---|---|---|
| `OW_API_KEY` | *(required)* | Open Waters Bearer token — secret, never commit |
| `LUNCHBOX_MMSI` | `367776270` | vessel MMSI to track |
| `LUNCHBOX_TTL` | `300` | cache freshness, seconds |
| `LUNCHBOX_TRACK_LIMIT` | `20` | recent positions to fetch |
| `LUNCHBOX_TRACK_MAX_AGE` | `3600` | hide trail fixes older than this |
| `PORT` | `8105` | listen port |
| `BIND` | `127.0.0.1` | listen address |

## Caching rules

- the position is only re-fetched when the cache is **more than 5 minutes
  old** (`LUNCHBOX_TTL`) **or** the page presses **refresh**;
- while a refresh runs, the **last known position keeps showing** with an
  "updating…" banner; the page polls `/api/position` every 2 s until the
  refresh finishes.

A failing upstream never blocks the page: the last good copy is kept and
the error is surfaced; automatic retries are spaced at least `RETRY_GAP`
(= TTL) apart, while the refresh button always forces a fetch.

## Endpoints

| path | what |
|---|---|
| `/` | the page (index.html) |
| `/api/position` | cached JSON + `stale`/`refreshing` flags |
| `/api/track` | the last positions heard (oldest first) — the trail |
| `/api/refresh` | force a re-fetch now (the refresh button) |
| `/healthz` | ok |

## The trail

Each refresh fetches the last `LUNCHBOX_TRACK_LIMIT` (default 20) positions
from the vessel `/track` endpoint (`interval=0`, every fix heard) and draws
them as one Leaflet polyline segment per consecutive pair of fixes: fixed
magenta (`#ff2d95`), weight 6, dotted (`dashArray "1 11"` with round caps —
renders as fat dots), with a per-segment opacity ramp from 0.5 (oldest fix)
to 1.0 (newest). The magenta and the opacity floor are deliberate: an
accent-colored solid thin stroke with a 0→1 ramp was nearly invisible on
light-mode OSM tiles. Fixes older than `LUNCHBOX_TRACK_MAX_AGE` (default
3600 s = 1 h) are hidden, so the trail is recent history only: a boat that
has not reported for over an hour shows no trail, just its
last-known-position marker. The trail is cached and refreshed together with
the position.

## Files

- `lunchbox.py` — backend (stdlib only; `AppHandler` plumbing inlined)
- `index.html` — the page (Leaflet 1.9.4 + OpenStreetMap tiles via unpkg,
  SRI-pinned; design tokens + base styles inlined)
- `favicon.svg`
- `lunchbox.service` — systemd unit (hardened; runs as a dedicated `lunchbox` user)

## Running

Bare (dev):

```sh
OW_API_KEY=... PORT=8080 python3 lunchbox.py
# open http://localhost:8080
```

Or put the key in a mode-600 `apikey` file next to `lunchbox.py` and just
run `python3 lunchbox.py`.

As a service (production — this is how I run it on my server):

```sh
sudo cp lunchbox.py index.html favicon.svg /opt/lunchbox/
# put the Open Waters key in /opt/lunchbox/apikey (mode 600, owned by the
# service user) — never commit it
sudo cp lunchbox.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lunchbox
```

The unit binds `0.0.0.0:8004` so the LAN can reach it (keep the host
firewall LAN-only). `BIND`/`PORT` are env-overridable if you want
loopback-only or a different port. No database, no persistence — restarts
simply re-warm the in-memory cache on the first request.