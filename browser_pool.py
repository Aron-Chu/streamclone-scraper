"""Camoufox browser process pool with per-scrape isolated contexts."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from browser_lifecycle import should_retire_after_failures
from profile_sync import clear_firefox_profile_locks, pool_profile_dir, reset_pooled_profile_dir, should_reset_profile_on_recycle

logger = logging.getLogger("scraper.browser_pool")


@dataclass
class CamoufoxPoolEntry:
    index: int
    cm: Any
    browser: Any
    created_at: float
    contexts_served: int = 0
    consecutive_failures: int = 0
    last_failure_reason: Optional[str] = None
    retire_count: int = 0
    last_retire_reason: Optional[str] = None

    def record_failure(self, reason: str, *, max_failures: int) -> bool:
        self.consecutive_failures += 1
        self.last_failure_reason = reason[:160]
        return should_retire_after_failures(self.consecutive_failures, max_failures=max_failures)

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.last_failure_reason = None

    def note_retire(self, reason: str) -> None:
        self.retire_count += 1
        self.last_retire_reason = reason[:160]
        self.consecutive_failures = 0
        self.last_failure_reason = None


class CamoufoxBrowserPool:
    def __init__(
        self,
        *,
        size: int,
        browser_ttl_seconds: int,
        context_ttl_requests: int,
        headless: bool,
        geoip: bool,
    ) -> None:
        self.size = max(1, size)
        self.browser_ttl_seconds = max(60, browser_ttl_seconds)
        self.context_ttl_requests = max(1, context_ttl_requests)
        self.headless = headless
        self.geoip = geoip
        self._queue: asyncio.Queue[CamoufoxPoolEntry] = asyncio.Queue()
        self._started = False
        self._entries: Dict[int, CamoufoxPoolEntry] = {}
        self._retire_after_failures = max(
            1,
            int(__import__("os").environ.get("SCRAPER_BROWSER_RETIRE_AFTER_FAILURES", "3")),
        )

    def stats(self) -> Dict[str, Any]:
        return {
            "size": self.size,
            "started": self._started,
            "retire_after_failures": self._retire_after_failures,
            "entries": [
                {
                    "index": entry.index,
                    "contexts_served": entry.contexts_served,
                    "consecutive_failures": entry.consecutive_failures,
                    "last_failure_reason": entry.last_failure_reason,
                    "retire_count": entry.retire_count,
                    "last_retire_reason": entry.last_retire_reason,
                    "age_seconds": int(time.time() - entry.created_at),
                }
                for entry in sorted(self._entries.values(), key=lambda item: item.index)
            ],
        }

    async def start(self) -> None:
        if self._started:
            return
        for idx in range(self.size):
            entry = await self._launch_entry(idx)
            self._entries[idx] = entry
            await self._queue.put(entry)
        self._started = True

    async def stop(self) -> None:
        while not self._queue.empty():
            entry = await self._queue.get()
            await self._close_entry(entry)
        self._entries.clear()
        self._started = False

    async def acquire(self) -> Tuple[CamoufoxPoolEntry, int]:
        started = time.time()
        entry = await self._queue.get()
        wait_ms = int((time.time() - started) * 1000)
        return entry, wait_ms

    async def release(self, entry: CamoufoxPoolEntry, *, recycle: bool = False, reason: str = "") -> None:
        if recycle:
            entry.note_retire(reason or entry.last_failure_reason or "recycle")
        if recycle or not await self._entry_alive(entry):
            logger.info(
                "Recycling Camoufox pool entry index=%s reason=%s failures=%s contexts_served=%s",
                entry.index,
                reason or entry.last_retire_reason or "not_alive",
                entry.consecutive_failures,
                entry.contexts_served,
            )
            entry = await self._recycle_entry(entry, reason=reason or entry.last_retire_reason or "not_alive")
        await self._queue.put(entry)

    async def _entry_alive(self, entry: CamoufoxPoolEntry) -> bool:
        try:
            browser = entry.browser
            if browser is None:
                return False
            is_connected = getattr(browser, "is_connected", None)
            if callable(is_connected):
                return bool(is_connected())
        except Exception:
            return False
        return True

    async def new_context(
        self,
        *,
        proxy_config: Optional[Dict[str, Any]],
        storage_state: Optional[Dict[str, Any]],
        user_agent: str,
        viewport: Dict[str, int],
    ) -> Tuple[Any, CamoufoxPoolEntry, int]:
        if not self._started:
            await self.start()
        entry, wait_ms = await self.acquire()
        if self._entry_expired(entry) or not await self._entry_alive(entry):
            entry = await self._recycle_entry(entry, reason=reason or entry.last_retire_reason or "not_alive")
        entry.contexts_served += 1
        return entry.browser, entry, wait_ms

    async def _launch_entry(self, index: int) -> CamoufoxPoolEntry:
        import os

        from camoufox.async_api import AsyncCamoufox

        base_dir = os.environ.get(
            "CAMOUFOX_PERSISTENT_PROFILE",
            os.environ.get("BROWSER_PROFILE_DIR", "/data/camoufox-profile"),
        )
        profile_dir = pool_profile_dir(base_dir, self.size, index)
        os.makedirs(profile_dir, exist_ok=True)
        clear_firefox_profile_locks(profile_dir)
        cm = AsyncCamoufox(
            headless=self.headless,
            geoip=self.geoip,
            persistent_context=True,
            user_data_dir=profile_dir,
        )
        browser = await cm.__aenter__()
        return CamoufoxPoolEntry(
            index=index,
            cm=cm,
            browser=browser,
            created_at=time.time(),
        )

    async def _close_entry(self, entry: CamoufoxPoolEntry) -> None:
        try:
            await entry.cm.__aexit__(None, None, None)
        except Exception:
            pass

    async def _recycle_entry(self, entry: CamoufoxPoolEntry, *, reason: str = "") -> CamoufoxPoolEntry:
        import os

        await self._close_entry(entry)
        if should_reset_profile_on_recycle(reason):
            base_dir = os.environ.get(
                "CAMOUFOX_PERSISTENT_PROFILE",
                os.environ.get("BROWSER_PROFILE_DIR", "/data/camoufox-profile"),
            )
            profile_dir = pool_profile_dir(base_dir, self.size, entry.index)
            reset_pooled_profile_dir(profile_dir, reason=reason or entry.last_retire_reason or "recycle")
        new_entry = await self._launch_entry(entry.index)
        if entry.last_retire_reason:
            new_entry.retire_count = entry.retire_count
            new_entry.last_retire_reason = entry.last_retire_reason
        self._entries[entry.index] = new_entry
        return new_entry

    def _entry_expired(self, entry: CamoufoxPoolEntry) -> bool:
        age_seconds = time.time() - entry.created_at
        if age_seconds >= self.browser_ttl_seconds:
            return True
        if entry.contexts_served >= self.context_ttl_requests:
            return True
        return False
