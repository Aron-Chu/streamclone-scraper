"""Camoufox browser process pool with per-scrape isolated contexts."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from profile_sync import clear_firefox_profile_locks, pool_profile_dir


@dataclass
class CamoufoxPoolEntry:
    index: int
    cm: Any
    browser: Any
    created_at: float
    contexts_served: int = 0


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

    async def start(self) -> None:
        if self._started:
            return
        for idx in range(self.size):
            entry = await self._launch_entry(idx)
            await self._queue.put(entry)
        self._started = True

    async def stop(self) -> None:
        while not self._queue.empty():
            entry = await self._queue.get()
            await self._close_entry(entry)
        self._started = False

    async def acquire(self) -> Tuple[CamoufoxPoolEntry, int]:
        started = time.time()
        entry = await self._queue.get()
        wait_ms = int((time.time() - started) * 1000)
        return entry, wait_ms

    async def release(self, entry: CamoufoxPoolEntry, *, recycle: bool = False) -> None:
        if recycle or not await self._entry_alive(entry):
            entry = await self._recycle_entry(entry)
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
            entry = await self._recycle_entry(entry)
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

    async def _recycle_entry(self, entry: CamoufoxPoolEntry) -> CamoufoxPoolEntry:
        await self._close_entry(entry)
        return await self._launch_entry(entry.index)

    def _entry_expired(self, entry: CamoufoxPoolEntry) -> bool:
        age_seconds = time.time() - entry.created_at
        if age_seconds >= self.browser_ttl_seconds:
            return True
        if entry.contexts_served >= self.context_ttl_requests:
            return True
        return False
