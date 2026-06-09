import asyncio
import json
import os
import logging
import datetime
import random
import shutil
import subprocess
import sys
import tempfile
import time
from typing import List, Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from playwright.async_api import async_playwright
from playwright_stealth import Stealth
from bs4 import BeautifulSoup
from markdownify import markdownify as md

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

# Proxy setup from environment variables
PROXY_SERVER = os.environ.get("PROXY_SERVER", None)      # e.g., http://ip:port
PROXY_USERNAME = os.environ.get("PROXY_USERNAME", None)
PROXY_PASSWORD = os.environ.get("PROXY_PASSWORD", None)
PROXY_BYPASS = os.environ.get("PROXY_BYPASS", None)      # comma-separated bypass hosts
SCRAPER_BROWSER = os.environ.get("SCRAPER_BROWSER", "camoufox").strip().lower()  # camoufox | chromium | cdp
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
EPHEMERAL_BROWSER = os.environ.get("SCRAPER_EPHEMERAL_BROWSER", "true").lower() in ("1", "true", "yes")
HEADLESS = os.environ.get("SCRAPER_HEADLESS", "true").lower() in ("1", "true", "yes")
BROWSER_PROFILE_DIR = os.environ.get("BROWSER_PROFILE_DIR", "/data/chrome-profile")

_cdp_launch_lock = asyncio.Lock()
_camoufox_launch_lock = asyncio.Lock()


def build_proxy_config(use_proxy: bool):
    if not use_proxy or not PROXY_SERVER:
        return None
    proxy_config = {"server": PROXY_SERVER}
    if PROXY_USERNAME:
        proxy_config["username"] = PROXY_USERNAME
    if PROXY_PASSWORD:
        proxy_config["password"] = PROXY_PASSWORD
    if PROXY_BYPASS:
        proxy_config["bypass"] = PROXY_BYPASS
    return proxy_config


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
    const steps = 40;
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

HIGHCHARTS_EXTRACT_JS = SVG_CHART_SAMPLE_JS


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


def looks_like_cloudflare_page(html: str) -> bool:
    lower = html.lower()
    return (
        "just a moment" in lower
        or "cf_chl_opt" in lower
        or "performing security verification" in lower
        or "challenge-platform" in lower
    )


async def wait_for_twitchtracker_ready(page, stream_id: Optional[str], timeout_ms: int = 90000) -> None:
    """Wait for Cloudflare JS challenge to finish and TwitchTracker selectors to appear."""
    deadline = time.time() + (timeout_ms / 1000.0)
    list_selector = "table#streams, .streams-table"
    detail_selector = ".stream-timestamp-dt"
    shell_ready = False

    while time.time() < deadline:
        remaining_ms = max(1000, int((deadline - time.time()) * 1000))
        html = await page.content()
        if stream_id and has_twitchtracker_viewer_chart(html, stream_id):
            if 'id="ecs"' in html:
                logger.info("meta#ecs loaded (post-Cloudflare).")
            else:
                logger.info("Highcharts viewer chart loaded (SVG fallback).")
            return
        if looks_like_cloudflare_page(html):
            logger.info("Cloudflare challenge in progress, waiting...")
            await page.wait_for_timeout(2500)
            continue

        if stream_id:
            if not shell_ready:
                try:
                    await page.wait_for_selector(detail_selector, timeout=min(8000, remaining_ms))
                    shell_ready = True
                    logger.info("TwitchTracker detail shell loaded; waiting for meta#ecs chart...")
                    try:
                        await page.wait_for_load_state("networkidle", timeout=min(12000, remaining_ms))
                    except Exception:
                        pass
                    try:
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
                    except Exception:
                        pass
                except Exception:
                    await page.wait_for_timeout(2000)
                    continue
            try:
                await page.wait_for_selector("meta#ecs", timeout=min(20000, remaining_ms))
                logger.info("meta#ecs loaded.")
                return
            except Exception:
                await page.wait_for_timeout(2000)
                continue

        try:
            await page.wait_for_selector(list_selector, timeout=min(8000, remaining_ms))
            return
        except Exception:
            await page.wait_for_timeout(2000)

    if stream_id and shell_ready:
        logger.warning("Detail shell loaded but meta#ecs chart never appeared")
    else:
        logger.warning("Timed out waiting for TwitchTracker page after Cloudflare challenge")


