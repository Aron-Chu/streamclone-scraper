import asyncio
import base64
import hashlib
import json
import os
import logging
import datetime
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from playwright.async_api import async_playwright
from playwright_stealth import Stealth
from bs4 import BeautifulSoup
from markdownify import markdownify as md

from browser_pool import CamoufoxBrowserPool
from browser_lifecycle import (
    close_orphan_pages,
    close_page_safely,
    classify_browser_error,
    is_browser_retire_error,
)
from profile_sync import (
    camoufox_profile_lock,
    clear_firefox_profile_locks,
    is_profile_lock_error,
    should_use_isolated_camoufox_for_profile,
)
from challenge_handler import PYDOLL_CDP_URL, fetch_with_pydoll
from protection import (
    detect_cloudflare_state,
    is_access_protected_state,
    wait_for_cloudflare_resolution,
)
from proxy_pool import build_proxy_config as build_pool_proxy_config, proxy_pool_count
from scrape_cache import count as scrape_cache_count
from scrape_cache import get as scrape_cache_get
from scrape_cache import put as scrape_cache_put
from sessions import load_session, session_count
from site_profiles import (
    ScrapeContext,
    extract_login_from_url,
    extract_stream_id_from_url,
    has_twitchtracker_viewer_chart,
    post_process_html,
    proxy_attempts,
    resolve_profile,
    validate_html,
    wait_after_navigation,
)

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("scraper")

app = FastAPI(title="Streamclone Scraper Microservice", version="1.0.0")

# Global Playwright instance, browser, and stealth helper references
playwright_instance = None
browser = None
warm_persistent_context = None
stealth = Stealth()

CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Proxy setup from environment variables (pool module reads PROXY_* env)
PROXY_BYPASS = os.environ.get("PROXY_BYPASS", None)      # comma-separated bypass hosts
SCRAPER_BROWSER = os.environ.get("SCRAPER_BROWSER", "camoufox").strip().lower()  # camoufox | chromium | cdp | pydoll
CHALLENGE_FALLBACK_ENABLED = os.environ.get("CHALLENGE_FALLBACK_ENABLED", "false").lower() in ("1", "true", "yes")
CDP_URL = os.environ.get("CDP_URL", None) or None
CDP_EPHEMERAL = os.environ.get("SCRAPER_CDP_EPHEMERAL", "false").lower() in ("1", "true", "yes")
CDP_DEBUG_PORT = int(os.environ.get("CDP_DEBUG_PORT", "9222"))
CDP_CHROME_PATH = os.environ.get("CDP_CHROME_PATH", "").strip()
CAMOUFOX_GEOIP = os.environ.get("CAMOUFOX_GEOIP", "false").lower() in ("1", "true", "yes")
CAMOUFOX_PROFILE_DIR = os.environ.get(
    "CAMOUFOX_PERSISTENT_PROFILE",
    os.environ.get("BROWSER_PROFILE_DIR", "/data/camoufox-profile"),
)
ALLOW_MOCK_FALLBACK = os.environ.get("SCRAPER_ALLOW_MOCK_FALLBACK", "false").lower() in ("1", "true", "yes")
# Ephemeral headless: launch browser only per scrape, close after (no desktop window, frees RAM).
# Pooled Camoufox (false) reuses warm browsers — preferred for production / compose defaults.
EPHEMERAL_BROWSER = os.environ.get("SCRAPER_EPHEMERAL_BROWSER", "false").lower() in ("1", "true", "yes")
HEADLESS = os.environ.get("SCRAPER_HEADLESS", "true").lower() in ("1", "true", "yes")
BROWSER_PROFILE_DIR = os.environ.get("BROWSER_PROFILE_DIR", "/data/chrome-profile")
SCRAPER_MAX_CONCURRENT = max(1, int(os.environ.get("SCRAPER_MAX_CONCURRENT", "1")))
SCRAPER_BROWSER_POOL_SIZE = max(1, int(os.environ.get("SCRAPER_BROWSER_POOL_SIZE", "1")))
SCRAPER_CONTEXT_TTL_REQUESTS = max(1, int(os.environ.get("SCRAPER_CONTEXT_TTL_REQUESTS", "25")))
SCRAPER_BROWSER_TTL_SECONDS = max(60, int(os.environ.get("SCRAPER_BROWSER_TTL_SECONDS", "900")))
SCRAPER_BLOCK_RESOURCES = os.environ.get("SCRAPER_BLOCK_RESOURCES", "false").lower() in ("1", "true", "yes")
SCRAPER_TWITCHTRACKER_BLOCK_IMAGES = os.environ.get("SCRAPER_TWITCHTRACKER_BLOCK_IMAGES", "false").lower() in ("1", "true", "yes")
SCRAPER_TWITCHTRACKER_BLOCK_CSS = os.environ.get("SCRAPER_TWITCHTRACKER_BLOCK_CSS", "false").lower() in ("1", "true", "yes")
SCRAPER_BROWSER_RETIRE_AFTER_FAILURES = max(
    1, int(os.environ.get("SCRAPER_BROWSER_RETIRE_AFTER_FAILURES", "3"))
)
SCRAPER_TWITCHTRACKER_ISOLATED_BROWSER = os.environ.get(
    "SCRAPER_TWITCHTRACKER_ISOLATED_BROWSER", "true"
).lower() in ("1", "true", "yes")
SCRAPER_RETRY_MAX = max(1, int(os.environ.get("SCRAPER_RETRY_MAX", "3")))
SCRAPER_RETRY_MIN_MS = max(0, int(os.environ.get("SCRAPER_RETRY_MIN_MS", "2000")))
SCRAPER_RETRY_MAX_MS = max(SCRAPER_RETRY_MIN_MS, int(os.environ.get("SCRAPER_RETRY_MAX_MS", "12000")))


def is_browser_dead_error(err: Exception | str) -> bool:
    return is_browser_retire_error(err)


def _pool_recycle_reason(err: Exception | str) -> str:
    reason = classify_browser_error(err)
    if reason == "window_null_new_page":
        return "window_null"
    if reason == "browser_closed":
        return "browser_closed"
    if reason == "launch_timeout":
        return "launch_timeout"
    return "browser_retire"


_cdp_launch_lock = asyncio.Lock()
_camoufox_semaphore = asyncio.Semaphore(SCRAPER_MAX_CONCURRENT)
_inflight_scrapes: Dict[str, asyncio.Task] = {}
_inflight_scrapes_lock = asyncio.Lock()
_camoufox_pool: Optional[CamoufoxBrowserPool] = None


