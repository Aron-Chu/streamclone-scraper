"""Browser lifecycle helpers for Camoufox pooled scrapes."""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

# Substrings that indicate the pooled browser should be retired, not reused.
BROWSER_RETIRE_MARKERS: tuple[str, ...] = (
    "browser has been closed",
    "target page, context or browser has been closed",
    "window is null",
    "browser.newpage",
    "browsercontext.new_page",
    "browser process exited",
    "connection closed",
    "launch timeout",
    "failed to launch",
    "playwright was unable to",
)

BROWSER_RETIRE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"window is null",
        r"browsercontext\.new_page",
        r"target page, context or browser has been closed",
    )
)


def is_browser_retire_error(err: Exception | str) -> bool:
    """Return True when the pooled browser should be recycled."""
    text = str(err).lower()
    if any(marker in text for marker in BROWSER_RETIRE_MARKERS):
        return True
    raw = str(err)
    return any(pattern.search(raw) for pattern in BROWSER_RETIRE_PATTERNS)


def is_browser_dead_error(err: Exception | str) -> bool:
    """Backward-compatible alias used by scrape retry paths."""
    return is_browser_retire_error(err)


def should_retire_after_failures(consecutive_failures: int, *, max_failures: int) -> bool:
    return consecutive_failures >= max(1, max_failures)


def classify_browser_error(err: Exception | str) -> str:
    """Map browser lifecycle failures to structured recycle reasons."""
    text = str(err).lower()
    if "window is null" in text or "browser.newpage" in text:
        return "window_null_new_page"
    if "target page, context or browser has been closed" in text or "browser has been closed" in text:
        return "browser_closed"
    if "launch timeout" in text or "failed to launch" in text:
        return "launch_timeout"
    if is_browser_retire_error(err):
        return "browser_retire"
    return "browser_error"


async def close_orphan_pages(context: Any, *, exclude: Any = None) -> int:
    """Close all pages on a persistent context except an optional excluded page."""
    if context is None:
        return 0
    pages: Iterable[Any] = list(getattr(context, "pages", []) or [])
    closed = 0
    for page in pages:
        if exclude is not None and page is exclude:
            continue
        try:
            await page.close()
            closed += 1
        except Exception:
            pass
    return closed


async def close_page_safely(page: Any) -> None:
    if page is None:
        return
    try:
        await page.close()
    except Exception:
        pass
