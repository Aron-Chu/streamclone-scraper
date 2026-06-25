"""Serialize Camoufox launches that share a Firefox profile directory."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from typing import List

logger = logging.getLogger("scraper.profile_sync")

_camoufox_profile_lock = asyncio.Lock()


def camoufox_profile_lock() -> asyncio.Lock:
    return _camoufox_profile_lock


def clear_firefox_profile_locks(profile_dir: str) -> List[str]:
    removed: List[str] = []
    for name in (".parentlock", "lock"):
        path = os.path.join(profile_dir, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
                removed.append(name)
        except OSError:
            pass
    return removed


def is_profile_lock_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return (
        "firefox is already running" in msg
        or "parentlock" in msg
        or ("profile" in msg and "lock" in msg)
        or "has been closed" in msg
    )


def pool_profile_dir(base_dir: str, pool_size: int, index: int) -> str:
    if pool_size <= 1 or index == 0:
        return base_dir
    return f"{base_dir}-pool-{index}"


def should_reset_profile_on_recycle(reason: str) -> bool:
    """Return True when a pooled profile dir should be wiped before relaunch."""
    text = (reason or "").strip().lower()
    if not text:
        return False
    markers = (
        "window_null",
        "window is null",
        "browser_retire",
        "browser_closed",
        "launch_timeout",
        "failure_threshold",
        "not_alive",
    )
    return any(marker in text for marker in markers)


def should_use_isolated_camoufox_for_profile(profile_name: str) -> bool:
    """TwitchTracker scrapes bypass the shared pooled /data/camoufox-profile path."""
    flag = os.environ.get("SCRAPER_TWITCHTRACKER_ISOLATED_BROWSER", "true").lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return (profile_name or "").lower() == "twitchtracker"


def reset_pooled_profile_dir(profile_dir: str, *, reason: str = "") -> bool:
    """Remove a corrupted pooled Camoufox profile directory before relaunch."""
    if not profile_dir or not os.path.isdir(profile_dir):
        return False
    try:
        shutil.rmtree(profile_dir, ignore_errors=True)
        os.makedirs(profile_dir, exist_ok=True)
        logger.info(
            "Reset Camoufox pooled profile dir=%s reason=%s",
            profile_dir,
            (reason or "recycle")[:160],
        )
        return True
    except OSError as exc:
        logger.warning(
            "Failed to reset Camoufox profile dir=%s reason=%s err=%s",
            profile_dir,
            (reason or "recycle")[:160],
            exc,
        )
        return False