def build_proxy_config(
    use_proxy: bool,
    target_host: str = "",
    proxy_id: Optional[str] = None,
    pool_type: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    return build_pool_proxy_config(
        use_proxy=use_proxy,
        target_host=target_host,
        proxy_id=proxy_id,
        pool_type=pool_type,
    )


def scraper_mode() -> str:
    if SCRAPER_BROWSER == "camoufox":
        return "camoufox"
    if SCRAPER_BROWSER == "pydoll":
        return "pydoll"
    if SCRAPER_BROWSER == "cdp":
        if CDP_EPHEMERAL:
            return "cdp_ephemeral"
        return "cdp"
    if EPHEMERAL_BROWSER:
        return "ephemeral_headless"
    return "warm_headless"


def default_chrome_path() -> str:
    if CDP_CHROME_PATH:
        return CDP_CHROME_PATH
    if sys.platform == "win32":
        return r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    if sys.platform == "darwin":
        return "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    for name in ("google-chrome-stable", "google-chrome", "chromium-browser", "chromium", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return "google-chrome"


async def wait_for_cdp_port(port: int, timeout: float = 20.0) -> None:
    import socket

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            await asyncio.sleep(0.25)
    raise TimeoutError(f"CDP port {port} not ready after {timeout}s")


def launch_ephemeral_cdp_chrome(profile_dir: str) -> subprocess.Popen:
    chrome = default_chrome_path()
    args = [
        chrome,
        f"--remote-debugging-port={CDP_DEBUG_PORT}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
    ]
    if HEADLESS:
        args.append("--headless=new")
    logger.info("Launching ephemeral CDP Chrome: %s (port=%s, headless=%s)", chrome, CDP_DEBUG_PORT, HEADLESS)
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def ensure_playwright():
    global playwright_instance
    if not playwright_instance:
        logger.info("Starting Playwright runtime...")
        playwright_instance = await async_playwright().start()


async def connect_cdp_browser():
    global browser
    if browser:
        return
    import socket
    from urllib.parse import urlparse, urlunparse

    await ensure_playwright()
    resolved_cdp_url = CDP_URL
    try:
        parsed = urlparse(CDP_URL)
        if parsed.hostname:
            ip = socket.gethostbyname(parsed.hostname)
            netloc = f"{ip}:{parsed.port}" if parsed.port else ip
            resolved_cdp_url = urlunparse(parsed._replace(netloc=netloc))
            logger.info(f"Resolved CDP host '{parsed.hostname}' to IP '{ip}'. URL: {resolved_cdp_url}")
    except Exception as resolve_err:
        logger.warning(f"Failed to resolve CDP hostname '{CDP_URL}': {str(resolve_err)}")

    logger.info(f"Connecting to external Chrome over CDP: {resolved_cdp_url}")
    browser = await playwright_instance.chromium.connect_over_cdp(resolved_cdp_url)
    logger.info("Connected to external CDP browser.")


async def launch_warm_browser():
    global browser
    if browser:
        return
    await ensure_playwright()
    browser = await playwright_instance.chromium.launch(
        headless=HEADLESS,
        args=CHROMIUM_ARGS,
    )
    logger.info("Warm headless Chromium started (reused across scrapes).")


class ScrapeSession:
    """Owns a Playwright browser context for one scrape; closes it when done if ephemeral."""

    def __init__(
        self,
        context,
        ephemeral: bool,
        uses_cdp: bool,
        chrome_process: Optional[subprocess.Popen] = None,
        cdp_browser=None,
        profile_dir: Optional[str] = None,
        owned_context: bool = False,
        uses_camoufox: bool = False,
        camoufox_cm=None,
        release_callback=None,
        pool_entry=None,
    ):
        self.context = context
        self.ephemeral = ephemeral
        self.uses_cdp = uses_cdp
        self.chrome_process = chrome_process
        self.cdp_browser = cdp_browser
        self.profile_dir = profile_dir
        self.owned_context = owned_context
        self.uses_camoufox = uses_camoufox
        self.camoufox_cm = camoufox_cm
        self.release_callback = release_callback
        self.pool_entry = pool_entry

    async def close(self):
        pooled_camoufox = (
            self.uses_camoufox
            and self.release_callback is not None
            and not self.ephemeral
            and self.camoufox_cm is None
        )
        if self.context and self.owned_context and not pooled_camoufox:
            try:
                await self.context.close()
            except Exception as close_err:
                logger.warning(f"Error closing browser context: {close_err}")

        if self.cdp_browser:
            try:
                await self.cdp_browser.close()
            except Exception as close_err:
                logger.warning(f"Error closing CDP browser connection: {close_err}")

        if self.chrome_process:
            try:
                self.chrome_process.terminate()
                self.chrome_process.wait(timeout=5)
                logger.info("Terminated ephemeral CDP Chrome (resources released).")
            except Exception as close_err:
                logger.warning(f"Error terminating CDP Chrome: {close_err}")
                try:
                    self.chrome_process.kill()
                except Exception:
                    pass

        if self.profile_dir and os.path.isdir(self.profile_dir):
            logger.info(
                "cleanup_start scrape_mode=%s profile_path=%s",
                getattr(self, "scrape_mode", "unknown"),
                self.profile_dir,
            )
            try:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
                logger.info(
                    "cleanup_ok scrape_mode=%s profile_path=%s",
                    getattr(self, "scrape_mode", "unknown"),
                    self.profile_dir,
                )
            except Exception as cleanup_err:
                logger.warning(f"Error removing CDP profile dir: {cleanup_err}")

        if self.camoufox_cm:
            logger.info(
                "cleanup_start scrape_mode=%s",
                getattr(self, "scrape_mode", "unknown"),
            )
            try:
                await self.camoufox_cm.__aexit__(None, None, None)
                logger.info(
                    "cleanup_ok scrape_mode=%s",
                    getattr(self, "scrape_mode", "unknown"),
                )
            except Exception as close_err:
                logger.warning(f"Error closing Camoufox: {close_err}")
            if getattr(self, "_camoufox_slot_held", False):
                _camoufox_semaphore.release()
            if getattr(self, "_camoufox_profile_lock_held", False):
                camoufox_profile_lock().release()
                logger.info("Camoufox profile lock released (ephemeral=%s)", self.ephemeral)
        if self.release_callback:
            try:
                await self.release_callback()
            except Exception as release_err:
                logger.warning(f"Error releasing browser pool slot: {release_err}")

        if pooled_camoufox and self.context:
            closed = await close_orphan_pages(self.context)
            if closed:
                logger.info("Closed %d orphan Camoufox page(s) after scrape", closed)

        if self.uses_camoufox or self.uses_cdp:
            return

        if self.ephemeral and self.context:
            try:
                await self.context.close()
                logger.info("Closed ephemeral headless browser (resources released).")
            except Exception as close_err:
                logger.warning(f"Error closing ephemeral browser: {close_err}")
        elif not EPHEMERAL_BROWSER and self.context and not CDP_URL:
            try:
                await self.context.close()
            except Exception as close_err:
                logger.warning(f"Error closing browser context: {close_err}")


async def open_camoufox_isolated_session(
    *,
    site_profile_name: str,
    use_proxy: bool = True,
    target_host: str = "",
    proxy_config: Optional[Dict[str, Any]] = None,
    proxy_id: Optional[str] = None,
    pool_type: Optional[str] = None,
) -> ScrapeSession:
    """Fresh non-persistent Camoufox per scrape — avoids pooled /data/camoufox-profile."""
    from camoufox.async_api import AsyncCamoufox

    if proxy_config is None:
        proxy_config = build_proxy_config(
            use_proxy, target_host, proxy_id=proxy_id, pool_type=pool_type
        )

    queue_start = time.time()
    await _camoufox_semaphore.acquire()
    queue_wait_ms = int((time.time() - queue_start) * 1000)
    scrape_mode = "ephemeral"
    logger.info(
        "Camoufox isolated session scrape_mode=%s site=%s profile_path=none queue_wait_ms=%d max_concurrent=%d",
        scrape_mode,
        site_profile_name,
        queue_wait_ms,
        SCRAPER_MAX_CONCURRENT,
    )

    camoufox_cm = AsyncCamoufox(headless=HEADLESS, geoip=CAMOUFOX_GEOIP)
    try:
        browser = await camoufox_cm.__aenter__()
    except Exception as launch_err:
        _camoufox_semaphore.release()
        logger.warning(
            "new_page_failed scrape_mode=%s reason=launch_error err=%s",
            scrape_mode,
            launch_err,
        )
        raise

    context = browser if hasattr(browser, "new_page") else await browser.new_context()
    session = ScrapeSession(
        context,
        ephemeral=True,
        uses_cdp=False,
        uses_camoufox=True,
        camoufox_cm=camoufox_cm,
        owned_context=False,
        profile_dir=None,
    )
    session._camoufox_slot_held = True  # type: ignore[attr-defined]
    session.queue_wait_ms = queue_wait_ms  # type: ignore[attr-defined]
    session.scrape_mode = scrape_mode  # type: ignore[attr-defined]
    return session


async def open_camoufox_session(
    use_proxy: bool = True,
    target_host: str = "",
    proxy_config: Optional[Dict[str, Any]] = None,
    storage_state: Optional[Dict[str, Any]] = None,
    proxy_id: Optional[str] = None,
    pool_type: Optional[str] = None,
) -> ScrapeSession:
    global _camoufox_pool
    from camoufox.async_api import AsyncCamoufox

    if proxy_config is None:
        proxy_config = build_proxy_config(
            use_proxy, target_host, proxy_id=proxy_id, pool_type=pool_type
        )

    if EPHEMERAL_BROWSER:
        queue_start = time.time()
        await _camoufox_semaphore.acquire()
        queue_wait_ms = int((time.time() - queue_start) * 1000)
        await camoufox_profile_lock().acquire()
        os.makedirs(CAMOUFOX_PROFILE_DIR, exist_ok=True)
        removed_locks = clear_firefox_profile_locks(CAMOUFOX_PROFILE_DIR)
        logger.info(
            "Camoufox ephemeral launch (profile_lock held): profile=%s removed_locks=%s queue_wait_ms=%d max_concurrent=%d",
            CAMOUFOX_PROFILE_DIR,
            removed_locks,
            queue_wait_ms,
            SCRAPER_MAX_CONCURRENT,
        )
        camoufox_cm = AsyncCamoufox(
            headless=HEADLESS,
            geoip=CAMOUFOX_GEOIP,
            persistent_context=True,
            user_data_dir=CAMOUFOX_PROFILE_DIR,
        )
        try:
            context = await camoufox_cm.__aenter__()
        except Exception as launch_err:
            if is_profile_lock_error(launch_err):
                clear_firefox_profile_locks(CAMOUFOX_PROFILE_DIR)
                try:
                    context = await camoufox_cm.__aenter__()
                except Exception:
                    camoufox_profile_lock().release()
                    _camoufox_semaphore.release()
                    raise
            else:
                camoufox_profile_lock().release()
                _camoufox_semaphore.release()
                raise
        session = ScrapeSession(
            context,
            ephemeral=True,
            uses_cdp=False,
            uses_camoufox=True,
            camoufox_cm=camoufox_cm,
            owned_context=True,
        )
        session._camoufox_slot_held = True  # type: ignore[attr-defined]
        session._camoufox_profile_lock_held = True  # type: ignore[attr-defined]
        session.queue_wait_ms = queue_wait_ms  # type: ignore[attr-defined]
        return session

    if _camoufox_pool is None:
        _camoufox_pool = CamoufoxBrowserPool(
            size=SCRAPER_BROWSER_POOL_SIZE,
            browser_ttl_seconds=SCRAPER_BROWSER_TTL_SECONDS,
            context_ttl_requests=SCRAPER_CONTEXT_TTL_REQUESTS,
            headless=HEADLESS,
            geoip=CAMOUFOX_GEOIP,
        )
        await _camoufox_pool.start()
    context, pool_entry, queue_wait_ms = await _camoufox_pool.new_context(
        proxy_config=proxy_config,
        storage_state=storage_state,
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 800},
    )

    release_state = {"recycle": False, "reason": ""}

    async def _release_pool_slot():
        if _camoufox_pool is not None:
            await _camoufox_pool.release(
                pool_entry,
                recycle=release_state["recycle"],
                reason=release_state.get("reason") or "",
            )

    session = ScrapeSession(
        context,
        ephemeral=False,
        uses_cdp=False,
        uses_camoufox=True,
        owned_context=True,
        release_callback=_release_pool_slot,
        pool_entry=pool_entry,
    )
    session.queue_wait_ms = queue_wait_ms  # type: ignore[attr-defined]
    session._pool_release_state = release_state  # type: ignore[attr-defined]
    return session


