"""Serialize Camoufox launches that share a Firefox profile directory."""

from __future__ import annotations

import asyncio
import os
from typing import List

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
