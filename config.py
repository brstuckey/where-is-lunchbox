# Copyright (C) 2026 Brian R. Stuckey
# SPDX-License-Identifier: GPL-3.0-only
# See the LICENSE file for the full license text.
"""Configuration for the Lunchbox app: every env-var-derived constant in
one place, so the rest of the code reads settings from a single source of
truth. See README.md for what each one does."""
import os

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