async def open_scrape_session(
    use_proxy: bool = True,
    target_host: str = "",
    proxy_config: Optional[Dict[str, Any]] = None,
    storage_state: Optional[Dict[str, Any]] = None,
    proxy_id: Optional[str] = None,
    pool_type: Optional[str] = None,
    site_profile_name: str = "generic",
) -> ScrapeSession:
    global warm_persistent_context

    if proxy_config is None:
        proxy_config = build_proxy_config(use_proxy, target_host, proxy_id=proxy_id, pool_type=pool_type)

    if SCRAPER_BROWSER == "camoufox":
        if should_use_isolated_camoufox_for_profile(site_profile_name):
            return await open_camoufox_isolated_session(
                site_profile_name=site_profile_name,
                use_proxy=use_proxy,
                target_host=target_host,
                proxy_config=proxy_config,
                proxy_id=proxy_id,
                pool_type=pool_type,
            )
        return await open_camoufox_session(
            use_proxy=use_proxy,
            target_host=target_host,
            proxy_config=proxy_config,
            storage_state=storage_state,
            proxy_id=proxy_id,
            pool_type=pool_type,
        )

    if SCRAPER_BROWSER == "cdp" and CDP_EPHEMERAL:
        async with _cdp_launch_lock:
            profile_dir = tempfile.mkdtemp(prefix="scraper-cdp-")
            proc = launch_ephemeral_cdp_chrome(profile_dir)
            try:
                await wait_for_cdp_port(CDP_DEBUG_PORT)
                await ensure_playwright()
                cdp_browser = await playwright_instance.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{CDP_DEBUG_PORT}"
                )
                context = await cdp_browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1280, "height": 800},
                    storage_state=storage_state,
                )
                await stealth.apply_stealth_async(context)
                return ScrapeSession(
                    context,
                    ephemeral=True,
                    uses_cdp=True,
                    chrome_process=proc,
                    cdp_browser=cdp_browser,
                    profile_dir=profile_dir,
                    owned_context=True,
                )
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                shutil.rmtree(profile_dir, ignore_errors=True)
                raise

    if SCRAPER_BROWSER == "cdp" and CDP_URL:
        await connect_cdp_browser()
        # Always use a fresh stealth context — the default CDP context often gets 403 on TwitchTracker.
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 800},
            proxy=proxy_config,
            storage_state=storage_state,
        )
        await stealth.apply_stealth_async(context)
        logger.info("Using fresh CDP browser context with stealth.")
        return ScrapeSession(context, ephemeral=False, uses_cdp=True, owned_context=True)

    if SCRAPER_BROWSER == "cdp":
        raise RuntimeError("SCRAPER_BROWSER=cdp requires CDP_URL or SCRAPER_CDP_EPHEMERAL=true")

    if proxy_config:
        logger.info(f"Scrape session WITH proxy: {proxy_config.get('server')}")
    else:
        logger.info("Scrape session WITHOUT proxy")

    if EPHEMERAL_BROWSER:
        await ensure_playwright()
        os.makedirs(BROWSER_PROFILE_DIR, exist_ok=True)
        logger.info(
            "Launching ephemeral headless browser (profile=%s, headless=%s)",
            BROWSER_PROFILE_DIR,
            HEADLESS,
        )
        launch_kwargs = dict(
            headless=HEADLESS,
            args=CHROMIUM_ARGS,
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 800},
            device_scale_factor=1,
            is_mobile=False,
            has_touch=False,
            proxy=proxy_config,
        )
        if storage_state:
            launched = await playwright_instance.chromium.launch(
                headless=HEADLESS,
                args=CHROMIUM_ARGS,
            )
            context = await launched.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1280, "height": 800},
                device_scale_factor=1,
                is_mobile=False,
                has_touch=False,
                proxy=proxy_config,
                storage_state=storage_state,
            )
        else:
            context = await playwright_instance.chromium.launch_persistent_context(
                BROWSER_PROFILE_DIR,
                **launch_kwargs,
            )
        await stealth.apply_stealth_async(context)
        return ScrapeSession(context, ephemeral=True, uses_cdp=False)

    await launch_warm_browser()
    context = await browser.new_context(
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 800},
        device_scale_factor=1,
        is_mobile=False,
        has_touch=False,
        proxy=proxy_config,
        storage_state=storage_state,
    )
    await stealth.apply_stealth_async(context)
    return ScrapeSession(context, ephemeral=False, uses_cdp=False)


@app.on_event("startup")
async def startup_event():
    global _camoufox_pool
    logger.info(
        "Scraper ready (browser=%s, mode=%s, ephemeral=%s, headless=%s, profile=%s)",
        SCRAPER_BROWSER,
        scraper_mode(),
        EPHEMERAL_BROWSER,
        HEADLESS,
        CAMOUFOX_PROFILE_DIR if SCRAPER_BROWSER == "camoufox" else BROWSER_PROFILE_DIR,
    )
    if SCRAPER_BROWSER == "cdp" and CDP_URL and not CDP_EPHEMERAL:
        try:
            await connect_cdp_browser()
        except Exception as e:
            logger.warning(f"CDP connect on startup failed (will retry per scrape): {e}")
    elif SCRAPER_BROWSER == "camoufox" and not EPHEMERAL_BROWSER:
        _camoufox_pool = CamoufoxBrowserPool(
            size=SCRAPER_BROWSER_POOL_SIZE,
            browser_ttl_seconds=SCRAPER_BROWSER_TTL_SECONDS,
            context_ttl_requests=SCRAPER_CONTEXT_TTL_REQUESTS,
            headless=HEADLESS,
            geoip=CAMOUFOX_GEOIP,
        )
        await _camoufox_pool.start()
    elif SCRAPER_BROWSER == "chromium" and not EPHEMERAL_BROWSER:
        await launch_warm_browser()


@app.on_event("shutdown")
async def shutdown_event():
    global playwright_instance, browser, warm_persistent_context, _camoufox_pool
    logger.info("Shutting down scraper browser resources...")
    if warm_persistent_context:
        await warm_persistent_context.close()
        warm_persistent_context = None
    if browser:
        await browser.close()
        browser = None
    if _camoufox_pool:
        await _camoufox_pool.stop()
        _camoufox_pool = None
    if playwright_instance:
        await playwright_instance.stop()
        playwright_instance = None
    logger.info("Scraper shut down.")

class ScrapeRequest(BaseModel):
    url: str
    formats: List[str] = Field(default=["html"])
    onlyMainContent: bool = Field(default=False)
    useProxy: Optional[bool] = Field(default=None)
    maxAge: int = Field(default=300000)
    timeout: int = Field(default=30000)
    siteProfile: Optional[str] = Field(default=None)
    waitForSelector: Optional[str] = Field(default=None)
    waitUntil: str = Field(default="domcontentloaded")
    scrollSteps: int = Field(default=0)
    postLoadDelayMs: int = Field(default=0)
    storageState: Optional[Dict[str, Any]] = Field(default=None)
    sessionId: Optional[str] = Field(default=None)
    proxyPoolType: Optional[str] = Field(default=None)
    screenshot: Optional[str] = Field(default=None, description="png or jpeg")

class ScrapeTiming(BaseModel):
    queueWaitMs: int = 0
    sessionOpenMs: int = 0
    navigationMs: int = 0
    cloudflareDetectMs: int = 0
    challengeHandlerMs: int = 0
    profileWaitMs: int = 0
    postProcessMs: int = 0
    teardownMs: int = 0
    cacheHit: bool = False


class ScrapeResponseData(BaseModel):
    html: Optional[str] = None
    rawHtml: Optional[str] = None
    markdown: Optional[str] = None
    screenshot: Optional[str] = None
    usedProxy: bool = False
    usedPydollFallback: bool = False
    responseTimeMs: int = 0
    siteProfile: Optional[str] = None
    sessionId: Optional[str] = None
    timing: Optional[ScrapeTiming] = None
    validation: Optional[Dict[str, Any]] = None
    protection: Optional[Dict[str, Any]] = None

class ScrapeResponse(BaseModel):
    success: bool
    data: Optional[ScrapeResponseData] = None
    error: Optional[str] = None

def generate_all_mock_streams(login: str) -> List[dict]:
    # Set random seed based on login name to keep mock data stable per streamer
    seed = sum(ord(c) for c in login)
    random.seed(seed)
    
    # Stable reference time (hourly)
    now = datetime.datetime.utcnow().replace(minute=0, second=0, microsecond=0)
    
    categories = ["Just Chatting", "Valorant", "League of Legends", "GTA V", "Minecraft", "Apex Legends"]
    titles = [
        "Chilling and reacting", 
        "Subathon Day 5!", 
        "Ranked games with friends", 
        "Reacting to drama + gameplay", 
        "Minecraft speedrun attempt #45",
        "Just chatting then doing some gaming",
        "Reacting to LSF posts",
        "Co-op gameplay with friends"
    ]
    
    streams = []
    for i in range(12):
        # Stream start date (every 2-3 days in the past)
        days_ago = i * 2 + random.randint(0, 1)
        stream_date = now - datetime.timedelta(days=days_ago)
        # Random start hour
        stream_date = stream_date.replace(hour=random.randint(12, 22), minute=random.randint(0, 59))
        
        stream_id = str(random.randint(319600000000, 319699999999))
        duration = random.randint(180, 480) # 3 to 8 hours
        duration_hrs = round(duration / 60, 1)
        
        # Determine average viewers based on streamer name
        if login.lower() == "xqc":
            avg_viewers = random.randint(40000, 65000)
        elif login.lower() == "sodapoppin":
            avg_viewers = random.randint(15000, 25000)
        else:
            avg_viewers = random.randint(5000, 12000)
            
        peak_viewers = int(avg_viewers * random.uniform(1.3, 1.8))
        followers_gained = random.randint(100, 1500)
        views_gained = random.randint(5000, 50000)
        
        title = random.choice(titles)
        cat = random.choice(categories)
        
        streams.append({
            "id": stream_id,
            "date": stream_date,
            "duration": duration,
            "duration_hrs": duration_hrs,
            "avg_viewers": avg_viewers,
            "peak_viewers": peak_viewers,
            "followers_gained": followers_gained,
            "views_gained": views_gained,
            "title": title,
            "category": cat
        })
    return streams

def generate_mock_twitchtracker_streams(login: str) -> str:
    streams = generate_all_mock_streams(login)
    rows = []
    for s in streams:
        date_str_data_order = s["date"].strftime("%Y-%m-%d %H:%M")
        date_str_display = s["date"].strftime("%d/%b/%Y %H:%M")
        
        row_html = f"""
        <tr>
            <td nowrap data-order="{date_str_data_order}"><a href="/{login}/streams/{s["id"]}"><span>{date_str_display}</span></a></td>
            <td data-order="{s["duration"]}"><span>{s["duration_hrs"]} <small>hrs</small></span></td>
            <td><span>{s["avg_viewers"]:,}</span></td>
            <td><span>{s["peak_viewers"]:,}</span></td>
            <td><span>{s["followers_gained"]:,}</span></td>
            <td><span>{s["views_gained"]:,}</span></td>
            <td class="status">{s["title"]}</td>
            <td class="games"><img data-original-title="{s["category"]}"></td>
        </tr>
        """
        rows.append(row_html)
        
    html = f"""
    <table id="streams" class="streams-table table-responsive">
        <thead>
            <tr>
                <th>Date</th>
                <th>Duration</th>
                <th>Avg Viewers</th>
                <th>Peak Viewers</th>
                <th>Followers Gained</th>
                <th>Views Gained</th>
                <th>Title</th>
                <th>Games</th>
            </tr>
        </thead>
        <tbody>
            {"".join(rows)}
        </tbody>
    </table>
    """
    return html

