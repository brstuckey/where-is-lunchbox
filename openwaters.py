# Copyright (C) 2026 Brian R. Stuckey
# SPDX-License-Identifier: GPL-3.0-only
# See the LICENSE file for the full license text.
"""The Open Waters AIS client: the API key, request headers, the two vessel
endpoints the app reads, and the timestamp helpers the API's RFC 3339
format needs. Every request sends a User-Agent naming this app, per their
policy."""
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from config import (FETCH_TIMEOUT, HISTORY_MAX_POINTS, HERE, MMSI, UA,
                    VESSEL_URL)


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


def iso(ts):
    """Unix seconds -> RFC 3339 UTC, the shape the API's from/to want."""
    return (datetime.fromtimestamp(ts, tz=timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"))


def epoch(value):
    """RFC 3339 (or ISO) string -> unix seconds, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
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