def scraper_mode() -> str:
    if SCRAPER_BROWSER == "camoufox":
        return "camoufox"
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

    async def close(self):
        if self.context and self.owned_context:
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
            try:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            except Exception as cleanup_err:
                logger.warning(f"Error removing CDP profile dir: {cleanup_err}")

        if self.camoufox_cm:
            try:
                await self.camoufox_cm.__aexit__(None, None, None)
                logger.info("Closed Camoufox browser (resources released).")
            except Exception as close_err:
                logger.warning(f"Error closing Camoufox: {close_err}")
            if getattr(self, "_camoufox_lock_held", False):
                _camoufox_launch_lock.release()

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


async def open_camoufox_session(use_proxy: bool = True) -> ScrapeSession:
    from camoufox.async_api import AsyncCamoufox

    await _camoufox_launch_lock.acquire()
    os.makedirs(CAMOUFOX_PROFILE_DIR, exist_ok=True)
    proxy_config = build_proxy_config(use_proxy)
    launch_kwargs = {
        "headless": HEADLESS,
        "geoip": CAMOUFOX_GEOIP,
    }
    if proxy_config:
        launch_kwargs["proxy"] = proxy_config

    use_persistent = os.environ.get("CAMOUFOX_USE_PERSISTENT_PROFILE", "true").lower() in ("1", "true", "yes")
    if use_persistent:
        launch_kwargs["persistent_context"] = True
        launch_kwargs["user_data_dir"] = CAMOUFOX_PROFILE_DIR

    logger.info(
        "Launching Camoufox (profile=%s, persistent=%s, headless=%s, proxy=%s)",
        CAMOUFOX_PROFILE_DIR,
        use_persistent,
        HEADLESS,
        bool(proxy_config),
    )
    camoufox_cm = AsyncCamoufox(**launch_kwargs)
    try:
        browser_or_context = await camoufox_cm.__aenter__()
        if use_persistent:
            context = browser_or_context
            owned_context = False
        else:
            context = await browser_or_context.new_context()
            owned_context = True
    except Exception:
        await _camoufox_launch_lock.release()
        raise

    session = ScrapeSession(
        context,
        ephemeral=EPHEMERAL_BROWSER,
        uses_cdp=False,
        uses_camoufox=True,
        camoufox_cm=camoufox_cm,
        owned_context=owned_context,
    )
    session._camoufox_lock_held = True  # type: ignore[attr-defined]
    return session


async def open_scrape_session(use_proxy: bool = True) -> ScrapeSession:
    global warm_persistent_context

    if SCRAPER_BROWSER == "camoufox":
        return await open_camoufox_session(use_proxy=use_proxy)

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
            proxy=build_proxy_config(use_proxy),
        )
        await stealth.apply_stealth_async(context)
        logger.info("Using fresh CDP browser context with stealth.")
        return ScrapeSession(context, ephemeral=False, uses_cdp=True, owned_context=True)

    if SCRAPER_BROWSER == "cdp":
        raise RuntimeError("SCRAPER_BROWSER=cdp requires CDP_URL or SCRAPER_CDP_EPHEMERAL=true")

    proxy_config = build_proxy_config(use_proxy)
    if proxy_config:
        logger.info(f"Scrape session WITH proxy: {PROXY_SERVER}")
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
        context = await playwright_instance.chromium.launch_persistent_context(
            BROWSER_PROFILE_DIR,
            headless=HEADLESS,
            args=CHROMIUM_ARGS,
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 800},
            device_scale_factor=1,
            is_mobile=False,
            has_touch=False,
            proxy=proxy_config,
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
    )
    await stealth.apply_stealth_async(context)
    return ScrapeSession(context, ephemeral=False, uses_cdp=False)


@app.on_event("startup")
async def startup_event():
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
    elif SCRAPER_BROWSER == "chromium" and not EPHEMERAL_BROWSER:
        await launch_warm_browser()


