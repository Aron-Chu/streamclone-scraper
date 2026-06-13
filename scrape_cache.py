"""In-memory scrape result cache keyed by URL + site profile."""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Dict, Optional, Tuple

_lock = threading.Lock()
_entries: Dict[Tuple[str, str], Dict[str, Any]] = {}

_MIN_TT_DETAIL_CHART_POINTS = 3
_TT_DETAIL_PATH = re.compile(r"/streams/(\d+)(?:/|$)", re.IGNORECASE)
_TT_DETAIL_CACHE_FLOOR_MS = max(0, int(os.environ.get("SCRAPER_TT_DETAIL_CACHE_MS", "604800000")))


def cache_key(url: str, site_profile: str) -> Tuple[str, str]:
    return (url.strip(), site_profile or "generic")


def _is_twitchtracker_detail(url: str, site_profile: str) -> bool:
    if (site_profile or "").lower() != "twitchtracker":
        return False
    return bool(_TT_DETAIL_PATH.search(url))


def _tt_detail_cacheable(payload: Dict[str, Any]) -> bool:
    validation = payload.get("validation") or {}
    if validation.get("ecsPresent"):
        return True
    if int(validation.get("chartPointCount") or 0) >= _MIN_TT_DETAIL_CHART_POINTS:
        return True
    viewer = validation.get("viewerExtraction") or {}
    if int(viewer.get("pointCount") or 0) >= _MIN_TT_DETAIL_CHART_POINTS:
        return True
    return False


def _effective_max_age_ms(url: str, site_profile: str, payload: Dict[str, Any], max_age_ms: int) -> int:
    effective = max(0, max_age_ms)
    if _is_twitchtracker_detail(url, site_profile) and _tt_detail_cacheable(payload):
        if _TT_DETAIL_CACHE_FLOOR_MS > effective:
            effective = _TT_DETAIL_CACHE_FLOOR_MS
    return effective


def get(url: str, site_profile: str, max_age_ms: int) -> Optional[Dict[str, Any]]:
    if max_age_ms <= 0 and _TT_DETAIL_CACHE_FLOOR_MS <= 0:
        return None
    key = cache_key(url, site_profile)
    now = time.time()
    with _lock:
        entry = _entries.get(key)
        if not entry:
            return None
        allowed_ms = max(max_age_ms, int(entry.get("max_age_ms") or 0))
        if allowed_ms <= 0:
            return None
        age_ms = (now - entry["stored_at"]) * 1000.0
        if age_ms > allowed_ms:
            del _entries[key]
            return None
        return dict(entry["payload"])


def put(url: str, site_profile: str, payload: Dict[str, Any], max_age_ms: int = 0) -> None:
    if _is_twitchtracker_detail(url, site_profile) and not _tt_detail_cacheable(payload):
        return
    effective = _effective_max_age_ms(url, site_profile, payload, max_age_ms)
    if effective <= 0:
        return
    key = cache_key(url, site_profile)
    with _lock:
        _entries[key] = {
            "stored_at": time.time(),
            "max_age_ms": effective,
            "payload": payload,
        }


def count() -> int:
    with _lock:
        return len(_entries)


def clear() -> None:
    with _lock:
        _entries.clear()
