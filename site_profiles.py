"""Pluggable site profiles for scrape post-navigation waits and validation."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlparse

from protection import CloudflareSignals, classify_cloudflare_state

logger = logging.getLogger("scraper.profiles")

SCRAPER_TWITCHTRACKER_INJECT_HIGHCHARTS = os.environ.get(
    "SCRAPER_TWITCHTRACKER_INJECT_HIGHCHARTS", "false"
).lower() in ("1", "true", "yes")

SVG_CHART_SAMPLE_JS = """
() => {
  const paths = Array.from(document.querySelectorAll(
    '.highcharts-series-0 path, .highcharts-area-series path, g.highcharts-series path'
  ));
  let best = null;
  for (const path of paths) {
    if (!path || !path.getTotalLength) continue;
    const len = path.getTotalLength();
    if (len < 20) continue;
    const pts = [];
    const steps = 80;
    for (let i = 0; i <= steps; i++) {
      const p = path.getPointAtLength((len * i) / steps);
      pts.push({ x: p.x, y: p.y });
    }
    const ys = pts.map((p) => p.y);
    const yrange = Math.max(...ys) - Math.min(...ys);
    if (!best || yrange > best.yrange) {
      best = { pts, yrange };
    }
  }
  return best && best.yrange > 1 ? best.pts : null;
}
"""

KNOWN_PROFILES = ("generic", "twitchtracker", "reddit_search", "social_public")


def looks_like_cloudflare_page(html: str) -> bool:
    state = classify_cloudflare_state(CloudflareSignals(status_code=None, html=html))
    return state != "none"


def extract_login_from_url(url_str: str) -> str:
    try:
        parts = [p.strip() for p in url_str.split("/") if p.strip()]
        for i, part in enumerate(parts):
            clean_part = part.split("?")[0]
            if clean_part == "streams" and i > 0:
                return parts[i - 1]
    except Exception:
        pass
    return "streamer"


def extract_stream_id_from_url(url_str: str) -> Optional[str]:
    try:
        parts = [p.strip() for p in url_str.split("/") if p.strip()]
        for i, part in enumerate(parts):
            clean_part = part.split("?")[0]
            if clean_part == "streams" and i < len(parts) - 1:
                next_part = parts[i + 1].split("?")[0]
                if next_part.isdigit():
                    return next_part
    except Exception:
        pass
    return None


def has_twitchtracker_viewer_chart(html: str, stream_id: Optional[str]) -> bool:
    if not stream_id:
        return 'id="streams"' in html or 'class="streams-table' in html
    if 'id="ecs"' in html or 'id="streamclone-viewer-chart"' in html:
        return True
    if "stream-timestamp-dt" not in html:
        return False
    lower = html.lower()
    if "highcharts" in lower and "<svg" in lower:
        return True
    return False


async def extract_highcharts_viewer_series(page) -> Optional[list]:
    try:
        data = await page.evaluate(SVG_CHART_SAMPLE_JS)
        if isinstance(data, list) and len(data) >= 3:
            ys = [p.get("y", 0) for p in data if isinstance(p, dict)]
            if ys and (max(ys) - min(ys)) > 1:
                return data
    except Exception as err:
        logger.warning("SVG chart sample failed: %s", err)
    return None


def inject_viewer_chart_script(html: str, points: list) -> str:
    payload = json.dumps(points)
    tag = f'<script id="streamclone-viewer-chart" type="application/json">{payload}</script>'
    if "</body>" in html:
        return html.replace("</body>", tag + "</body>", 1)
    return html + tag


async def try_meta_ecs_early_exit(page, stream_id: Optional[str], timeout_ms: int = 3000) -> bool:
    if not stream_id:
        return False
    html = await page.content()
    if has_twitchtracker_viewer_chart(html, stream_id) and 'id="ecs"' in html:
        logger.info("meta#ecs present after navigation — skipping Highcharts wait")
        return True
    try:
        await page.wait_for_function(
            """() => {
              const ecs = document.querySelector('meta#ecs, meta[name="ecs"]')?.getAttribute('content') || '';
              return ecs.length > 120 && ecs.includes('!') && ecs.includes('#');
            }""",
            timeout=timeout_ms,
        )
        logger.info("meta#ecs ready early — skipping Highcharts wait")
        return True
    except Exception:
        return False


async def wait_for_twitchtracker_ready(page, stream_id: Optional[str], timeout_ms: int = 90000) -> None:
    if stream_id:
        await page.wait_for_function(
            """() => {
              const ecs = document.querySelector("meta#ecs")?.getAttribute("content") || "";
              const ecsReady = ecs.length > 120 && ecs.includes("!") && ecs.includes("#");
              const charts = (window.Highcharts?.charts || []).filter(Boolean);
              const chartPoints = charts.reduce((maxPts, chart) => {
                const series = (chart?.series || []).find((s) => Array.isArray(s?.xData) && s.xData.length > 0);
                const pts = series?.xData?.length || 0;
                return Math.max(maxPts, pts);
              }, 0);
              const injected = document.querySelector("#streamclone-viewer-chart");
              return ecsReady || chartPoints >= 3 || Boolean(injected);
            }""",
            polling=250,
            timeout=timeout_ms,
        )
    else:
        await page.wait_for_function(
            """() => {
              const rows = document.querySelectorAll("table tbody tr").length;
              const body = document.body?.innerText || "";
              return rows >= 10 || body.includes("Avg Viewers");
            }""",
            polling=100,
            timeout=timeout_ms,
        )
    html = await page.content()
    if stream_id and has_twitchtracker_viewer_chart(html, stream_id):
        if 'id="ecs"' in html:
            logger.info("meta#ecs chart ready.")
        else:
            logger.info("Highcharts viewer chart loaded (SVG fallback).")


async def wait_for_reddit_search_ready(page, timeout_ms: int = 60000) -> None:
    selectors = [
        "shreddit-post",
        "[data-testid='post-container']",
        ".Post",
        "article",
        "#siteTable",
    ]
    deadline = time.time() + (timeout_ms / 1000.0)
    while time.time() < deadline:
        remaining_ms = max(1000, int((deadline - time.time()) * 1000))
        html = await page.content()
        if looks_like_cloudflare_page(html):
            await page.wait_for_timeout(2500)
            continue
        for selector in selectors:
            try:
                await page.wait_for_selector(selector, timeout=min(5000, remaining_ms))
                logger.info("Reddit search listing ready (%s)", selector)
                return
            except Exception:
                continue
        await page.wait_for_timeout(1500)
    logger.warning("Timed out waiting for Reddit search listing")


async def wait_for_social_public_ready(page, timeout_ms: int = 60000, scroll_steps: int = 0) -> None:
    deadline = time.time() + (timeout_ms / 1000.0)
    while time.time() < deadline:
        html = await page.content()
        if not looks_like_cloudflare_page(html):
            break
        await page.wait_for_timeout(2500)
    for step in range(max(0, scroll_steps)):
        try:
            await page.evaluate(
                "window.scrollTo(0, document.body.scrollHeight * arguments[0] / arguments[1])",
                step + 1,
                max(1, scroll_steps),
            )
        except Exception:
            pass
        await page.wait_for_timeout(800)


@dataclass
class ScrapeContext:
    url: str
    timeout_ms: int
    wait_for_selector: Optional[str] = None
    wait_until: str = "domcontentloaded"
    scroll_steps: int = 0
    post_load_delay_ms: int = 0
    login: str = field(default="")
    stream_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.login:
            self.login = extract_login_from_url(self.url)
        if self.stream_id is None and "twitchtracker.com" in self.url:
            self.stream_id = extract_stream_id_from_url(self.url)


@dataclass
class SiteProfile:
    name: str
    needs_proxy_domain: bool = False
    force_direct_on_camoufox: bool = False
    min_timeout_ms: int = 30000

    async def after_navigation(self, page, ctx: ScrapeContext) -> None:
        return None

    async def post_process_html(self, page, html: str, ctx: ScrapeContext) -> str:
        return html

    def validate_html(self, html: str, ctx: ScrapeContext) -> Optional[str]:
        return None

    def proxy_attempts(
        self,
        use_proxy_override: Optional[bool],
        scraper_browser: str,
        cdp_url: Optional[str],
        cdp_ephemeral: bool,
    ) -> List[bool]:
        needs_proxy = use_proxy_override if use_proxy_override is not None else self.needs_proxy_domain
        if self.name == "twitchtracker":
            if use_proxy_override is not None:
                return [use_proxy_override]
            return [False]
        return [needs_proxy]


class GenericProfile(SiteProfile):
    def __init__(self) -> None:
        super().__init__(name="generic")

    async def after_navigation(self, page, ctx: ScrapeContext) -> None:
        if ctx.wait_for_selector:
            await page.wait_for_selector(ctx.wait_for_selector, timeout=ctx.timeout_ms)
        if ctx.scroll_steps > 0:
            for step in range(ctx.scroll_steps):
                try:
                    await page.evaluate(
                        "window.scrollTo(0, document.body.scrollHeight * arguments[0] / arguments[1])",
                        step + 1,
                        max(1, ctx.scroll_steps),
                    )
                except Exception:
                    pass
                await page.wait_for_timeout(500)
        if ctx.post_load_delay_ms > 0:
            await page.wait_for_timeout(ctx.post_load_delay_ms)


class TwitchTrackerProfile(SiteProfile):
    def __init__(self) -> None:
        super().__init__(
            name="twitchtracker",
            needs_proxy_domain=True,
            force_direct_on_camoufox=True,
            min_timeout_ms=90000,
        )

    async def after_navigation(self, page, ctx: ScrapeContext) -> None:
        tt_timeout = max(ctx.timeout_ms, self.min_timeout_ms)
        if ctx.stream_id:
            if await try_meta_ecs_early_exit(page, ctx.stream_id):
                return
            await page.wait_for_timeout(2000)
            if await extract_highcharts_viewer_series(page):
                logger.info("Highcharts SVG series ready without meta#ecs (fast path)")
                return
        if not ctx.stream_id:
            html = await page.content()
            if 'id="streams"' in html or 'class="streams-table' in html:
                return
        try:
            await wait_for_twitchtracker_ready(
                page,
                ctx.stream_id,
                timeout_ms=min(45000, tt_timeout),
            )
        except Exception as err:
            logger.warning("TwitchTracker readiness wait ended early: %s", err)
        html = await page.content()
        if not ctx.stream_id and ('id="streams"' in html or 'class="streams-table' in html):
            return
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass

    async def post_process_html(self, page, html: str, ctx: ScrapeContext) -> str:
        if ctx.stream_id and 'id="ecs"' not in html:
            chart_series = await extract_highcharts_viewer_series(page)
            if chart_series:
                html = inject_viewer_chart_script(html, chart_series)
                logger.info("Injected Highcharts viewer series (%d points)", len(chart_series))
            else:
                logger.warning(
                    "meta#ecs missing and Highcharts SVG extraction failed (stream_id=%s)",
                    ctx.stream_id,
                )
        return html

    def validate_html(self, html: str, ctx: ScrapeContext) -> Optional[str]:
        if ctx.stream_id:
            if not has_twitchtracker_viewer_chart(html, ctx.stream_id):
                return "TwitchTracker stream page blocked or incomplete (missing viewer chart)"
            if 'id="ecs"' in html:
                return None
            injected_points = html.count('{"x":') if 'id="streamclone-viewer-chart"' in html else 0
            if injected_points >= 3:
                return None
            ecs_points = html.count('"x":') if 'id="ecs"' in html else 0
            if ecs_points >= 3:
                return None
            return (
                "TwitchTracker viewer chart shell without extractable minute data "
                f"(injected_points={injected_points})"
            )
        elif 'id="streams"' not in html and 'class="streams-table' not in html:
            return "TwitchTracker streams list blocked or incomplete"
        return None

    def proxy_attempts(
        self,
        use_proxy_override: Optional[bool],
        scraper_browser: str,
        cdp_url: Optional[str],
        cdp_ephemeral: bool,
    ) -> List[bool]:
        attempts = super().proxy_attempts(use_proxy_override, scraper_browser, cdp_url, cdp_ephemeral)
        if scraper_browser in ("camoufox", "cdp") or cdp_url or cdp_ephemeral:
            return [False]
        return attempts


class RedditSearchProfile(SiteProfile):
    def __init__(self) -> None:
        super().__init__(name="reddit_search", needs_proxy_domain=True)

    async def after_navigation(self, page, ctx: ScrapeContext) -> None:
        selector = ctx.wait_for_selector or "shreddit-post, [data-testid='post-container'], .Post, #siteTable"
        try:
            await page.wait_for_selector(selector, timeout=min(ctx.timeout_ms, 30000))
        except Exception:
            await wait_for_reddit_search_ready(page, timeout_ms=ctx.timeout_ms)
        if ctx.scroll_steps > 0 or ctx.post_load_delay_ms > 0:
            await wait_for_social_public_ready(
                page,
                timeout_ms=min(ctx.timeout_ms, 15000),
                scroll_steps=ctx.scroll_steps,
            )
        if ctx.post_load_delay_ms > 0:
            await page.wait_for_timeout(ctx.post_load_delay_ms)


class SocialPublicProfile(SiteProfile):
    def __init__(self) -> None:
        super().__init__(name="social_public", needs_proxy_domain=False)

    async def after_navigation(self, page, ctx: ScrapeContext) -> None:
        if ctx.wait_for_selector:
            try:
                await page.wait_for_selector(ctx.wait_for_selector, timeout=ctx.timeout_ms)
            except Exception:
                pass
        await wait_for_social_public_ready(
            page,
            timeout_ms=ctx.timeout_ms,
            scroll_steps=ctx.scroll_steps,
        )
        if ctx.post_load_delay_ms > 0:
            await page.wait_for_timeout(ctx.post_load_delay_ms)


_PROFILES: Dict[str, SiteProfile] = {
    "generic": GenericProfile(),
    "twitchtracker": TwitchTrackerProfile(),
    "reddit_search": RedditSearchProfile(),
    "social_public": SocialPublicProfile(),
}


def detect_site_profile(url: str, site_profile: Optional[str] = None) -> str:
    if site_profile:
        normalized = site_profile.strip().lower()
        if normalized not in KNOWN_PROFILES:
            raise ValueError(f"Unknown siteProfile '{site_profile}'. Known: {', '.join(KNOWN_PROFILES)}")
        return normalized
    lower = url.lower()
    if "twitchtracker.com" in lower:
        return "twitchtracker"
    if "reddit.com" in lower:
        return "reddit_search"
    return "generic"


def get_site_profile(name: str) -> SiteProfile:
    return _PROFILES.get(name, _PROFILES["generic"])


def resolve_profile(url: str, site_profile: Optional[str] = None) -> SiteProfile:
    """Resolve a URL + optional override to a concrete SiteProfile instance."""
    name = detect_site_profile(url, site_profile)
    return get_site_profile(name)


def proxy_attempts(
    url: str,
    use_proxy: Optional[bool],
    req: Any,
    *,
    scraper_browser: str,
    cdp_url: Optional[str],
    cdp_ephemeral: bool,
) -> List[bool]:
    """Return ordered proxy on/off attempts for this URL and request."""
    site_override = getattr(req, "siteProfile", None) or getattr(req, "site_profile", None)
    profile = resolve_profile(url, site_override)
    return profile.proxy_attempts(use_proxy, scraper_browser, cdp_url, cdp_ephemeral)


async def wait_after_navigation(page, profile: SiteProfile, ctx: ScrapeContext) -> None:
    await profile.after_navigation(page, ctx)


def validate_html(html: str, profile: SiteProfile, ctx: ScrapeContext) -> Optional[str]:
    return profile.validate_html(html, ctx)


async def post_process_html(html: str, page, profile: SiteProfile, ctx: ScrapeContext) -> str:
    return await profile.post_process_html(page, html, ctx)