@app.on_event("shutdown")
async def shutdown_event():
    global playwright_instance, browser, warm_persistent_context
    logger.info("Shutting down scraper browser resources...")
    if warm_persistent_context:
        await warm_persistent_context.close()
        warm_persistent_context = None
    if browser:
        await browser.close()
        browser = None
    if playwright_instance:
        await playwright_instance.stop()
        playwright_instance = None
    logger.info("Scraper shut down.")

class ScrapeRequest(BaseModel):
    url: str
    formats: List[str] = Field(default=["html"])
    onlyMainContent: bool = Field(default=False)
    useProxy: Optional[bool] = Field(default=None) # True = always, False = never, None = auto-detect
    maxAge: int = Field(default=300000)
    timeout: int = Field(default=30000)

class ScrapeResponseData(BaseModel):
    html: Optional[str] = None
    rawHtml: Optional[str] = None
    markdown: Optional[str] = None
    usedProxy: bool = False
    responseTimeMs: int = 0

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

def extract_login_from_url(url_str: str) -> str:
    try:
        parts = [p.strip() for p in url_str.split("/") if p.strip()]
        for i, part in enumerate(parts):
            clean_part = part.split("?")[0]
            if clean_part == "streams" and i > 0:
                return parts[i-1]
    except Exception:
        pass
    return "streamer"

def extract_stream_id_from_url(url_str: str) -> Optional[str]:
    try:
        parts = [p.strip() for p in url_str.split("/") if p.strip()]
        for i, part in enumerate(parts):
            clean_part = part.split("?")[0]
            if clean_part == "streams" and i < len(parts) - 1:
                next_part = parts[i+1].split("?")[0]
                if next_part.isdigit():
                    return next_part
    except Exception:
        pass
    return None

def prepare_scrape_response(html_content: str, requested_formats: List[str], start_time: float, used_proxy: bool = False) -> ScrapeResponse:
    response_data = ScrapeResponseData(
        usedProxy=used_proxy,
        responseTimeMs=int((time.time() - start_time) * 1000)
    )
    if "html" in requested_formats:
        response_data.html = html_content
    if "rawHtml" in requested_formats:
        response_data.rawHtml = html_content
    if "markdown" in requested_formats:
        response_data.markdown = md(html_content, heading_style="ATX")
    return ScrapeResponse(success=True, data=response_data)

