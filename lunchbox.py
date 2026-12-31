#!/usr/bin/env python3
# Copyright (C) 2026 brstuckey
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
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
with a trail of recent fixes, header stats (last seen, speed), and a
refresh button.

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
    PORT                listen port (default 8105)
    BIND                listen address (default 127.0.0.1)

Caching rules: the position is only re-fetched when the cache is more than
TTL old or the page presses refresh; while a refresh runs, the last known
position keeps showing. A background thread does the fetching, so a slow or
failing upstream never blocks the page: /api/position answers from the cache
immediately and flags stale/refreshing; the page polls while a refresh runs.

Endpoints:
    /                the page (index.html)
    /api/position    cached JSON + stale/refreshing flags; kicks a
                     background refresh when the cache is stale
    /api/track       recent positions heard (oldest first), hiding any fix
                     older than TRACK_MAX_AGE — the trail behind the boat
    /api/refresh     force a re-fetch now (the refresh button)
    /healthz         ok

Stdlib only.
"""
import json
import os
import threading
import time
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
TRACK_URL = VESSEL_URL + "/track?limit=" + str(TRACK_LIMIT) + "&interval=0"
# Fixes older than this are hidden from the trail — it shows recent history
# only. A boat that has not reported for over an hour shows no trail, just
# its last-known-position marker.
TRACK_MAX_AGE = int(os.environ.get("LUNCHBOX_TRACK_MAX_AGE", "3600"))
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


# ---- shared HTTP plumbing (inlined from homeapp/lib/httpapp.py) ---------
class AppHandler(BaseHTTPRequestHandler):
    """Base handler: HTTP/1.1, Content-Length on every response, HEAD
    support, and an error contract — BrokenPipeError is swallowed, anything
    else becomes {"error": "..."} with a 500, never a stack trace."""

    protocol_version = "HTTP/1.1"
    prefix = ""            # router path prefix, stripped when present
    server_version = "Lunchbox/1.0"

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


def fetch_vessel():
    """GET the vessel's last known state; return a position dict or None."""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    key = api_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(VESSEL_URL, headers=headers)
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


def fetch_track():
    """GET the last positions heard; return a list of {lat, lon, time}
    dicts, oldest first, hiding any fix older than TRACK_MAX_AGE (empty
    when the vessel has no recent track)."""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    key = api_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(TRACK_URL, headers=headers)
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
        feature = json.loads(r.read())
    geom = feature.get("geometry") or {}
    coords = geom.get("coordinates")
    if not coords:
        return []                       # vessel known, no positions heard
    if geom.get("type") == "Point":
        coords = [coords]               # a single position
    times = (feature.get("properties") or {}).get("times") or []
    pts = []
    for i, c in enumerate(coords):
        if not c or len(c) < 2:
            continue
        pts.append({
            "lon": c[0],
            "lat": c[1],
            "time": times[i] if i < len(times) else None,
        })
    # Hide fixes older than TRACK_MAX_AGE — the trail is recent history.
    now = time.time()
    fresh = []
    for p in pts:
        iso = p.get("time")
        if iso:
            try:
                dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if now - dt.timestamp() > TRACK_MAX_AGE:
                    continue
            except ValueError:
                pass                    # unparseable time: keep the fix
        fresh.append(p)
    return fresh


def _run_refresh():
    try:
        pos = fetch_vessel()
        track = fetch_track()
        with _lock:
            _state["pos"] = pos
            _state["track"] = track
            _state["fetched_at"] = time.time()
            _state["err"] = None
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
        elif path == "/api/refresh":
            body = json.dumps(force_refresh()).encode("utf-8")
            self._plain(200, body, "application/json", cache="no-cache")
        elif path == "/healthz":
            self._plain(200, b"ok")
        else:
            self._plain(404, b"not found")


def main():
    httpd = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"lunchbox app listening on {BIND}:{PORT}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()