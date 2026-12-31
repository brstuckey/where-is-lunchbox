# Copyright (C) 2026 Brian R. Stuckey
# SPDX-License-Identifier: GPL-3.0-only
# See the LICENSE file for the full license text.
"""The 24 h history store: a persisted rolling window of AIS fixes with
dedupe by (time, lat, lon), pruning to the window, and atomic saves. The
store is the app's memory of where the boat has been; it is rebuilt from
the API only when needed (first run, or a gap too big to extend)."""
import json
import os
import threading
import time

from config import DATA_FILE, HISTORY_HOURS, MMSI
from openwaters import epoch

_hist_lock = threading.Lock()
_history = {
    "fixes": [],          # stored fixes, oldest first: {lat, lon, time,
                          #   sog, cog, heading, nav_status}
    "keys": set(),        # (time, lat, lon) of every stored fix — dedupe
    "loaded": False,      # the store has been read from disk
}


def _fix_key(p):
    """Dedupe identity of a fix: time plus a ~1 cm-rounded position."""
    return (str(p.get("time")), round(p.get("lat") or 0.0, 7),
            round(p.get("lon") or 0.0, 7))


def _prune_locked(fixes, cutoff):
    """Drop fixes older than cutoff from a list, refreshing the key set."""
    _history["keys"] = set()
    kept = []
    for p in fixes:
        ts = epoch(p.get("time"))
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


def load():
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
            if epoch(p.get("time")) is None:
                continue     # undated fixes cannot be placed on a timeline
            kept.append(p)
        kept.sort(key=lambda p: str(p.get("time")))
        _prune_locked(kept, time.time() - HISTORY_HOURS * 3600)
        print(f"lunchbox: loaded {len(kept)} stored fixes from {DATA_FILE}",
              flush=True)


def ingest(pts):
    """Merge fetched fixes into the store; return how many were new.
    Undated fixes are dropped — the API's aligned arrays can carry null
    "where AIS marks a value not available", and a fix with no time
    cannot sit on a timeline."""
    added = 0
    with _hist_lock:
        for p in pts:
            if epoch(p.get("time")) is None:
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


def newest_ts():
    """Epoch of the newest stored fix, or None when the store is empty."""
    with _hist_lock:
        fixes = _history["fixes"]
        return epoch(fixes[-1]["time"]) if fixes else None


def snapshot():
    """A copy of the stored fixes, oldest first — no pruning, no save."""
    with _hist_lock:
        return list(_history["fixes"])


def commit(cutoff, added, save):
    """Prune the store to the window and return (pruned, fixes_copy). When
    `save`, persist first if anything changed (`added` is how many fixes
    the last ingest added); a manual refresh passes save=False — it does
    not write to disk, the logger's next poll does."""
    with _hist_lock:
        pruned = len(_history["fixes"]) - _prune_locked(
            _history["fixes"], cutoff)
        if save and (added or pruned):
            _save_history()
        return pruned, list(_history["fixes"])