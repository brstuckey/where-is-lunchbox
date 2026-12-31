#!/usr/bin/env python3
# Copyright (C) 2026 Brian R. Stuckey
# SPDX-License-Identifier: GPL-3.0-only
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Lunchbox — where is the boat? (standalone).

A single-page app that shows the last known AIS position of the boat
**Lunchbox** (MMSI 367776270, call sign WDJ4295) on an OpenStreetMap map,
with a trail of recent fixes, header stats (last seen, speed), a
24-hour playback slider, and a refresh button.

Data source: Open Waters AIS (https://openwaters.io/ais/), which serves a
vessel's last known state as a GeoJSON feature, however long ago it was
heard. Every request sends a User-Agent naming this app, per their policy.

Configuration (env vars; see README.md):
    OW_API_KEY          Open Waters Bearer token. SECRET — never commit.
                        Read from the environment, else from the mode-600
                        `apikey` file next to this script.
    LUNCHBOX_MMSI       vessel MMSI to track (default 367776270)
    LUNCHBOX_TTL        cache freshness seconds (default 300)
    LUNCHBOX_TRACK_LIMIT recent positions to fetch (default 20)
    LUNCHBOX_TRACK_MAX_AGE  hide trail fixes older than this (default 3600)
    LUNCHBOX_LOG_INTERVAL  background logger poll seconds (default 60)
    LUNCHBOX_HISTORY_HOURS  how much history to keep/scrub (default 24)
    LUNCHBOX_DATA       history file path (default: history.json beside
                        this script; the systemd unit points it at
                        /var/lib/lunchbox/history.json)
    PORT                listen port (default 8105)
    BIND                listen address (default 127.0.0.1)

Caching rules: a background logger thread polls the vessel /track endpoint
every LOG_INTERVAL seconds — whether or not anyone is looking at the page —
and appends each new fix to a persistent history file (a rolling window of
the last HISTORY_HOURS). Pages are served from that cache: /api/position
answers immediately and only kicks a background re-fetch when the cache is
more than TTL old, which the logger keeps it from being. A slow or failing
upstream never blocks the page: the last good copy keeps showing and the
error is surfaced.

History rules: the store is rebuilt from the API only when needed — on
first run, or when the newest stored fix is too old to extend (e.g. after
downtime). A rebuild asks for the full window in one track request; when
the vessel reported more fixes than the response limit, a second, coarser
request (one position per 2 minutes) fills the older gap, so the whole
window is covered. Fixes are deduplicated by (time, lat, lon) and the file
is rewritten only when something actually changed.

Endpoints:
    /                the page (index.html)
    /api/position    cached JSON + stale/refreshing flags; kicks a
                     background refresh when the cache is stale
    /api/track       recent positions heard (oldest first), hiding any fix
                     older than TRACK_MAX_AGE — the trail behind the boat
    /api/history     the whole stored window (oldest first) — the 24 h
                     playback data; never hits the upstream API
    /api/refresh     force a re-fetch now (the refresh button)
    /healthz         ok

Stdlib only.
"""
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT") or 8105)
BIND = os.environ.get("BIND", "127.0.0.1")

MMSI = os.environ.get("LUNCHBOX_MMSI") or "367776270"
VESSEL_URL = "https://ais.openwaters.io/v1/vessels/" + MMSI
UA = "lunchbox-app/1.0 (https://github.com/brstuckey/where-is-lunchbox)"
TTL = int(os.environ.get("LUNCHBOX_TTL", "300"))  # cache freshness: 5 min
# The last N positions the network heard, oldest first — the trail we plot
# (and fade) behind the boat. interval=0 keeps every position heard rather
# than shape-simplifying the line.
TRACK_LIMIT = int(os.environ.get("LUNCHBOX_TRACK_LIMIT", "20"))
# Fixes older than this are hidden from the trail — it shows recent history
# only. A boat that has not reported for over an hour shows no trail, just
# its last-known-position marker.
TRACK_MAX_AGE = int(os.environ.get("LUNCHBOX_TRACK_MAX_AGE", "3600"))

# --- the 24 h logger ------------------------------------------------------
# The logger thread polls the track endpoint every LOG_INTERVAL seconds and
# appends new fixes to DATA_FILE, a rolling window of the last
# HISTORY_HOURS. BACKFILL_OVERLAP re-asks for the few minutes before the
# newest stored fix so late-arriving reports are not missed; a gap bigger
# than that (downtime, first run) triggers a backfill of the whole window.
LOG_INTERVAL = int(os.environ.get("LUNCHBOX_LOG_INTERVAL", "60"))
HISTORY_HOURS = int(os.environ.get("LUNCHBOX_HISTORY_HOURS", "24"))
DATA_FILE = os.environ.get("LUNCHBOX_DATA") or os.path.join(
    HERE, "history.json")
BACKFILL_OVERLAP = 300      # seconds of overlap when extending the store
BACKFILL_COARSE = "2m"      # one position per 2 min for the older gap
HISTORY_MAX_POINTS = 1000   # the API's per-request cap (personal token)

RETRY_GAP = TTL        # don't auto-retry a failing upstream any sooner
FETCH_TIMEOUT = 25

_lock = threading.Lock()
_state = {
    "pos": None,          # last good position dict (or None)
    "track": None,        # last positions heard, oldest first (or None)
    "fetched_at": 0.0,    # when the cache was last successfully refreshed
    "err": None,          # last upstream error (None when all is well)
    "refreshing": False,  # a background fetch is running
    "last_attempt": 0.0,  # when the last fetch (ok or not) was started
}

_hist_lock = threading.Lock()
_history = {
    "fixes": [],          # stored fixes, oldest first: {lat, lon, time,
                          #   sog, cog, heading, nav_status}
    "keys": set(),        # (time, lat, lon) of every stored fix — dedupe
    "loaded": False,      # the store has been read from disk
    "logged": False,      # the first poll/backfill has run
}


# ---- shared HTTP plumbing (inlined from homeapp/lib/httpapp.py) ---------
class AppHandler(BaseHTTPRequestHandler):
    """Base handler: HTTP/1.1, Content-Length on every response, HEAD
    support, and an error contract — BrokenPipeError is swallowed, anything
    else becomes {"error": "..."} with a 500, never a stack trace."""

    protocol_version = "HTTP/1.1"
    prefix = ""            # router path prefix, stripped when present
    server_version = "Lunchbox/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---- plumbing ----
    def route_path(self):
        """Request path with the query gone and the router prefix stripped
        (the app also works bare on loopback)."""
        path = self.path.split("?")[0]
        if self.prefix and (path == self.prefix
                            or path.startswith(self.prefix + "/")):
            path = path[len(self.prefix):] or "/"
        return path

    def _send(self, code, body, ctype="text/html; charset=utf-8",
              extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json",
                   {"Cache-Control": "no-cache"})

    def _plain(self, code, body, ctype="text/plain; charset=utf-8",
               cache=None):
        self._send(code, body, ctype,
                   {"Cache-Control": cache} if cache else None)

    def _file(self, path, ctype, cache="no-cache"):
        try:
            with open(path, "rb") as f:
                self._send(200, f.read(), ctype,
                           {"Cache-Control": cache})
        except OSError:
            self._plain(404, b"not found")

    # ---- dispatch ----
    def handle_one_request(self):
        """Base class plus: a client that vanishes between requests (a
        keep-alive reset — e.g. curl | head closing early) is a non-event,
        not a journal traceback."""
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True

    def do_GET(self):
        self._dispatch(self.get)

    def do_HEAD(self):
        self._dispatch(self.get)

    def do_POST(self):
        self._dispatch(self.post)

    def _dispatch(self, hook):
        try:
            hook(self.route_path())
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self._json({"error": str(e)}, 500)
            except Exception:
                pass

    # ---- app hooks (override) ----
    def get(self, path):
        self._json({"error": "not found"}, 404)

    def post(self, path):
        self._json({"error": "not found"}, 404)


# --------------------------------------------------------------------------
def api_key():
    """The Open Waters API key: OW_API_KEY from the environment, else the
    mode-600 `apikey` file next to this script (never committed)."""
    key = (os.environ.get("OW_API_KEY") or "").strip()
    if key:
        return key
    try:
        with open(os.path.join(HERE, "apikey"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _headers():
    headers = {"User-Agent": UA, "Accept": "application/json"}
    key = api_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    return headers


def _iso(ts):
    """Unix seconds -> RFC 3339 UTC, the shape the API's from/to want."""
    return (datetime.fromtimestamp(ts, tz=timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"))


def _epoch(iso):
    """RFC 3339 (or ISO) string -> unix seconds, or None."""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def fetch_vessel():
    """GET the vessel's last known state; return a position dict or None."""
    req = urllib.request.Request(VESSEL_URL, headers=_headers())
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
        feature = json.loads(r.read())
    props = feature.get("properties") or {}
    coords = (feature.get("geometry") or {}).get("coordinates")
    if not coords or len(coords) < 2:
        return None  # vessel known, but its position was never heard
    return {
        "lat": coords[1],
        "lon": coords[0],
        "name": props.get("name"),
        "callsign": props.get("callsign"),
        "mmsi": props.get("mmsi", int(MMSI)),
        "sog": props.get("sog"),
        "cog": props.get("cog"),
        "heading": props.get("heading"),
        "nav_status": props.get("nav_status"),
        "destination": props.get("destination"),
        "seen": props.get("seen"),  # ISO time of the last AIS report
    }


def fetch_track_range(fix_from=None, fix_to=None, interval="0",
                      limit=HISTORY_MAX_POINTS):
    """GET the vessel /track endpoint for one window; return
    (positions, truncated). Each position is {lat, lon, time, sog, cog,
    heading, nav_status}, oldest first. `interval` is whole seconds, a
    duration such as "2m", or "0" for every position heard; `fix_from` /
    `fix_to` are RFC 3339 strings (the API defaults: from = 24 h before
    to, to = now)."""
    params = {"interval": interval, "limit": str(limit)}
    if fix_from:
        params["from"] = fix_from
    if fix_to:
        params["to"] = fix_to
    url = VESSEL_URL + "/track?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
        feature = json.loads(r.read())
    geom = feature.get("geometry") or {}
    coords = geom.get("coordinates")
    if not coords:
        return [], bool((feature.get("properties") or {}).get("truncated"))
    if geom.get("type") == "Point":
        coords = [coords]               # a single position
    props = feature.get("properties") or {}
    times = props.get("times") or []
    sogs = props.get("sog") or []
    cogs = props.get("cog") or []
    hdgs = props.get("heading") or []
    navs = props.get("nav_status") or []

    def at(arr, i):
        return arr[i] if i < len(arr) else None

    pts = []
    for i, c in enumerate(coords):
        if not c or len(c) < 2:
            continue
        pts.append({
            "lon": c[0],
            "lat": c[1],
            "time": at(times, i),
            "sog": at(sogs, i),
            "cog": at(cogs, i),
            "heading": at(hdgs, i),
            "nav_status": at(navs, i),
        })
    return pts, bool(props.get("truncated"))


# ---- the history store (persisted rolling window) ------------------------
def _fix_key(p):
    """Dedupe identity of a fix: time plus a ~1 cm-rounded position."""
    return (str(p.get("time")), round(p.get("lat") or 0.0, 7),
            round(p.get("lon") or 0.0, 7))


def _load_history():
    """Read the store from disk once at startup. A missing or corrupt file
    simply starts empty (the first poll backfills the window)."""
    with _hist_lock:
        if _history["loaded"]:
            return
        _history["loaded"] = True
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                doc = json.load(f)
            fixes = doc.get("fixes") or []
        except (OSError, ValueError):
            fixes = []
        kept = []
        for p in fixes:
            if not isinstance(p, dict) or p.get("lat") is None \
                    or p.get("lon") is None:
                continue
            if _epoch(p.get("time")) is None:
                continue     # undated fixes cannot be placed on a timeline
            kept.append(p)
        kept.sort(key=lambda p: str(p.get("time")))
        _prune_locked(kept, time.time() - HISTORY_HOURS * 3600)
        print(f"lunchbox: loaded {len(kept)} stored fixes from {DATA_FILE}",
              flush=True)


def _prune_locked(fixes, cutoff):
    """Drop fixes older than cutoff from a list, refreshing the key set."""
    _history["keys"] = set()
    kept = []
    for p in fixes:
        ts = _epoch(p.get("time"))
        if ts is not None and ts < cutoff:
            continue
        k = _fix_key(p)
        if k in _history["keys"]:
            continue
        _history["keys"].add(k)
        kept.append(p)
    _history["fixes"] = kept
    return len(kept)


def _save_history():
    """Rewrite the store atomically (temp file + rename)."""
    doc = {
        "version": 1,
        "mmsi": MMSI,
        "updated": time.time(),
        "fixes": _history["fixes"],
    }
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.replace(tmp, DATA_FILE)


def _ingest(pts):
    """Merge fetched fixes into the store; return how many were new.
    Undated fixes are dropped — the API's aligned arrays can carry null
    "where AIS marks a value not available", and a fix with no time
    cannot sit on a timeline."""
    added = 0
    with _hist_lock:
        for p in pts:
            if _epoch(p.get("time")) is None:
                continue
            k = _fix_key(p)
            if k in _history["keys"]:
                continue
            _history["keys"].add(k)
            _history["fixes"].append(p)
            added += 1
        if added:
            _history["fixes"].sort(key=lambda p: str(p.get("time")))
    return added


def _newest_ts():
    """Epoch of the newest stored fix, or None when the store is empty."""
    with _hist_lock:
        fixes = _history["fixes"]
        return _epoch(fixes[-1]["time"]) if fixes else None


def get_history():
    """The stored window for the playback slider — pure cache, never an
    upstream API call."""
    with _hist_lock:
        fixes = list(_history["fixes"])
    with _lock:
        err = _state["err"]
    return {
        "generated": time.time(),
        "hours": HISTORY_HOURS,
        "count": len(fixes),
        "fixes": fixes,
        "error": err,
    }


# ---- the background logger ------------------------------------------------
def _backfill(now):
    """(Re)build the window from the API: the full HISTORY_HOURS in one
    track request; when the vessel reported more fixes than the response
    limit, a second coarser request (one per BACKFILL_COARSE) fills the
    older gap so the whole window is covered."""
    cutoff = now - HISTORY_HOURS * 3600
    pts, truncated = fetch_track_range(fix_from=_iso(cutoff))
    if truncated:
        oldest = min((_epoch(p.get("time")) for p in pts
                      if _epoch(p.get("time")) is not None), default=None)
        if oldest is not None and oldest > cutoff + 60:
            coarse, _ = fetch_track_range(fix_from=_iso(cutoff),
                                          fix_to=_iso(oldest),
                                          interval=BACKFILL_COARSE)
            pts = coarse + pts
    return _ingest(pts)


def _poll_once():
    """One logger cycle: extend the store with anything new (or rebuild it
    when the gap is too big), prune to the window, persist, and sync the
    page cache. Returns nothing; failures raise to the loop, which keeps
    the last good store either way."""
    now = time.time()
    cutoff = now - HISTORY_HOURS * 3600
    newest = _newest_ts()
    if newest is None or newest < cutoff:
        # empty store, or downtime longer than the window: backfill
        added = _backfill(now)
    else:
        # extend: re-ask a few minutes back so late reports are not missed
        pts, _ = fetch_track_range(
            fix_from=_iso(max(newest - BACKFILL_OVERLAP, cutoff)))
        added = _ingest(pts)
    pruned = 0
    with _hist_lock:
        if added:
            _history["fixes"].sort(key=lambda p: str(p.get("time")))
        pruned = len(_history["fixes"]) - _prune_locked(
            _history["fixes"], cutoff)
        if added or pruned:
            _save_history()
        fixes = list(_history["fixes"])
    if added or pruned or fixes:
        _sync_state(fixes, now)
    print(f"lunchbox: poll ok — {added} new, {pruned} pruned, "
          f"{len(fixes)} stored", flush=True)


def _sync_state(fixes, now):
    """Fold the stored fixes into the page cache: the boat marker from the
    newest fix (name/call sign/destination from the last vessel-endpoint
    fetch, if any), the trail from the recent fixes, and a fresh
    fetched_at so pages never need to kick an upstream refresh."""
    if not fixes:
        return
    latest = fixes[-1]
    with _lock:
        meta = _state.get("meta") or {}
        cur = _state["pos"] or {}
        cur_seen = _epoch(cur.get("seen"))
        latest_ts = _epoch(latest.get("time"))
        if not (cur_seen is not None and latest_ts is not None
                and cur_seen >= latest_ts):
            # the vessel endpoint has not heard anything newer: synthesize
            # the position from the newest stored fix
            _state["pos"] = {
                "lat": latest["lat"],
                "lon": latest["lon"],
                "name": meta.get("name") or cur.get("name"),
                "callsign": meta.get("callsign") or cur.get("callsign"),
                "mmsi": int(MMSI),
                "sog": latest.get("sog"),
                "cog": latest.get("cog"),
                "heading": latest.get("heading"),
                "nav_status": latest.get("nav_status"),
                "destination": meta.get("destination")
                or cur.get("destination"),
                "seen": latest.get("time"),
            }
        trail = [p for p in fixes
                 if (latest_ts or now) - (_epoch(p.get("time")) or 0)
                 <= TRACK_MAX_AGE][-TRACK_LIMIT:]
        _state["track"] = trail
        _state["fetched_at"] = now
        _state["err"] = None


def _logger_loop():
    """The heart of requirement 1: log the window every LOG_INTERVAL
    seconds whether or not anyone is looking at the page. The first cycle
    warms the vessel metadata (one request) and backfills the store when
    needed; later cycles only extend it."""
    try:
        try:
            pos = fetch_vessel()
            with _lock:
                if pos:
                    _state["meta"] = {k: pos.get(k) for k in
                                      ("name", "callsign", "destination",
                                       "seen")}
        except Exception as exc:  # noqa: BLE001 — metadata is a nicety
            print(f"lunchbox: vessel warm-up failed: "
                  f"{type(exc).__name__}: {exc}", flush=True)
        _poll_once()
    except Exception as exc:  # noqa: BLE001
        with _lock:
            _state["err"] = f"{type(exc).__name__}: {exc}"
        print(f"lunchbox: first poll failed: {type(exc).__name__}: {exc}",
              flush=True)
    while True:
        time.sleep(LOG_INTERVAL)
        try:
            _poll_once()
        except Exception as exc:  # noqa: BLE001 — keep the last good store
            with _lock:
                _state["err"] = f"{type(exc).__name__}: {exc}"
            print(f"lunchbox: poll failed: {type(exc).__name__}: {exc}",
                  flush=True)


# ---- cache serving ---------------------------------------------------------
def _run_refresh():
    try:
        pos = fetch_vessel()
        pts, _ = fetch_track_range(interval="0", limit=TRACK_LIMIT)
        with _lock:
            _state["pos"] = pos
            _state["meta"] = {k: (pos or {}).get(k) for k in
                              ("name", "callsign", "destination", "seen")}
            _state["fetched_at"] = time.time()
            _state["err"] = None
        # the refreshed fixes join the store too (they may be newer than
        # anything the logger has seen); prune keeps the window honest
        _ingest(pts)
        with _hist_lock:
            _prune_locked(_history["fixes"],
                          time.time() - HISTORY_HOURS * 3600)
            fixes = list(_history["fixes"])
        _sync_state(fixes, time.time())
    except Exception as exc:  # keep the last good copy; surface the error
        with _lock:
            _state["err"] = f"{type(exc).__name__}: {exc}"
    finally:
        with _lock:
            _state["refreshing"] = False


def _snapshot_locked():
    now = time.time()
    age = now - _state["fetched_at"] if _state["fetched_at"] else None
    return {
        "generated": now,
        "position": _state["pos"],
        "track": _state["track"],
        "fetched_at": _state["fetched_at"] or None,
        "cache_age": age,
        "stale": age is None or age > TTL,
        "refreshing": _state["refreshing"],
        "error": _state["err"],
    }


def get_position():
    """Serve the cache; kick a background refresh when it is stale."""
    with _lock:
        snap = _snapshot_locked()
        spawn = False
        if snap["stale"] and not _state["refreshing"]:
            # auto-refresh only when the cache is stale, and never retry a
            # failing upstream more often than RETRY_GAP
            if (_state["last_attempt"] == 0.0
                    or time.time() - _state["last_attempt"] >= RETRY_GAP):
                _state["refreshing"] = True
                _state["last_attempt"] = time.time()
                spawn = True
                snap = _snapshot_locked()
    if spawn:
        threading.Thread(target=_run_refresh, daemon=True).start()
    return snap


def get_track():
    """Serve the cached trail; kick a background refresh when it is stale
    (same freshness rules as the position)."""
    snap = get_position()
    return {
        "generated": snap["generated"],
        "track": snap.get("track"),
        "fetched_at": snap["fetched_at"],
        "stale": snap["stale"],
        "refreshing": snap["refreshing"],
        "error": snap["error"],
    }


def force_refresh():
    """The refresh button: re-fetch now, however fresh the cache is."""
    with _lock:
        if _state["refreshing"]:
            return _snapshot_locked()
        _state["refreshing"] = True
        _state["last_attempt"] = time.time()
        snap = _snapshot_locked()
    threading.Thread(target=_run_refresh, daemon=True).start()
    return snap


class Handler(AppHandler):
    def get(self, path):
        if path in ("/", "/index.html"):
            self._file(os.path.join(HERE, "index.html"),
                       "text/html; charset=utf-8")
        elif path == "/favicon.svg":
            self._file(os.path.join(HERE, "favicon.svg"), "image/svg+xml",
                       cache="public, max-age=86400")
        elif path == "/api/position":
            body = json.dumps(get_position()).encode("utf-8")
            self._plain(200, body, "application/json", cache="no-cache")
        elif path == "/api/track":
            body = json.dumps(get_track()).encode("utf-8")
            self._plain(200, body, "application/json", cache="no-cache")
        elif path == "/api/history":
            body = json.dumps(get_history()).encode("utf-8")
            self._plain(200, body, "application/json", cache="no-cache")
        elif path == "/api/refresh":
            body = json.dumps(force_refresh()).encode("utf-8")
            self._plain(200, body, "application/json", cache="no-cache")
        elif path == "/healthz":
            self._plain(200, b"ok")
        else:
            self._plain(404, b"not found")


def main():
    _load_history()
    threading.Thread(target=_logger_loop, daemon=True).start()
    httpd = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"lunchbox app listening on {BIND}:{PORT}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()