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

This module is the app's core: the serving cache, the background logger,
the routes, and the entry point. It is split across a few stdlib-only
modules beside it — `config.py` (the env-var settings), `httpapp.py` (the
shared HTTP plumbing), `openwaters.py` (the AIS client), and `history.py`
(the persisted 24 h store). Configuration (env vars; see README.md):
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
from http.server import ThreadingHTTPServer

from config import (BACKFILL_COARSE, BACKFILL_OVERLAP, BIND, HERE,
                    HISTORY_HOURS, LOG_INTERVAL, MMSI, PORT, RETRY_GAP,
                    TRACK_LIMIT, TRACK_MAX_AGE, TTL)
from history import commit, ingest, load, newest_ts, snapshot
from httpapp import AppHandler
from openwaters import epoch, fetch_track_range, fetch_vessel, iso

_lock = threading.Lock()
_state = {
    "pos": None,          # last good position dict (or None)
    "track": None,        # last positions heard, oldest first (or None)
    "fetched_at": 0.0,    # when the cache was last successfully refreshed
    "err": None,          # last upstream error (None when all is well)
    "refreshing": False,  # a background fetch is running
    "last_attempt": 0.0,  # when the last fetch (ok or not) was started
}


# ---- the background logger ------------------------------------------------
def _backfill(now):
    """(Re)build the window from the API: the full HISTORY_HOURS in one
    track request; when the vessel reported more fixes than the response
    limit, a second coarser request (one per BACKFILL_COARSE) fills the
    older gap so the whole window is covered."""
    cutoff = now - HISTORY_HOURS * 3600
    pts, truncated = fetch_track_range(fix_from=iso(cutoff))
    if truncated:
        oldest = min((epoch(p.get("time")) for p in pts
                      if epoch(p.get("time")) is not None), default=None)
        if oldest is not None and oldest > cutoff + 60:
            coarse, _ = fetch_track_range(fix_from=iso(cutoff),
                                          fix_to=iso(oldest),
                                          interval=BACKFILL_COARSE)
            pts = coarse + pts
    return ingest(pts)


def _poll_once():
    """One logger cycle: extend the store with anything new (or rebuild it
    when the gap is too big), prune to the window, persist, and sync the
    page cache. Returns nothing; failures raise to the loop, which keeps
    the last good store either way."""
    now = time.time()
    cutoff = now - HISTORY_HOURS * 3600
    newest = newest_ts()
    if newest is None or newest < cutoff:
        # empty store, or downtime longer than the window: backfill
        added = _backfill(now)
    else:
        # extend: re-ask a few minutes back so late reports are not missed
        pts, _ = fetch_track_range(
            fix_from=iso(max(newest - BACKFILL_OVERLAP, cutoff)))
        added = ingest(pts)
    pruned, fixes = commit(cutoff, added, save=True)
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
        cur_seen = epoch(cur.get("seen"))
        latest_ts = epoch(latest.get("time"))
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
                 if (latest_ts or now) - (epoch(p.get("time")) or 0)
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
        # anything the logger has seen); prune keeps the window honest. A
        # manual refresh does not write to disk — the logger's next poll
        # persists whatever the store holds.
        added = ingest(pts)
        pruned, fixes = commit(time.time() - HISTORY_HOURS * 3600,
                               added, save=False)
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


def get_history():
    """The stored window for the playback slider — pure cache, never an
    upstream API call."""
    fixes = snapshot()
    with _lock:
        err = _state["err"]
    return {
        "generated": time.time(),
        "hours": HISTORY_HOURS,
        "count": len(fixes),
        "fixes": fixes,
        "error": err,
    }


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
    load()
    threading.Thread(target=_logger_loop, daemon=True).start()
    httpd = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"lunchbox app listening on {BIND}:{PORT}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()