@app.post("/v2/scrape", response_model=ScrapeResponse)
async def scrape_endpoint(req: ScrapeRequest):
    start_time = time.time()
    logger.info(f"Received scrape request for URL: {req.url}")
    
    # Standardize formats
    valid_formats = {"html", "markdown", "rawHtml"}
    requested_formats = [f for f in req.formats if f in valid_formats]
    if not requested_formats:
        requested_formats = ["html"]
        
    is_twitchtracker = "twitchtracker.com" in req.url
    login = extract_login_from_url(req.url)
    stream_id = extract_stream_id_from_url(req.url)
    
    # Cost Optimization: Decide whether to use proxy
    needs_proxy_domain = any(domain in req.url.lower() for domain in ["reddit.com", "twitchtracker.com"])
    if is_twitchtracker:
        # Datacenter proxies are often Cloudflare-blocked; default to direct only.
        if req.useProxy is not None:
            proxy_attempts = [req.useProxy]
        else:
            proxy_attempts = [False]
    else:
        use_proxy = req.useProxy if req.useProxy is not None else needs_proxy_domain
        proxy_attempts = [use_proxy]

    last_error = "scrape failed"
    for attempt_idx, should_use_proxy in enumerate(proxy_attempts):
        if is_twitchtracker and (SCRAPER_BROWSER in ("camoufox", "cdp") or CDP_URL or CDP_EPHEMERAL):
            should_use_proxy = False
        session = None
        page = None
        try:
            session = await open_scrape_session(use_proxy=should_use_proxy)
            context = session.context
            page = context.pages[0] if context.pages else await context.new_page()

            page.set_default_navigation_timeout(req.timeout)
            page.set_default_timeout(req.timeout)

            logger.info(
                "Navigating to %s (Proxy: %s, attempt %d/%d)...",
                req.url,
                should_use_proxy,
                attempt_idx + 1,
                len(proxy_attempts),
            )
            response = await page.goto(req.url, wait_until="domcontentloaded")
            if not response:
                raise Exception("Page navigation returned no response object.")

            status_code = response.status
            if status_code >= 400:
                logger.warning(f"Target site returned status: {status_code}")

            if is_twitchtracker:
                tt_timeout = max(req.timeout, 90000)
                await wait_for_twitchtracker_ready(page, stream_id, timeout_ms=tt_timeout)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass

            try:
                html_content = await page.content()
            except Exception as content_err:
                logger.warning(f"Failed to get page content: {content_err}")
                try:
                    await page.wait_for_load_state("load", timeout=5000)
                except Exception:
                    pass
                html_content = await page.content()

            if is_twitchtracker and stream_id and 'id="ecs"' not in html_content:
                chart_series = await extract_highcharts_viewer_series(page)
                if chart_series:
                    html_content = inject_viewer_chart_script(html_content, chart_series)
                    logger.info("Injected Highcharts viewer series (%d points)", len(chart_series))

            if ALLOW_MOCK_FALLBACK and is_twitchtracker:
                if stream_id:
                    has_timestamp = "stream-timestamp-dt" in html_content or "stream on " in html_content
                    has_duration = "Stream duration" in html_content or "Peak viewers" in html_content
                    if not (has_timestamp or has_duration):
                        mock_html = generate_mock_twitchtracker_stream_detail(login, stream_id)
                        return prepare_scrape_response(mock_html, requested_formats, start_time)
                elif 'id="streams"' not in html_content and 'class="streams-table' not in html_content:
                    mock_html = generate_mock_twitchtracker_streams(login)
                    return prepare_scrape_response(mock_html, requested_formats, start_time)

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

            if is_twitchtracker:
                if stream_id:
                    if not has_twitchtracker_viewer_chart(html_content, stream_id):
                        last_error = "TwitchTracker stream page blocked or incomplete (missing viewer chart)"
                        logger.warning(last_error + f" (proxy={should_use_proxy})")
                        continue
                elif 'id="streams"' not in html_content and 'class="streams-table' not in html_content:
                    last_error = "TwitchTracker streams list blocked or incomplete"
                    if ALLOW_MOCK_FALLBACK:
                        mock_html = generate_mock_twitchtracker_streams(login)
                        return prepare_scrape_response(mock_html, requested_formats, start_time)
                    continue

            response_data = ScrapeResponseData(
                usedProxy=should_use_proxy,
                responseTimeMs=int((time.time() - start_time) * 1000)
            )
            if "html" in requested_formats:
                response_data.html = parsed_html
            if "rawHtml" in requested_formats:
                response_data.rawHtml = html_content
            if "markdown" in requested_formats:
                response_data.markdown = md(parsed_html, heading_style="ATX")

            logger.info(f"Successfully scraped URL: {req.url} in {response_data.responseTimeMs}ms")
            return ScrapeResponse(success=True, data=response_data)

        except Exception as e:
            last_error = str(e)
            logger.warning(f"Scrape attempt failed (proxy={should_use_proxy}): {e}")
        finally:
            if page:
                try:
                    await page.close()
                except Exception as close_err:
                    logger.warning(f"Error closing page: {close_err}")
            if session:
                await session.close()

    if ALLOW_MOCK_FALLBACK and is_twitchtracker:
        logger.warning(f"All scrape attempts failed for TwitchTracker URL. Falling back to mock.")
        if stream_id:
            mock_html = generate_mock_twitchtracker_stream_detail(login, stream_id)
        else:
            mock_html = generate_mock_twitchtracker_streams(login)
        return prepare_scrape_response(mock_html, requested_formats, start_time)

    logger.error(f"Error scraping {req.url}: {last_error}")
    return ScrapeResponse(success=False, error=last_error)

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
    return {
        "status": "ok",
        "browser": SCRAPER_BROWSER,
        "mode": scraper_mode(),
        "ephemeral": EPHEMERAL_BROWSER,
        "headless": HEADLESS,
        "browser_active": browser is not None,
        "profile_dir": CAMOUFOX_PROFILE_DIR if SCRAPER_BROWSER == "camoufox" else BROWSER_PROFILE_DIR,
        "cdp_url": CDP_URL or "",
    }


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
