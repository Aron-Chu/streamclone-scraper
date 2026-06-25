"""Pydoll-based Cloudflare Turnstile interaction for the scraper."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from protection import (
    PROTECTION_NONE,
    CloudflareSignals,
    classify_cloudflare_state,
    is_access_protected_state,
)

logger = logging.getLogger("scraper.challenge")

PYDOLL_CDP_URL = (os.environ.get("PYDOLL_CDP_URL") or os.environ.get("CDP_URL") or "").strip() or None
PYDOLL_PROFILE_DIR = os.environ.get(
    "PYDOLL_PROFILE_DIR",
    os.environ.get("BROWSER_PROFILE_DIR", "/data/chrome-profile"),
)
PYDOLL_TIME_TO_WAIT_CAPTCHA = float(os.environ.get("PYDOLL_TIME_TO_WAIT_CAPTCHA", "10"))
PYDOLL_TIME_BEFORE_CLICK = os.environ.get("PYDOLL_TIME_BEFORE_CLICK")
PYDOLL_HEADLESS = os.environ.get("PYDOLL_HEADLESS", os.environ.get("SCRAPER_HEADLESS", "true")).lower() in (
    "1",
    "true",
    "yes",
)
PYDOLL_CHROME_PATH = os.environ.get("PYDOLL_CHROME_PATH", os.environ.get("CDP_CHROME_PATH", "")).strip()


@dataclass
class PydollFetchResult:
    html: str
    status_code: Optional[int] = None
    cloudflare_state: str = PROTECTION_NONE
    challenge_handler_ms: int = 0
    error: Optional[str] = None


def _build_chromium_options(
    *,
    headless: bool,
    proxy_config: Optional[Dict[str, Any]] = None,
    profile_dir: Optional[str] = None,
):
    from pydoll.browser.options import ChromiumOptions

    options = ChromiumOptions()
    options.headless = headless
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1280,800")
    if PYDOLL_CHROME_PATH:
        options.binary_location = PYDOLL_CHROME_PATH
    if profile_dir:
        options.add_argument(f"--user-data-dir={profile_dir}")
    if proxy_config and proxy_config.get("server"):
        server = proxy_config["server"]
        if not server.startswith("http"):
            server = f"http://{server}"
        options.add_argument(f"--proxy-server={server}")
    return options


def _cdp_http_base(cdp_url: str) -> str:
    parsed = urlparse(cdp_url if "://" in cdp_url else f"http://{cdp_url}")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 9222
    return f"http://{host}:{port}"


async def resolve_cdp_ws_url(cdp_url: str) -> str:
    """Resolve browser WebSocket URL from a CDP HTTP endpoint."""
    import httpx

    base = _cdp_http_base(cdp_url)
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(f"{base}/json/version")
        resp.raise_for_status()
        data = resp.json()
        ws_url = data.get("webSocketDebuggerUrl")
        if not ws_url:
            raise RuntimeError(f"CDP endpoint {base}/json/version missing webSocketDebuggerUrl")
        return ws_url


async def detect_state_from_tab(tab, status_code: Optional[int] = None) -> str:
    html = await tab.page_source
    title = await tab.title
    body_resp = await tab.execute_script("return (document.body?.innerText || '').slice(0, 5000)")
    body_text = ""
    if isinstance(body_resp, dict):
        body_text = str(body_resp.get("result", {}).get("result", {}).get("value", "") or "")
    cookies = await tab.get_cookies()
    has_clearance = any(cookie.get("name") == "cf_clearance" for cookie in cookies)
    lower_html = html.lower()
    has_turnstile = bool(
        'name="cf-turnstile-response"' in lower_html
        or "challenges.cloudflare.com" in lower_html
        or "cf-turnstile" in lower_html
    )
    has_challenge_widget = bool(
        "challenge-stage" in lower_html
        or "challenge-running" in lower_html
        or 'id="challenge' in lower_html
    )
    signals = CloudflareSignals(
        status_code=status_code,
        title=title or "",
        body_text=body_text,
        html=html[:10000],
        has_turnstile=has_turnstile,
        has_challenge_widget=has_challenge_widget,
        has_clearance_cookie=has_clearance,
    )
    return classify_cloudflare_state(signals)


async def humanize_turnstile(
    tab,
    *,
    time_to_wait_captcha: float = PYDOLL_TIME_TO_WAIT_CAPTCHA,
    time_before_click: Optional[float] = None,
) -> bool:
    """Enable Pydoll background Turnstile clicking on an open tab."""
    before = time_before_click
    if before is None and PYDOLL_TIME_BEFORE_CLICK:
        try:
            before = float(PYDOLL_TIME_BEFORE_CLICK)
        except ValueError:
            before = None
    try:
        await tab.enable_auto_solve_cloudflare_captcha(
            time_to_wait_captcha=time_to_wait_captcha,
            time_before_click=before,
        )
        return True
    except Exception as exc:
        logger.warning("humanize_turnstile failed: %s", exc)
        return False


async def resolve_cloudflare(
    tab,
    url: str,
    *,
    timeout_ms: int = 90000,
    time_to_wait_captcha: float = PYDOLL_TIME_TO_WAIT_CAPTCHA,
) -> str:
    """Navigate with Pydoll Turnstile handling and poll until protection clears."""
    nav_timeout = max(30, min(180, timeout_ms // 1000))
    async with tab.expect_and_bypass_cloudflare_captcha(time_to_wait_captcha=time_to_wait_captcha):
        await tab.go_to(url, timeout=nav_timeout)

    deadline = time.monotonic() + max(1.0, timeout_ms / 1000.0)
    state = await detect_state_from_tab(tab)
    while is_access_protected_state(state):
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(2.5)
        state = await detect_state_from_tab(tab)
    return state


async def _wait_for_twitchtracker_content(tab, stream_id: Optional[str], timeout_ms: int) -> None:
    deadline = time.monotonic() + max(1.0, timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        html = await tab.page_source
        lower = html.lower()
        if stream_id:
            if 'id="ecs"' in html:
                return
            if "stream-timestamp-dt" in html and "highcharts" in lower and "<svg" in lower:
                return
        elif 'id="streams"' in html or 'class="streams-table' in html:
            return
        if "just a moment" in lower or "cf_chl_opt" in lower:
            await asyncio.sleep(2.5)
            continue
        await asyncio.sleep(2.0)


async def fetch_with_pydoll(
    url: str,
    *,
    headless: Optional[bool] = None,
    cdp_url: Optional[str] = None,
    proxy_config: Optional[Dict[str, Any]] = None,
    timeout_ms: int = 90000,
    stream_id: Optional[str] = None,
    profile_dir: Optional[str] = None,
) -> PydollFetchResult:
    """Fetch page HTML using Pydoll with Turnstile interaction."""
    from pydoll.browser.chromium import Chrome

    start = time.time()
    use_headless = PYDOLL_HEADLESS if headless is None else headless
    cdp = (cdp_url or PYDOLL_CDP_URL or "").strip() or None
    profile = profile_dir or PYDOLL_PROFILE_DIR
    chrome = None
    connected_remote = False

    try:
        if cdp:
            ws_url = await resolve_cdp_ws_url(cdp)
            chrome = Chrome()
            tab = await chrome.connect(ws_url)
            connected_remote = True
        else:
            options = _build_chromium_options(
                headless=use_headless,
                proxy_config=proxy_config,
                profile_dir=profile,
            )
            chrome = Chrome(options=options)
            tab = await chrome.start()

        await humanize_turnstile(tab)
        cloudflare_state = await resolve_cloudflare(tab, url, timeout_ms=timeout_ms)
        if not is_access_protected_state(cloudflare_state):
            await _wait_for_twitchtracker_content(tab, stream_id, timeout_ms)

        html = await tab.page_source
        if not is_access_protected_state(cloudflare_state):
            cloudflare_state = classify_cloudflare_state(
                CloudflareSignals(status_code=200, html=html[:10000])
            )

        elapsed = int((time.time() - start) * 1000)
        return PydollFetchResult(
            html=html,
            status_code=200,
            cloudflare_state=cloudflare_state,
            challenge_handler_ms=elapsed,
        )
    except Exception as exc:
        elapsed = int((time.time() - start) * 1000)
        logger.warning("fetch_with_pydoll failed for %s: %s", url, exc)
        return PydollFetchResult(
            html="",
            cloudflare_state=PROTECTION_NONE,
            challenge_handler_ms=elapsed,
            error=str(exc),
        )
    finally:
        if chrome is not None and not connected_remote:
            try:
                await chrome.close()
            except Exception as close_err:
                logger.debug("pydoll chrome close: %s", close_err)
