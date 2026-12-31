# Lunchbox — where is the boat?

[whereislunchbox.com](http://whereislunchbox.com/)

A single-page web app that shows the last known AIS position of the boat
**Lunchbox** (MMSI 367776270, call sign WDJ4295) on a full-screen
OpenStreetMap map:

- a boat marker at the last-known position,
- a dotted trail of the last ~20 AIS fixes heard,
- a **24 h playback slider** (with a ▶ play button) that scrubs the boat
  (and its trailing fixes) through the stored history,
- a header with the vessel's registration (MMSI / call sign), when it was
  last seen and its speed, plus a refresh button,
- graceful degradation when the upstream API is slow, failing, or the boat
  simply hasn't reported.

A background logger keeps a rolling window of the last 24 h of fixes on
disk, so the page is served from the app's own cache and almost never needs
to hit the upstream API — and the history survives restarts.

![Lunchbox on the map, with the 24 h playback slider](images/whereislunchbox.jpg)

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
| `LUNCHBOX_LOG_INTERVAL` | `60` | background logger poll seconds |
| `LUNCHBOX_HISTORY_HOURS` | `24` | how much history to keep/scrub |
| `LUNCHBOX_DATA` | `history.json` | history file path (beside the script) |
| `PORT` | `8105` | listen port |
| `BIND` | `127.0.0.1` | listen address |

## Caching & logging rules

- a **background logger** polls the vessel `/track` endpoint every
  `LUNCHBOX_LOG_INTERVAL` seconds — whether or not anyone is looking at the
  page — and appends each new fix to a persistent history file;
- the history is a rolling window of the last `LUNCHBOX_HISTORY_HOURS`
  (default 24 h), deduplicated by `(time, lat, lon)` and rewritten to disk
  only when something actually changed;
- the window is **rebuilt from the API only when needed** — on first run, or
  when the newest stored fix is too old to extend (e.g. after downtime). A
  rebuild asks for the full window in one track request; when the vessel
  reported more fixes than the response limit, a second, coarser request
  (one position per 2 minutes) fills the older gap so the whole window is
  covered;
- pages are served from that cache: the position is only re-fetched when the
  cache is **more than 5 minutes old** (`LUNCHBOX_TTL`) — which the logger
  keeps it from being — **or** the page presses **refresh**;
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
| `/api/history` | the whole stored window (oldest first) — the 24 h playback data; never hits the upstream API |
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
3600 s = 1 h) are hidden, so the trail is recent history only. The trail is
cached and refreshed together with the position; when the boat has gone
quiet, the trail is measured back from the last fix heard, so you still see
where it went before it stopped reporting.

## 24 h playback

The slider at the bottom scrubs through the stored window served by
`/api/history`. It is **scaled for time, not data points**: its position is
the moment being scrubbed (epoch seconds across the window), so one minute
takes the same length of slider however densely the fixes are bunched — a
busy afternoon of hundred-fix-per-hour motoring is not squeezed against a
quiet night of one fix every few minutes. Dragging it moves the boat marker
to that moment and draws the trail of the fixes trailing up to it (capped
at the newest 400 fixes so a very dense window stays cheap to render); the
header stats show that moment's speed and time. The **▶** button plays the
whole window through to "now" over 30 seconds at a constant rate through
the window's clock, with the boat's position interpolated between the AIS
fixes that bracket each moment so it glides continuously instead of hopping
fix to fix (press again to pause; grabbing the slider or the **live**
button stops it); during playback the viewport stays put — the marker walks
the trail while the map does not move. The right end of the
range — and the **live** button — drops back to the live view. The scrub
time anchors the view, so new fixes arriving underneath simply extend the
slider without yanking you back to "now". While scrubbing, the 60 s page
poll keeps the banners and chips current but never replaces the scrubbed
fix.

The map follows the boat only until you zoom out below the follow zoom
(12): once you have zoomed out, the viewport is yours — the marker keeps
moving in place, the map stays where you put it. Zooming back in resumes
following.

## Files

The backend is a few stdlib-only modules beside the page — no build step,
no packages to install; copy them all next to each other and run
`lunchbox.py`:

- `lunchbox.py` — the app's core: the serving cache, the background logger,
  the routes, and the entry point
- `config.py` — every env-var-derived constant in one place
- `httpapp.py` — the shared HTTP plumbing (`AppHandler`)
- `openwaters.py` — the Open Waters AIS client (key, headers, the two
  vessel endpoints, timestamp helpers)
- `history.py` — the persisted 24 h store (dedupe, prune, atomic save)
- `index.html` — the page (Leaflet 1.9.4 + OpenStreetMap tiles via unpkg,
  SRI-pinned; design tokens + base styles inlined)
- `favicon.svg`
- `lunchbox.service` — systemd unit (hardened; runs as a dedicated `lunchbox` user)
- `history.json` — the rolling 24 h store (created at runtime; the service
  unit points `LUNCHBOX_DATA` at `/var/lib/lunchbox/history.json`)

## Running

> Full walkthrough — the API key, the hardened systemd service, updating a
> running instance, and rollback — lives in [DEPLOY.md](DEPLOY.md).

Bare (dev):

```sh
OW_API_KEY=... PORT=8080 python3 lunchbox.py
# open http://localhost:8080
```

Or put the key in a mode-600 `apikey` file next to `lunchbox.py` and just
run `python3 lunchbox.py`.

As a service (production — this is how I run it on my server):

```sh
sudo cp *.py index.html favicon.svg /opt/lunchbox/
# put the Open Waters key in /opt/lunchbox/apikey (mode 600, owned by the
# service user) — never commit it
sudo cp lunchbox.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lunchbox
```

The unit binds `0.0.0.0:8004` so the LAN can reach it (keep the host
firewall LAN-only). `BIND`/`PORT` are env-overridable if you want
loopback-only or a different port. The unit carries
`StateDirectory=lunchbox` and `LUNCHBOX_DATA=/var/lib/lunchbox/history.json`
so the hardened service (read-only `/opt`, read-only home) can still
persist the history across restarts; a restart re-reads the store and only
backfills from the API if the window has a gap.