def generate_mock_svg_path(stream_id: str) -> str:
    seed = sum(ord(c) for c in stream_id)
    random.seed(seed)
    points = []
    num_points = 60
    y = 200.0
    points.append(f"M 0 {y:.1f}")
    for i in range(1, num_points):
        x = (1000.0 / (num_points - 1)) * i
        progress = i / num_points
        if progress < 0.2:
            target = 100.0 + random.uniform(-30, 30)
        elif progress > 0.8:
            target = 250.0 + random.uniform(-20, 20)
        else:
            target = 120.0 + random.uniform(-70, 70)
        y = y + (target - y) * 0.3
        y = max(40.0, min(280.0, y))
        points.append(f"L {x:.1f} {y:.1f}")
    return " ".join(points)

def generate_mock_twitchtracker_stream_detail(login: str, stream_id: str) -> str:
    streams = generate_all_mock_streams(login)
    info = None
    for s in streams:
        if s["id"] == stream_id:
            info = s
            break
            
    if not info:
        # Fallback if stream_id doesn't match
        now = datetime.datetime.utcnow().replace(minute=0, second=0, microsecond=0)
        info = {
            "id": stream_id,
            "date": now - datetime.timedelta(days=2),
            "duration": 300,
            "avg_viewers": 10000,
            "peak_viewers": 15000,
            "title": f"Stream {stream_id}",
            "category": "Just Chatting"
        }
        
    date_str = info["date"].strftime("%Y-%m-%d %H:%M:%S")
    svg_path_d = generate_mock_svg_path(stream_id)
    
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>{info["title"]} - {login} - Stats</title>
    </head>
    <body>
        <div class="stream-timestamp-dt">{date_str}</div>
        <div class="to-time-lg">{info["duration"]}</div>
        <div class="g-x-s-label">Stream duration</div>
        <div class="to-number">{info["peak_viewers"]}</div>
        <div class="g-x-s-label">Peak viewers</div>
        
        <div id="stream-games">
            <div class="g-x-wrapper">
                <a class="g-x-s-title">{info["category"]}</a>
                <img src="https://example.com/box.jpg">
                <div class="to-time-lg">{info["duration"]}</div>
            </div>
        </div>
        
        <svg width="1000" height="300">
            <path fill="none" d="{svg_path_d}" />
        </svg>
    </body>
    </html>
    """
    return html

def prepare_scrape_response(
    html_content: str,
    requested_formats: List[str],
    start_time: float,
    used_proxy: bool = False,
    screenshot_b64: Optional[str] = None,
    site_profile: Optional[str] = None,
    session_id: Optional[str] = None,
    timing: Optional[ScrapeTiming] = None,
    parsed_html: Optional[str] = None,
    validation: Optional[Dict[str, Any]] = None,
    protection: Optional[Dict[str, Any]] = None,
) -> ScrapeResponse:
    body = parsed_html if parsed_html is not None else html_content
    if validation is None:
        validation = build_validation_payload(
            profile_name=site_profile or "generic",
            html_content=html_content,
            cloudflare_state="unknown",
            validation_error=None,
        )
    response_data = ScrapeResponseData(
        usedProxy=used_proxy,
        responseTimeMs=int((time.time() - start_time) * 1000),
        siteProfile=site_profile,
        sessionId=session_id,
        timing=timing,
        validation=validation,
        protection=protection,
    )
    if "html" in requested_formats:
        response_data.html = body
    if "rawHtml" in requested_formats:
        response_data.rawHtml = html_content
    if "markdown" in requested_formats:
        response_data.markdown = md(body, heading_style="ATX")
    if screenshot_b64 and ("screenshot" in requested_formats or screenshot_b64):
        response_data.screenshot = screenshot_b64
    return ScrapeResponse(success=True, data=response_data)


def _log_scrape_phases(url: str, timing: ScrapeTiming, total_ms: int) -> None:
    logger.info(
        "scrape phase complete url=%s total_ms=%d queue_wait_ms=%d session_open_ms=%d "
        "navigation_ms=%d cloudflare_detect_ms=%d challenge_handler_ms=%d profile_wait_ms=%d "
        "post_process_ms=%d teardown_ms=%d cache_hit=%s",
        url,
        total_ms,
        timing.queueWaitMs,
        timing.sessionOpenMs,
        timing.navigationMs,
        timing.cloudflareDetectMs,
        timing.challengeHandlerMs,
        timing.profileWaitMs,
        timing.postProcessMs,
        timing.teardownMs,
        timing.cacheHit,
    )


def _response_from_cache(
    cached: Dict[str, Any],
    requested_formats: List[str],
    start_time: float,
    site_profile: str,
) -> ScrapeResponse:
    timing = ScrapeTiming(cacheHit=True)
    response_data = ScrapeResponseData(
        usedProxy=cached.get("usedProxy", False),
        responseTimeMs=int((time.time() - start_time) * 1000),
        siteProfile=site_profile,
        sessionId=cached.get("sessionId"),
        timing=timing,
        validation=cached.get("validation"),
        protection=cached.get("protection"),
    )
    if "html" in requested_formats and cached.get("html"):
        response_data.html = cached["html"]
    if "rawHtml" in requested_formats and cached.get("rawHtml"):
        response_data.rawHtml = cached["rawHtml"]
    if "markdown" in requested_formats and cached.get("markdown"):
        response_data.markdown = cached["markdown"]
    _log_scrape_phases(cached.get("url", ""), timing, response_data.responseTimeMs)
    return ScrapeResponse(success=True, data=response_data)


def resolve_storage_state(req: ScrapeRequest) -> tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    storage_state = req.storageState
    proxy_id: Optional[str] = None
    session_id = req.sessionId
    if session_id:
        try:
            record, vault_state = load_session(session_id)
            storage_state = vault_state
            proxy_id = record.proxy_id
        except Exception as err:
            raise HTTPException(status_code=400, detail=f"sessionId load failed: {err}") from err
    return storage_state, proxy_id, session_id


def build_scrape_key(req: ScrapeRequest, profile_name: str) -> str:
    parsed = urlparse(req.url)
    normalized_url = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"
    if parsed.query:
        normalized_url = f"{normalized_url}?{parsed.query}"
    options = {
        "formats": sorted(req.formats or []),
        "onlyMainContent": req.onlyMainContent,
        "useProxy": req.useProxy,
        "waitForSelector": req.waitForSelector,
        "waitUntil": req.waitUntil,
        "scrollSteps": req.scrollSteps,
        "postLoadDelayMs": req.postLoadDelayMs,
        "timeout": req.timeout,
        "screenshot": req.screenshot,
    }
    options_hash = hashlib.sha256(json.dumps(options, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return "|".join(
        (
            normalized_url,
            profile_name,
            options_hash,
            req.sessionId or "",
        )
    )


def _parse_duration_minutes_from_html(html_content: str) -> int:
    hm = re.search(
        r'g-x-s-value">\s*(\d+)\s*<small>h</small>\s*(\d+)\s*<small>m</small>\s*</div>\s*<div class="g-x-s-label[^"]*">Stream duration</div>',
        html_content,
        re.IGNORECASE | re.DOTALL,
    )
    if hm:
        total = int(hm.group(1)) * 60 + int(hm.group(2))
        if total > 0:
            return total
    legacy = re.search(
        r'to-time-lg">(\d+)</div>\s*<div class="g-x-s-label[^>]*>Stream duration</div>',
        html_content,
        re.IGNORECASE,
    )
    if legacy:
        value = int(legacy.group(1))
        if value > 0:
            return value
    plain = re.search(
        r'g-x-s-value">\s*([\d,]+)\s*</div>\s*<div class="g-x-s-label[^"]*">Stream duration</div>',
        html_content,
        re.IGNORECASE,
    )
    if plain:
        value = int(plain.group(1).replace(",", ""))
        if value > 0:
            return value
    return 0


def _viewer_extraction_block(html_content: str) -> Dict[str, Any]:
    lower_html = html_content.lower()
    ecs_present = 'id="ecs"' in html_content
    injected = 'id="streamclone-viewer-chart"' in html_content
    chart_point_count = html_content.count('"x":')
    if chart_point_count == 0 and injected:
        chart_point_count = max(chart_point_count, html_content.count('{"x":'))
    if chart_point_count == 0 and ecs_present:
        chart_point_count = max(chart_point_count, lower_html.count("],["), 1)
    if ecs_present:
        method = "ecs"
    elif injected:
        method = "injection"
    elif "highcharts" in lower_html and "<svg" in lower_html:
        method = "svg"
    else:
        method = "ecs"
    return {
        "method": method,
        "pointCount": chart_point_count,
        "durationMinutes": _parse_duration_minutes_from_html(html_content),
        "injectedHighcharts": injected,
    }


def build_validation_payload(
    *,
    profile_name: str,
    html_content: str,
    cloudflare_state: str,
    validation_error: Optional[str],
) -> Dict[str, Any]:
    lower_html = html_content.lower()
    rows = html_content.count("<tr")
    ecs_present = 'id="ecs"' in html_content
    chart_series = lower_html.count("highcharts-series")
    chart_point_count = html_content.count('"x":')
    if chart_point_count == 0 and 'id="streamclone-viewer-chart"' in html_content:
        chart_point_count = max(chart_point_count, html_content.count('{"x":'))
    if chart_point_count == 0 and ecs_present:
        chart_point_count = max(chart_point_count, lower_html.count("],["), 1)
    payload: Dict[str, Any] = {
        "ok": validation_error is None,
        "profile": profile_name,
        "htmlSize": len(html_content),
        "rows": rows,
        "chartSeries": chart_series,
        "ecsPresent": ecs_present,
        "chartPointCount": chart_point_count,
        "cloudflareState": cloudflare_state,
    }
    if profile_name == "twitchtracker" and (
        ecs_present
        or 'id="streamclone-viewer-chart"' in html_content
        or "stream-timestamp-dt" in html_content
    ):
        payload["viewerExtraction"] = _viewer_extraction_block(html_content)
    if validation_error:
        payload["reason"] = validation_error
    return payload


def build_protection_payload(cloudflare_state: str) -> Dict[str, str]:
    return {
        "provider": "cloudflare",
        "state": cloudflare_state,
    }


def build_error_response(
    *,
    start_time: float,
    error_code: str,
    should_use_proxy: bool,
    profile_name: str,
    session_id: Optional[str],
    timing: ScrapeTiming,
    validation: Optional[Dict[str, Any]] = None,
    protection: Optional[Dict[str, Any]] = None,
) -> ScrapeResponse:
    response_data = ScrapeResponseData(
        usedProxy=should_use_proxy,
        responseTimeMs=int((time.time() - start_time) * 1000),
        siteProfile=profile_name,
        sessionId=session_id,
        timing=timing,
        validation=validation,
        protection=protection,
    )
    return ScrapeResponse(success=False, error=error_code, data=response_data)


async def maybe_enable_resource_blocking(page, profile_name: str, cloudflare_state: str) -> None:
    if not SCRAPER_BLOCK_RESOURCES:
        return
    if cloudflare_state not in ("none", "resolved"):
        return

    async def _route(route, request):
        resource_type = request.resource_type
        if profile_name == "twitchtracker":
            if resource_type == "image" and SCRAPER_TWITCHTRACKER_BLOCK_IMAGES:
                await route.abort()
                return
            if resource_type == "stylesheet" and SCRAPER_TWITCHTRACKER_BLOCK_CSS:
                await route.abort()
                return
            await route.continue_()
            return

        if resource_type in ("image", "font", "media"):
            await route.abort()
            return
        await route.continue_()

    await page.route("**/*", _route)


@app.post("/v2/scrape", response_model=ScrapeResponse)
async def scrape_endpoint(req: ScrapeRequest):
    try:
        profile = resolve_profile(req.url, req.siteProfile)
        profile_name = profile.name
    except ValueError as err:
        return ScrapeResponse(success=False, error=str(err))

    scrape_key = build_scrape_key(req, profile_name)
    async with _inflight_scrapes_lock:
        existing = _inflight_scrapes.get(scrape_key)
        if existing:
            logger.info("coalescing scrape request key=%s", scrape_key)
            return await existing
        task = asyncio.create_task(_scrape_endpoint_impl(req, profile, profile_name))
        _inflight_scrapes[scrape_key] = task
    try:
        return await task
    finally:
        async with _inflight_scrapes_lock:
            current = _inflight_scrapes.get(scrape_key)
            if current is task:
                _inflight_scrapes.pop(scrape_key, None)


async def _scrape_endpoint_impl(req: ScrapeRequest, profile, profile_name: str) -> ScrapeResponse:
    start_time = time.time()
    logger.info("Received scrape request for URL: %s", req.url)

    storage_state, proxy_id, session_id = resolve_storage_state(req)

    valid_formats = {"html", "markdown", "rawHtml", "screenshot"}
    requested_formats = [f for f in req.formats if f in valid_formats]
    if not requested_formats:
        requested_formats = ["html"]
    shot_fmt = (req.screenshot or "").lower()
    if shot_fmt in ("png", "jpeg", "jpg") and "screenshot" not in requested_formats:
        requested_formats.append("screenshot")

    login = extract_login_from_url(req.url)
    stream_id = extract_stream_id_from_url(req.url)
    target_host = urlparse(req.url).hostname or ""
    ctx = ScrapeContext(
        url=req.url,
        timeout_ms=req.timeout,
        wait_for_selector=req.waitForSelector,
        wait_until=req.waitUntil or "domcontentloaded",
        scroll_steps=max(0, req.scrollSteps),
        post_load_delay_ms=max(0, req.postLoadDelayMs),
        login=login,
        stream_id=stream_id,
    )

    proxy_attempt_list = proxy_attempts(
        req.url,
        req.useProxy,
        req,
        scraper_browser=SCRAPER_BROWSER,
        cdp_url=CDP_URL,
        cdp_ephemeral=CDP_EPHEMERAL,
    )
    is_twitchtracker = profile_name == "twitchtracker"
    wait_until = req.waitUntil or "domcontentloaded"
    if wait_until not in ("load", "domcontentloaded", "networkidle", "commit"):
        wait_until = "domcontentloaded"

    if req.maxAge > 0 and not session_id and not storage_state:
        cached = scrape_cache_get(req.url, profile_name, req.maxAge)
        if cached:
            cached["url"] = req.url
            return _response_from_cache(cached, requested_formats, start_time, profile_name)

    last_error = "scrape failed"
    for attempt_idx, should_use_proxy in enumerate(proxy_attempt_list):
        for retry_idx in range(SCRAPER_RETRY_MAX):
            if retry_idx > 0:
                delay_ms = random.randint(SCRAPER_RETRY_MIN_MS, SCRAPER_RETRY_MAX_MS)
                logger.info(
                    "Humanized retry %d/%d after %dms for %s (proxy=%s, last_error=%s)",
                    retry_idx + 1,
                    SCRAPER_RETRY_MAX,
                    delay_ms,
                    req.url,
                    should_use_proxy,
                    last_error,
                )
                await asyncio.sleep(delay_ms / 1000.0)
            session = None
            page = None
            timing = ScrapeTiming()
            used_pydoll_fallback = SCRAPER_BROWSER == "pydoll"
            try:
                if SCRAPER_BROWSER == "pydoll":
                    proxy_config = build_proxy_config(
                        should_use_proxy,
                        target_host,
                        proxy_id=proxy_id,
                        pool_type=req.proxyPoolType,
                    )
                    tt_timeout = max(req.timeout, 90000 if is_twitchtracker else req.timeout)
                    pydoll_result = await fetch_with_pydoll(
                        req.url,
                        headless=HEADLESS,
                        cdp_url=PYDOLL_CDP_URL or CDP_URL,
                        proxy_config=proxy_config,
                        timeout_ms=tt_timeout,
                        stream_id=stream_id,
                    )
                    timing.challengeHandlerMs = pydoll_result.challenge_handler_ms
                    timing.navigationMs = timing.challengeHandlerMs
                    if pydoll_result.error:
                        raise Exception(pydoll_result.error)
                    cloudflare_state = pydoll_result.cloudflare_state
                    protection = build_protection_payload(cloudflare_state)
                    if is_access_protected_state(cloudflare_state):
                        last_error = "cloudflare_challenge_or_block"
                        logger.warning(
                            "Pydoll scrape still protected (state=%s, proxy=%s, retry %d/%d)",
                            cloudflare_state,
                            should_use_proxy,
                            retry_idx + 1,
                            SCRAPER_RETRY_MAX,
                        )
                        continue
                    html_content = pydoll_result.html
                else:
                    session_open_start = time.time()
                    session = await open_scrape_session(
                        use_proxy=should_use_proxy,
                        target_host=target_host,
                        storage_state=storage_state,
                        proxy_id=proxy_id,
                        pool_type=req.proxyPoolType,
                        site_profile_name=profile_name,
                    )
                    timing.sessionOpenMs = int((time.time() - session_open_start) * 1000)
                    timing.queueWaitMs = int(getattr(session, "queue_wait_ms", 0) or 0)
                    context = session.context
                    scrape_mode = getattr(session, "scrape_mode", "pooled")
                    profile_path = session.profile_dir or (
                        "none" if scrape_mode == "ephemeral" else CAMOUFOX_PROFILE_DIR
                    )
                    if session.uses_camoufox and not session.ephemeral:
                        orphan_closed = await close_orphan_pages(context)
                        if orphan_closed:
                            logger.info(
                                "Closed %d stale Camoufox page(s) before scrape",
                                orphan_closed,
                            )
                    logger.info(
                        "new_page_start scrape_mode=%s profile_path=%s site=%s",
                        scrape_mode,
                        profile_path,
                        profile_name,
                    )
                    try:
                        page = await context.new_page()
                    except Exception as new_page_err:
                        reason = classify_browser_error(new_page_err)
                        logger.warning(
                            "new_page_failed scrape_mode=%s reason=%s err=%s",
                            scrape_mode,
                            reason,
                            new_page_err,
                        )
                        raise
                    logger.info("new_page_ok scrape_mode=%s site=%s", scrape_mode, profile_name)

                    page.set_default_navigation_timeout(req.timeout)
                    page.set_default_timeout(req.timeout)

                    logger.info(
                        "Navigating to %s (profile=%s, proxy=%s, proxy_attempt %d/%d, retry %d/%d)...",
                        req.url,
                        profile_name,
                        should_use_proxy,
                        attempt_idx + 1,
                        len(proxy_attempt_list),
                        retry_idx + 1,
                        SCRAPER_RETRY_MAX,
                    )
                    nav_start = time.time()
                    response = await page.goto(req.url, wait_until=wait_until)
                    timing.navigationMs = int((time.time() - nav_start) * 1000)
                    if not response:
                        raise Exception("Page navigation returned no response object.")
                    if response.status >= 400:
                        logger.warning("Target site returned status: %s", response.status)

                    detect_start = time.time()
                    cloudflare_state = await detect_cloudflare_state(page, status_code=response.status)
                    if is_access_protected_state(cloudflare_state):
                        cf_wait_ms = min(req.timeout, 90000 if is_twitchtracker else 30000)
                        cloudflare_state = await wait_for_cloudflare_resolution(
                            page, response.status, cf_wait_ms
                        )
                    timing.cloudflareDetectMs = int((time.time() - detect_start) * 1000)
                    protection = build_protection_payload(cloudflare_state)
                    if is_access_protected_state(cloudflare_state):
                        if CHALLENGE_FALLBACK_ENABLED:
                            logger.info(
                                "Passive Cloudflare wait failed; attempting Pydoll challenge handler for %s",
                                req.url,
                            )
                            if page:
                                try:
                                    await page.close()
                                except Exception:
                                    pass
                                page = None
                            if session:
                                await session.close()
                                session = None
                            proxy_config = build_proxy_config(
                                should_use_proxy,
                                target_host,
                                proxy_id=proxy_id,
                                pool_type=req.proxyPoolType,
                            )
                            challenge_start = time.time()
                            pydoll_result = await fetch_with_pydoll(
                                req.url,
                                headless=HEADLESS,
                                cdp_url=PYDOLL_CDP_URL or CDP_URL,
                                proxy_config=proxy_config,
                                timeout_ms=max(req.timeout, 90000 if is_twitchtracker else req.timeout),
                                stream_id=stream_id,
                            )
                            timing.challengeHandlerMs = int((time.time() - challenge_start) * 1000)
                            used_pydoll_fallback = True
                            if pydoll_result.error:
                                last_error = pydoll_result.error
                                continue
                            cloudflare_state = pydoll_result.cloudflare_state
                            protection = build_protection_payload(cloudflare_state)
                            if is_access_protected_state(cloudflare_state):
                                last_error = "cloudflare_challenge_or_block"
                                logger.warning(
                                    "Pydoll fallback still protected (state=%s, proxy=%s, retry %d/%d)",
                                    cloudflare_state,
                                    should_use_proxy,
                                    retry_idx + 1,
                                    SCRAPER_RETRY_MAX,
                                )
                                continue
                            html_content = pydoll_result.html
                        else:
                            last_error = "cloudflare_challenge_or_block"
                            logger.warning(
                                "%s (proxy=%s, retry %d/%d) — will humanize-retry",
                                last_error,
                                should_use_proxy,
                                retry_idx + 1,
                                SCRAPER_RETRY_MAX,
                            )
                            continue
                    else:
                        await maybe_enable_resource_blocking(page, profile_name, cloudflare_state)

                        wait_start = time.time()
                        await wait_after_navigation(page, profile, ctx)
                        timing.profileWaitMs = int((time.time() - wait_start) * 1000)

                        post_start = time.time()
                        try:
                            html_content = await page.content()
                        except Exception as content_err:
                            logger.warning("Failed to get page content: %s", content_err)
                            try:
                                await page.wait_for_load_state("load", timeout=5000)
                            except Exception:
                                pass
                            html_content = await page.content()

                        html_content = await post_process_html(html_content, page, profile, ctx)
                        timing.postProcessMs = int((time.time() - post_start) * 1000)

                if ALLOW_MOCK_FALLBACK and is_twitchtracker:
                    if stream_id:
                        has_timestamp = "stream-timestamp-dt" in html_content or "stream on " in html_content
                        has_duration = "Stream duration" in html_content or "Peak viewers" in html_content
                        if not (has_timestamp or has_duration):
                            mock_html = generate_mock_twitchtracker_stream_detail(login, stream_id)
                            return prepare_scrape_response(
                                mock_html, requested_formats, start_time,
                                used_proxy=should_use_proxy, site_profile=profile_name, session_id=session_id,
                                protection=build_protection_payload(cloudflare_state),
                            )
                    elif 'id="streams"' not in html_content and 'class="streams-table' not in html_content:
                        mock_html = generate_mock_twitchtracker_streams(login)
                        return prepare_scrape_response(
                            mock_html, requested_formats, start_time,
                            used_proxy=should_use_proxy, site_profile=profile_name, session_id=session_id,
                            protection=build_protection_payload(cloudflare_state),
                        )

                parsed_html = html_content
                if req.onlyMainContent:
                    soup = BeautifulSoup(html_content, "html.parser")
                    main_elem = soup.find("main") or soup.find("article") or soup.find("div", {"id": "content"}) or soup.find("div", {"class": "content"})
                    if main_elem:
                        parsed_html = str(main_elem)
                    else:
                        body_elem = soup.find("body")
                        if body_elem:
                            parsed_html = str(body_elem)

                validation_error = validate_html(html_content, profile, ctx)
                validation_payload = build_validation_payload(
                    profile_name=profile_name,
                    html_content=html_content,
                    cloudflare_state=cloudflare_state,
                    validation_error=validation_error,
                )
                if validation_error:
                    last_error = validation_error
                    logger.warning(
                        "%s (proxy=%s, retry %d/%d)",
                        last_error,
                        should_use_proxy,
                        retry_idx + 1,
                        SCRAPER_RETRY_MAX,
                    )
                    if ALLOW_MOCK_FALLBACK and is_twitchtracker:
                        if stream_id:
                            mock_html = generate_mock_twitchtracker_stream_detail(login, stream_id)
                        else:
                            mock_html = generate_mock_twitchtracker_streams(login)
                        return prepare_scrape_response(
                            mock_html, requested_formats, start_time,
                            used_proxy=should_use_proxy, site_profile=profile_name, session_id=session_id,
                            validation=validation_payload,
                            protection=build_protection_payload(cloudflare_state),
                        )
                    continue

                screenshot_b64 = None
                if page and ("screenshot" in requested_formats or shot_fmt in ("png", "jpeg", "jpg")):
                    shot_type = "jpeg" if shot_fmt in ("jpeg", "jpg") else "png"
                    shot_bytes = await page.screenshot(type=shot_type, full_page=True)
                    screenshot_b64 = base64.b64encode(shot_bytes).decode("ascii")

                total_ms = int((time.time() - start_time) * 1000)

                response_data = ScrapeResponseData(
                    usedProxy=should_use_proxy,
                    usedPydollFallback=used_pydoll_fallback,
                    responseTimeMs=total_ms,
                    siteProfile=profile_name,
                    sessionId=session_id,
                    timing=timing,
                    validation=validation_payload,
                    protection=build_protection_payload(cloudflare_state),
                )
                if "html" in requested_formats:
                    response_data.html = parsed_html
                if "rawHtml" in requested_formats:
                    response_data.rawHtml = html_content
                if "markdown" in requested_formats:
                    response_data.markdown = md(parsed_html, heading_style="ATX")
                if screenshot_b64:
                    response_data.screenshot = screenshot_b64

                if req.maxAge > 0 and not session_id:
                    scrape_cache_put(
                        req.url,
                        profile_name,
                        {
                            "html": response_data.html,
                            "rawHtml": response_data.rawHtml,
                            "markdown": response_data.markdown,
                            "usedProxy": should_use_proxy,
                            "sessionId": session_id,
                            "validation": validation_payload,
                            "protection": build_protection_payload(cloudflare_state),
                        },
                        req.maxAge,
                    )

                _log_scrape_phases(req.url, timing, total_ms)
                logger.info("Successfully scraped URL: %s in %sms", req.url, total_ms)
                pool_entry = getattr(session, "pool_entry", None)
                if pool_entry is not None:
                    pool_entry.record_success()
                return ScrapeResponse(success=True, data=response_data)

            except HTTPException:
                raise
            except Exception as e:
                last_error = str(e)
                pool_entry = getattr(session, "pool_entry", None) if session else None
                pool_state = getattr(session, "_pool_release_state", None) if session else None
                if session and is_browser_retire_error(e):
                    reason = _pool_recycle_reason(e)
                    if isinstance(pool_state, dict):
                        pool_state["recycle"] = True
                        pool_state["reason"] = reason
                    if pool_entry is not None and _camoufox_pool is not None:
                        if pool_entry.record_failure(
                            reason,
                            max_failures=_camoufox_pool._retire_after_failures,
                        ):
                            if isinstance(pool_state, dict):
                                pool_state["recycle"] = True
                                pool_state["reason"] = "failure_threshold"
                logger.warning(
                    "Scrape attempt failed (proxy=%s, retry %d/%d): %s",
                    should_use_proxy,
                    retry_idx + 1,
                    SCRAPER_RETRY_MAX,
                    e,
                )
            finally:
                teardown_start = time.time()
                if page:
                    await close_page_safely(page)
                if session:
                    await session.close()
                if timing.sessionOpenMs or timing.navigationMs:
                    timing.teardownMs = int((time.time() - teardown_start) * 1000)

    if ALLOW_MOCK_FALLBACK and is_twitchtracker:
        logger.warning("All scrape attempts failed for TwitchTracker URL. Falling back to mock.")
        if stream_id:
            mock_html = generate_mock_twitchtracker_stream_detail(login, stream_id)
        else:
            mock_html = generate_mock_twitchtracker_streams(login)
        return prepare_scrape_response(
            mock_html, requested_formats, start_time,
            site_profile=profile_name, session_id=session_id,
            validation={
                "ok": False,
                "profile": profile_name,
                "htmlSize": len(mock_html),
                "rows": mock_html.count("<tr"),
                "chartSeries": 0,
                "ecsPresent": False,
                "chartPointCount": 0,
                "cloudflareState": "unknown_protection",
                "reason": "mock_fallback",
            },
            protection=build_protection_payload("unknown_protection"),
        )

    logger.error("Error scraping %s: %s", req.url, last_error)
    failure_validation = {
        "ok": False,
        "profile": profile_name,
        "htmlSize": 0,
        "rows": 0,
        "chartSeries": 0,
        "ecsPresent": False,
        "chartPointCount": 0,
        "cloudflareState": "unknown_protection",
        "reason": last_error,
    }
    return build_error_response(
        start_time=start_time,
        error_code=last_error,
        should_use_proxy=False,
        profile_name=profile_name,
        session_id=session_id,
        timing=ScrapeTiming(),
        validation=failure_validation,
        protection=build_protection_payload("unknown_protection"),
    )

# Endpoint to mock TwitchTracker Summary API
@app.get("/channels/summary/{login}")
def channels_summary(login: str):
    logger.info(f"Serving mock TwitchTracker summary for streamer: {login}")
    
    # Deterministic seeding based on login name to keep stats consistent
    seed = sum(ord(c) for c in login)
    random.seed(seed)
    
    avg_viewers = random.randint(8000, 22000)
    max_viewers = int(avg_viewers * random.uniform(1.8, 3.0))
    minutes_streamed = random.randint(8000, 18000)
    hours_watched = (avg_viewers * minutes_streamed + 30) // 60
    
    return {
        "minutesStreamed": minutes_streamed,
        "avgViewers": avg_viewers,
        "maxViewers": max_viewers,
        "hoursWatched": hours_watched,
        "followers": random.randint(1000, 10000),
        "views": random.randint(50000, 500000)
    }

# Endpoint to mock TwitchTracker streams history page via direct GET
@app.get("/{login}/streams", response_class=HTMLResponse)
def get_streams_page(login: str):
    logger.info(f"Serving mock TwitchTracker streams HTML directly for GET request: {login}")
    return generate_mock_twitchtracker_streams(login)

@app.get("/{login}/streams/{stream_id}", response_class=HTMLResponse)
def get_stream_detail_page(login: str, stream_id: str):
    logger.info(f"Serving mock TwitchTracker stream detail HTML directly for GET request: {login}/{stream_id}")
    return generate_mock_twitchtracker_stream_detail(login, stream_id)

@app.get("/health")
def health():
    payload = {
        "status": "ok",
        "browser": SCRAPER_BROWSER,
        "mode": scraper_mode(),
        "ephemeral": EPHEMERAL_BROWSER,
        "headless": HEADLESS,
        "browser_active": browser is not None,
        "profile_dir": CAMOUFOX_PROFILE_DIR if SCRAPER_BROWSER == "camoufox" else BROWSER_PROFILE_DIR,
        "cdp_url": CDP_URL or "",
        "proxy_pool_count": proxy_pool_count(),
        "session_count": session_count(),
        "scrape_cache_count": scrape_cache_count(),
        "max_concurrent": SCRAPER_MAX_CONCURRENT,
        "browser_pool_size": SCRAPER_BROWSER_POOL_SIZE,
        "context_ttl_requests": SCRAPER_CONTEXT_TTL_REQUESTS,
        "browser_ttl_seconds": SCRAPER_BROWSER_TTL_SECONDS,
        "browser_retire_after_failures": SCRAPER_BROWSER_RETIRE_AFTER_FAILURES,
        "resource_blocking": SCRAPER_BLOCK_RESOURCES,
        "challenge_fallback_enabled": CHALLENGE_FALLBACK_ENABLED,
        "pydoll_cdp_url": PYDOLL_CDP_URL or CDP_URL or "",
    }
    if _camoufox_pool is not None:
        payload["camoufox_pool"] = _camoufox_pool.stats()
        entries = payload["camoufox_pool"].get("entries") or []
        payload["functional_degraded"] = any(
            (entry.get("consecutive_failures") or 0) > 0 for entry in entries
        )
    else:
        payload["functional_degraded"] = False
    return payload


@app.get("/healthz")
def healthz():
    return health()


@app.post("/v2/prepare")
async def prepare_browser():
    """Warm-check: ephemeral mode launches on demand during scrape, not here."""
    return {
        "ready": True,
        "mode": scraper_mode(),
        "message": f"Browser engine {SCRAPER_BROWSER} starts on scrape and closes after when ephemeral=true.",
    }

# Web UI Dashboard HTML Template
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Streamclone Scraper Dashboard</title>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=Outfit:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-color: #0b0f19;
            --card-bg: rgba(22, 29, 49, 0.75);
            --border-color: rgba(255, 255, 255, 0.08);
            --accent-color: #3b82f6;
            --accent-glow: rgba(59, 130, 246, 0.3);
            --text-primary: #f3f4f6;
            --text-secondary: #9ca3af;
            --success-color: #10b981;
            --error-color: #ef4444;
            --glow-color: rgba(16, 185, 129, 0.15);
        }

        * {
            box-sizing: border-box;
            transition: all 0.2s ease;
        }

        body {
            margin: 0;
            font-family: 'Inter', sans-serif;
            background-color: var(--bg-color);
            color: var(--text-primary);
            min-height: 100vh;
            background-image: 
                radial-gradient(at 0% 0%, rgba(59, 130, 246, 0.12) 0px, transparent 50%),
                radial-gradient(at 100% 0%, rgba(16, 185, 129, 0.08) 0px, transparent 50%);
            padding: 2rem;
            display: flex;
            justify-content: center;
        }

        .container {
            width: 100%;
            max-width: 1100px;
            display: flex;
            flex-direction: column;
            gap: 2rem;
        }

        header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid var(--border-color);
            padding-bottom: 1.5rem;
        }

        h1 {
            font-family: 'Outfit', sans-serif;
            font-size: 2.2rem;
            margin: 0;
            background: linear-gradient(135deg, #60a5fa 0%, #34d399 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }

        .status-badge {
            display: flex;
            align-items: center;
            gap: 0.5rem;
            background: rgba(16, 185, 129, 0.1);
            border: 1px solid rgba(16, 185, 129, 0.2);
            padding: 0.5rem 1rem;
            border-radius: 9999px;
            font-size: 0.875rem;
            font-weight: 500;
            color: var(--success-color);
        }
        
        .status-badge.offline {
            background: rgba(239, 68, 68, 0.1);
            border: 1px solid rgba(239, 68, 68, 0.2);
            color: var(--error-color);
        }

        .status-dot {
            width: 8px;
            height: 8px;
            background-color: currentColor;
            border-radius: 50%;
            box-shadow: 0 0 8px currentColor;
        }

        .grid {
            display: grid;
            grid-template-columns: 1fr;
            gap: 2rem;
        }

        @media (min-width: 900px) {
            .grid {
                grid-template-columns: 420px 1fr;
            }
        }

        .card {
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 16px;
            backdrop-filter: blur(12px);
            padding: 2rem;
            display: flex;
            flex-direction: column;
            gap: 1.5rem;
            box-shadow: 0 10px 30px -10px rgba(0, 0, 0, 0.5);
        }

        .card-title {
            font-family: 'Outfit', sans-serif;
            font-size: 1.25rem;
            font-weight: 600;
            margin: 0;
            color: #fff;
        }

        .form-group {
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }

        label {
            font-size: 0.875rem;
            color: var(--text-secondary);
            font-weight: 500;
        }

        input[type="text"], select, input[type="number"] {
            width: 100%;
            background: rgba(15, 23, 42, 0.6);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 0.75rem 1rem;
            color: #fff;
            font-family: inherit;
            font-size: 0.95rem;
            outline: none;
        }

        input[type="text"]:focus, select:focus, input[type="number"]:focus {
            border-color: var(--accent-color);
            box-shadow: 0 0 0 3px var(--accent-glow);
        }

        .checkbox-group {
            display: flex;
            gap: 1rem;
            flex-wrap: wrap;
        }

        .checkbox-item {
            display: flex;
            align-items: center;
            gap: 0.5rem;
            cursor: pointer;
            font-size: 0.9rem;
        }

        .checkbox-item input {
            cursor: pointer;
            accent-color: var(--accent-color);
        }

        button {
            width: 100%;
            background: linear-gradient(135deg, var(--accent-color) 0%, #2563eb 100%);
            color: #fff;
            border: none;
            border-radius: 8px;
            padding: 0.85rem;
            font-size: 1rem;
            font-weight: 600;
            cursor: pointer;
            box-shadow: 0 4px 12px rgba(37, 99, 235, 0.2);
        }

        button:hover {
            transform: translateY(-1px);
            box-shadow: 0 6px 20px var(--accent-glow);
        }

        button:active {
            transform: translateY(0);
        }
        
        button:disabled {
            background: rgba(255, 255, 255, 0.05);
            color: var(--text-secondary);
            cursor: not-allowed;
            box-shadow: none;
            transform: none;
        }

        .quick-links {
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }

        .link-tag {
            background: rgba(255, 255, 255, 0.03);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 0.6rem 0.8rem;
            font-size: 0.85rem;
            color: var(--text-secondary);
            cursor: pointer;
            text-align: left;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .link-tag:hover {
            background: rgba(255, 255, 255, 0.08);
            color: #fff;
            border-color: rgba(255, 255, 255, 0.2);
        }

        .results-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
        }

        .meta-pills {
            display: flex;
            gap: 0.75rem;
            flex-wrap: wrap;
        }

        .pill {
            background: rgba(255, 255, 255, 0.04);
            border: 1px solid var(--border-color);
            padding: 0.35rem 0.75rem;
            border-radius: 6px;
            font-size: 0.8rem;
            font-family: monospace;
            color: var(--text-secondary);
        }

        .pill span {
            color: #fff;
            font-weight: 500;
        }

        .tabs {
            display: flex;
            border-bottom: 1px solid var(--border-color);
            gap: 1rem;
        }

        .tab {
            padding: 0.6rem 0.2rem;
            font-size: 0.95rem;
            font-weight: 500;
            color: var(--text-secondary);
            background: none;
            border: none;
            cursor: pointer;
            box-shadow: none;
            width: auto;
            border-bottom: 2px solid transparent;
        }

        .tab:hover {
            color: #fff;
            transform: none;
            box-shadow: none;
        }

        .tab.active {
            color: var(--accent-color);
            border-bottom-color: var(--accent-color);
        }

        .tab-content {
            display: none;
            flex-direction: column;
            gap: 1rem;
            height: 500px;
        }

        .tab-content.active {
            display: flex;
        }

        pre {
            margin: 0;
            background: rgba(15, 23, 42, 0.6);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 1.25rem;
            overflow: auto;
            font-family: 'Courier New', Courier, monospace;
            font-size: 0.9rem;
            height: 100%;
            white-space: pre-wrap;
            color: #34d399;
        }

        .preview-pane {
            background: #fff;
            color: #000;
            border-radius: 8px;
            padding: 1.5rem;
            overflow: auto;
            height: 100%;
            border: 1px solid var(--border-color);
        }

        .copy-btn {
            position: absolute;
            top: 0.75rem;
            right: 0.75rem;
            width: auto;
            background: rgba(255, 255, 255, 0.08);
            padding: 0.4rem 0.8rem;
            font-size: 0.75rem;
            border-radius: 4px;
            box-shadow: none;
        }
        
        .copy-btn:hover {
            background: rgba(255, 255, 255, 0.15);
            box-shadow: none;
        }

        .code-container {
            position: relative;
            height: 100%;
        }

        .loader {
            display: none;
            align-items: center;
            justify-content: center;
            height: 300px;
            flex-direction: column;
            gap: 1rem;
            color: var(--text-secondary);
        }

        .spinner {
            width: 40px;
            height: 40px;
            border: 3px solid rgba(59, 130, 246, 0.1);
            border-radius: 50%;
            border-top-color: var(--accent-color);
            animation: spin 1s ease-in-out infinite;
        }

        @keyframes spin {
            to { transform: rotate(360deg); }
        }

        .welcome-msg {
            display: flex;
            align-items: center;
            justify-content: center;
            height: 100%;
            color: var(--text-secondary);
            font-size: 1.1rem;
            text-align: center;
            padding: 2rem;
            flex-direction: column;
            gap: 1rem;
        }

        .welcome-msg svg {
            width: 48px;
            height: 48px;
            opacity: 0.3;
        }
    </style>
</head>
<body>
    <div class="container">
        <header>
            <h1>Streamclone Scraper</h1>
            <div id="statusBadge" class="status-badge">
                <div class="status-dot"></div>
                <span id="statusText">Checking status...</span>
            </div>
        </header>

        <div class="grid">
            <!-- Left Panel: Form Controls -->
            <div class="card">
                <h2 class="card-title">Scraper Controls</h2>
                
                <div class="form-group">
                    <label for="url">Target URL</label>
                    <input type="text" id="url" placeholder="https://example.com" value="https://example.com">
                </div>

                <div class="form-group">
                    <label>Proxy Mode</label>
                    <select id="proxyMode">
                        <option value="auto">Auto (Detect Domain)</option>
                        <option value="always">Always Use Proxy</option>
                        <option value="never">Never Use Proxy</option>
                    </select>
                </div>

                <div class="form-group">
                    <label>Extract Formats</label>
                    <div class="checkbox-group">
                        <label class="checkbox-item"><input type="checkbox" id="fmtHtml" checked> HTML</label>
                        <label class="checkbox-item"><input type="checkbox" id="fmtMarkdown" checked> Markdown</label>
                        <label class="checkbox-item"><input type="checkbox" id="fmtRawHtml"> Raw HTML</label>
                    </div>
                </div>

                <div class="checkbox-group">
                    <label class="checkbox-item"><input type="checkbox" id="onlyMain"> Extract Main Content Only</label>
                </div>

                <div class="form-group">
                    <label for="timeout">Timeout (ms)</label>
                    <input type="number" id="timeout" value="30000" min="5000" step="5000">
                </div>

                <button id="submitBtn" onclick="runScrape()">Scrape Page</button>

                <div class="quick-links">
                    <label>Quick Presets</label>
                    <button class="link-tag" onclick="loadPreset('https://example.com')">https://example.com</button>
                    <button class="link-tag" onclick="loadPreset('https://reddit.com/r/LivestreamFail/search.json?q=sodapoppin')">Reddit sodapoppin LSF (Auto-Proxy)</button>
                    <button class="link-tag" onclick="loadPreset('https://twitchtracker.com/sodapoppin/streams')">TwitchTracker sodapoppin streams (Intercepted)</button>
                </div>
            </div>

            <!-- Right Panel: Results View -->
            <div class="card" style="flex: 1; min-height: 600px;">
                <div class="results-header">
                    <h2 class="card-title">Scraper Output</h2>
                    <div id="metaPills" class="meta-pills" style="display: none;">
                        <div class="pill">Proxy: <span id="proxyPill">No</span></div>
                        <div class="pill">Time: <span id="timePill">0ms</span></div>
                    </div>
                </div>

                <div class="tabs">
                    <button id="tabMarkdownBtn" class="tab active" onclick="switchTab('markdown')">Markdown</button>
                    <button id="tabHtmlBtn" class="tab" onclick="switchTab('html')">HTML View</button>
                    <button id="tabPreviewBtn" class="tab" onclick="switchTab('preview')">Preview</button>
                </div>

                <!-- Loaders and welcome states -->
                <div id="welcomeMsg" class="welcome-msg">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                        <polyline points="16 18 22 12 16 6"></polyline>
                        <polyline points="8 6 2 12 8 18"></polyline>
                    </svg>
                    <span>Input a URL on the left panel and click Scrape to start extracting contents.</span>
                </div>

                <div id="loader" class="loader">
                    <div class="spinner"></div>
                    <span>Scraping website... Browser contexts are initializing.</span>
                </div>

                <!-- Content panes -->
                <div id="tabMarkdown" class="tab-content" style="height: 100%;">
                    <div class="code-container">
                        <button class="copy-btn" onclick="copyContent('markdownCode')">Copy</button>
                        <pre id="markdownCode"></pre>
                    </div>
                </div>

                <div id="tabHtml" class="tab-content" style="height: 100%;">
                    <div class="code-container">
                        <button class="copy-btn" onclick="copyContent('htmlCode')">Copy</button>
                        <pre id="htmlCode"></pre>
                    </div>
                </div>

                <div id="tabPreview" class="tab-content" style="height: 100%;">
                    <div id="previewPane" class="preview-pane"></div>
                </div>
            </div>
        </div>
    </div>

    <script>
        // Check health on load
        fetch('/health')
            .then(res => res.json())
            .then(data => {
                const badge = document.getElementById('statusBadge');
                const text = document.getElementById('statusText');
                if (data.status === 'ok') {
                    text.innerText = 'Chromium Ready';
                } else {
                    badge.className = 'status-badge offline';
                    text.innerText = 'Service Error';
                }
            })
            .catch(err => {
                const badge = document.getElementById('statusBadge');
                const text = document.getElementById('statusText');
                badge.className = 'status-badge offline';
                text.innerText = 'Offline';
            });

        function switchTab(tabName) {
            document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
            document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));

            if (tabName === 'markdown') {
                document.getElementById('tabMarkdownBtn').classList.add('active');
                document.getElementById('tabMarkdown').classList.add('active');
            } else if (tabName === 'html') {
                document.getElementById('tabHtmlBtn').classList.add('active');
                document.getElementById('tabHtml').classList.add('active');
            } else if (tabName === 'preview') {
                document.getElementById('tabPreviewBtn').classList.add('active');
                document.getElementById('tabPreview').classList.add('active');
            }
        }

        function loadPreset(url) {
            document.getElementById('url').value = url;
        }

        function runScrape() {
            const url = document.getElementById('url').value;
            const proxyMode = document.getElementById('proxyMode').value;
            const fmtHtml = document.getElementById('fmtHtml').checked;
            const fmtMarkdown = document.getElementById('fmtMarkdown').checked;
            const fmtRawHtml = document.getElementById('fmtRawHtml').checked;
            const onlyMain = document.getElementById('onlyMain').checked;
            const timeout = parseInt(document.getElementById('timeout').value, 10);

            // Construct formats list
            const formats = [];
            if (fmtHtml) formats.push('html');
            if (fmtMarkdown) formats.push('markdown');
            if (fmtRawHtml) formats.push('rawHtml');

            // Set proxy option
            let useProxy = null;
            if (proxyMode === 'always') useProxy = true;
            if (proxyMode === 'never') useProxy = false;

            // Update UI state
            document.getElementById('welcomeMsg').style.display = 'none';
            document.getElementById('loader').style.display = 'flex';
            document.getElementById('metaPills').style.display = 'none';
            document.getElementById('tabMarkdown').classList.remove('active');
            document.getElementById('tabHtml').classList.remove('active');
            document.getElementById('tabPreview').classList.remove('active');
            document.getElementById('submitBtn').disabled = true;

            const payload = {
                url: url,
                formats: formats,
                onlyMainContent: onlyMain,
                useProxy: useProxy,
                timeout: timeout
            };

            fetch('/v2/scrape', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            })
            .then(res => res.json())
            .then(res => {
                document.getElementById('loader').style.display = 'none';
                document.getElementById('submitBtn').disabled = false;

                if (res.success) {
                    const data = res.data;
                    document.getElementById('metaPills').style.display = 'flex';
                    document.getElementById('proxyPill').innerText = data.usedProxy ? 'Yes' : 'No';
                    document.getElementById('timePill').innerText = data.responseTimeMs + 'ms';

                    // Populate markdown
                    const mdCode = document.getElementById('markdownCode');
                    if (data.markdown) {
                        mdCode.innerText = data.markdown;
                    } else {
                        mdCode.innerText = 'Markdown format was not requested.';
                    }

                    // Populate HTML
                    const htmlCode = document.getElementById('htmlCode');
                    const rendered = data.html || data.rawHtml || '';
                    if (rendered) {
                        htmlCode.innerText = rendered;
                        // Populate preview
                        document.getElementById('previewPane').innerHTML = rendered;
                    } else {
                        htmlCode.innerText = 'HTML was not requested.';
                        document.getElementById('previewPane').innerHTML = '<p>No HTML preview available.</p>';
                    }

                    // Active default tab
                    switchTab('markdown');
                } else {
                    document.getElementById('markdownCode').innerText = 'ERROR: ' + res.error;
                    document.getElementById('htmlCode').innerText = 'ERROR: ' + res.error;
                    document.getElementById('previewPane').innerHTML = '<p style="color:red">Error: ' + res.error + '</p>';
                    switchTab('markdown');
                }
            })
            .catch(err => {
                document.getElementById('loader').style.display = 'none';
                document.getElementById('submitBtn').disabled = false;
                document.getElementById('markdownCode').innerText = 'CONNECTION ERROR: ' + err.message;
                document.getElementById('htmlCode').innerText = 'CONNECTION ERROR: ' + err.message;
                document.getElementById('previewPane').innerHTML = '<p style="color:red">Connection failed.</p>';
                switchTab('markdown');
            });
        }
    </script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_TEMPLATE
