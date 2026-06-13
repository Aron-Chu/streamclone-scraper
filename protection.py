"""Cloudflare-aware protection state detection helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

PROTECTION_NONE = "none"
PROTECTION_CHALLENGE_VISIBLE = "challenge_visible"
PROTECTION_TURNSTILE_VISIBLE = "turnstile_visible"
PROTECTION_BLOCKED_403 = "blocked_403"
PROTECTION_BLOCKED_1020 = "blocked_1020"
PROTECTION_RATE_LIMITED = "rate_limited"
PROTECTION_RESOLVED = "resolved"
PROTECTION_UNKNOWN = "unknown_protection"

PROTECTION_STATES = (
    PROTECTION_NONE,
    PROTECTION_CHALLENGE_VISIBLE,
    PROTECTION_TURNSTILE_VISIBLE,
    PROTECTION_BLOCKED_403,
    PROTECTION_BLOCKED_1020,
    PROTECTION_RATE_LIMITED,
    PROTECTION_RESOLVED,
    PROTECTION_UNKNOWN,
)

ACCESS_PROTECTED_STATES = {
    PROTECTION_CHALLENGE_VISIBLE,
    PROTECTION_TURNSTILE_VISIBLE,
    PROTECTION_BLOCKED_403,
    PROTECTION_BLOCKED_1020,
    PROTECTION_RATE_LIMITED,
    PROTECTION_UNKNOWN,
}

_CHALLENGE_MARKERS = (
    "just a moment",
    "cf_chl_opt",
    "performing security verification",
    "challenge-platform",
    "checking your browser",
)
_RATE_LIMIT_MARKERS = (
    "rate limited",
    "too many requests",
    "try again later",
)


@dataclass
class CloudflareSignals:
    status_code: Optional[int]
    title: str = ""
    body_text: str = ""
    html: str = ""
    has_turnstile: bool = False
    has_challenge_widget: bool = False
    has_clearance_cookie: bool = False


def classify_cloudflare_state(signals: CloudflareSignals) -> str:
    title = (signals.title or "").lower()
    body_text = (signals.body_text or "").lower()
    html = (signals.html or "").lower()
    combined = " ".join((title, body_text, html))

    if "error 1020" in combined or "access denied |" in combined and "cloudflare" in combined:
        return PROTECTION_BLOCKED_1020
    if signals.status_code == 429 or any(marker in combined for marker in _RATE_LIMIT_MARKERS):
        return PROTECTION_RATE_LIMITED
    if signals.status_code == 403 and ("cloudflare" in combined or "cf-" in combined):
        return PROTECTION_BLOCKED_403
    if signals.has_turnstile:
        return PROTECTION_TURNSTILE_VISIBLE
    if signals.has_challenge_widget or any(marker in combined for marker in _CHALLENGE_MARKERS):
        return PROTECTION_CHALLENGE_VISIBLE
    if signals.has_clearance_cookie:
        return PROTECTION_RESOLVED
    if "cloudflare" in combined and re.search(r"\bchallenge|blocked|verify|captcha|turnstile\b", combined):
        return PROTECTION_UNKNOWN
    return PROTECTION_NONE


def is_access_protected_state(state: str) -> bool:
    return state in ACCESS_PROTECTED_STATES


async def wait_for_cloudflare_resolution(
    page,
    status_code: Optional[int] = None,
    timeout_ms: int = 90000,
) -> str:
    """Poll until Cloudflare clears or timeout. Returns final protection state."""
    import time

    deadline = time.monotonic() + max(1.0, timeout_ms / 1000.0)
    state = await detect_cloudflare_state(page, status_code)
    while is_access_protected_state(state):
        if time.monotonic() >= deadline:
            break
        await page.wait_for_timeout(2500)
        state = await detect_cloudflare_state(page)
    return state


async def detect_cloudflare_state(page, status_code: Optional[int] = None) -> str:
    snapshot = await page.evaluate(
        """() => {
          const bodyText = (document.body?.innerText || "").slice(0, 5000);
          const html = (document.documentElement?.outerHTML || "").slice(0, 10000);
          return {
            title: document.title || "",
            bodyText,
            html,
            hasTurnstile: !!document.querySelector(
              '[name="cf-turnstile-response"], iframe[src*="turnstile"], .cf-turnstile'
            ),
            hasChallengeWidget: !!document.querySelector(
              '#challenge-stage, #challenge-running, [data-ray], [id*="challenge"], [class*="challenge"]'
            ),
          };
        }"""
    )
    cookies = await page.context.cookies()
    has_clearance = any(cookie.get("name") == "cf_clearance" for cookie in cookies)
    signals = CloudflareSignals(
        status_code=status_code,
        title=snapshot.get("title", ""),
        body_text=snapshot.get("bodyText", ""),
        html=snapshot.get("html", ""),
        has_turnstile=bool(snapshot.get("hasTurnstile")),
        has_challenge_widget=bool(snapshot.get("hasChallengeWidget")),
        has_clearance_cookie=has_clearance,
    )
    return classify_cloudflare_state(signals)
