"""
Benchmark TwitchTracker scrape across browser engines.
Pass criteria: HTML contains meta#ecs (minute-level viewer chart).

Usage:
  python benchmark_browsers.py
  python benchmark_browsers.py --engines camoufox,chromium
  SCRAPE_URL=https://twitchtracker.com/jynxzi/streams/318832886110 python benchmark_browsers.py
"""
import argparse
import asyncio
import os
import time
from typing import Optional

DEFAULT_URL = "https://twitchtracker.com/jynxzi/streams/318832886110"
CHROMIUM_ARGS = ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
PROFILE_DIR = os.environ.get("BROWSER_PROFILE_DIR", "/data/camoufox-profile")


def _has_chart(html: str, detail: bool) -> bool:
    if not detail:
        return "streams-table" in html or 'id="streams"' in html
    if 'id="ecs"' in html:
        return True
    return "stream-timestamp-dt" in html and "highcharts" in html.lower() and "<svg" in html


def _result(engine: str, html: str, status: Optional[int], elapsed_ms: int, error: str = "", detail: bool = True) -> dict:
    has_chart = _has_chart(html, detail)
    has_ecs = 'id="ecs"' in html
    is_cf = "just a moment" in html.lower() or "cf_chl_opt" in html.lower()
    return {
        "engine": engine,
        "ok": has_chart,
        "status": status,
        "len": len(html),
        "ecs": has_ecs,
        "chart": has_chart,
        "cloudflare": is_cf,
        "elapsed_ms": elapsed_ms,
        "error": error,
    }


async def _wait_for_ecs(page, stream_id: bool, timeout_ms: int = 90000) -> None:
    deadline = time.time() + timeout_ms / 1000.0
    shell_ready = False
    while time.time() < deadline:
        remaining_ms = max(1000, int((deadline - time.time()) * 1000))
        html = await page.content()
        if stream_id and _has_chart(html, True):
            return
        if "just a moment" in html.lower() or "cf_chl_opt" in html.lower():
            await page.wait_for_timeout(2500)
            continue
        if stream_id:
            if not shell_ready:
                try:
                    await page.wait_for_selector(".stream-timestamp-dt", timeout=min(8000, remaining_ms))
                    shell_ready = True
                except Exception:
                    await page.wait_for_timeout(2000)
                    continue
            try:
                await page.wait_for_selector("meta#ecs", timeout=min(15000, remaining_ms))
                return
            except Exception:
                await page.wait_for_timeout(2000)
                continue
        try:
            await page.wait_for_selector("table#streams, .streams-table", timeout=min(8000, remaining_ms))
            return
        except Exception:
            await page.wait_for_timeout(2000)


async def bench_camoufox(url: str, headless: bool) -> dict:
    from camoufox.async_api import AsyncCamoufox

    label = f"camoufox_{'headless' if headless else 'headful'}"
    os.makedirs(PROFILE_DIR, exist_ok=True)
    start = time.time()
    html = ""
    status = None
    try:
        async with AsyncCamoufox(
            headless=headless,
            persistent_context=True,
            user_data_dir=PROFILE_DIR,
            geoip=False,
        ) as context:
            page = context.pages[0] if context.pages else await context.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else None
            await _wait_for_ecs(page, "/streams/" in url and url.rstrip("/").split("/")[-1].isdigit())
            html = await page.content()
    except Exception as e:
        return _result(label, html, status, int((time.time() - start) * 1000), str(e))
    return _result(label, html, status, int((time.time() - start) * 1000))


async def bench_chromium(url: str, headless: bool) -> dict:
    from playwright.async_api import async_playwright

    label = f"chromium_{'headless' if headless else 'headful'}"
    start = time.time()
    html = ""
    status = None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless, args=CHROMIUM_ARGS)
            context = await browser.new_context(viewport={"width": 1280, "height": 800})
            page = await context.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else None
            await _wait_for_ecs(page, "/streams/" in url)
            html = await page.content()
            await browser.close()
    except Exception as e:
        return _result(label, html, status, int((time.time() - start) * 1000), str(e))
    return _result(label, html, status, int((time.time() - start) * 1000))


async def bench_firefox(url: str, headless: bool) -> dict:
    from playwright.async_api import async_playwright

    label = f"firefox_{'headless' if headless else 'headful'}"
    start = time.time()
    html = ""
    status = None
    try:
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=headless)
            context = await browser.new_context(viewport={"width": 1280, "height": 800})
            page = await context.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else None
            await _wait_for_ecs(page, "/streams/" in url)
            html = await page.content()
            await browser.close()
    except Exception as e:
        return _result(label, html, status, int((time.time() - start) * 1000), str(e))
    return _result(label, html, status, int((time.time() - start) * 1000))


async def bench_webkit(url: str, headless: bool) -> dict:
    from playwright.async_api import async_playwright

    label = f"webkit_{'headless' if headless else 'headful'}"
    start = time.time()
    html = ""
    status = None
    try:
        async with async_playwright() as p:
            browser = await p.webkit.launch(headless=headless)
            context = await browser.new_context(viewport={"width": 1280, "height": 800})
            page = await context.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else None
            await _wait_for_ecs(page, "/streams/" in url)
            html = await page.content()
            await browser.close()
    except Exception as e:
        return _result(label, html, status, int((time.time() - start) * 1000), str(e))
    return _result(label, html, status, int((time.time() - start) * 1000))


async def bench_cdp(url: str) -> dict:
    from playwright.async_api import async_playwright

    cdp_url = os.environ.get("CDP_URL", "")
    if not cdp_url:
        return _result("cdp", "", None, 0, "CDP_URL not set")
    label = "cdp"
    start = time.time()
    html = ""
    status = None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_url)
            context = await browser.new_context(viewport={"width": 1280, "height": 800})
            page = await context.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else None
            await _wait_for_ecs(page, "/streams/" in url)
            html = await page.content()
            await context.close()
            await browser.close()
    except Exception as e:
        return _result(label, html, status, int((time.time() - start) * 1000), str(e))
    return _result(label, html, status, int((time.time() - start) * 1000))


ENGINE_RUNNERS = {
    "camoufox_headless": lambda url: bench_camoufox(url, True),
    "camoufox_headful": lambda url: bench_camoufox(url, False),
    "chromium_headless": lambda url: bench_chromium(url, True),
    "chromium_headful": lambda url: bench_chromium(url, False),
    "firefox_headless": lambda url: bench_firefox(url, True),
    "webkit_headless": lambda url: bench_webkit(url, True),
    "cdp": bench_cdp,
}


async def main():
    parser = argparse.ArgumentParser(description="Benchmark TwitchTracker browser engines")
    parser.add_argument("--url", default=os.environ.get("SCRAPE_URL", DEFAULT_URL))
    parser.add_argument(
        "--engines",
        default=",".join(ENGINE_RUNNERS.keys()),
        help="Comma-separated engine names",
    )
    args = parser.parse_args()
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]

    print(f"Target: {args.url}\n")
    results = []
    for name in engines:
        runner = ENGINE_RUNNERS.get(name)
        if not runner:
            print(f"[skip] unknown engine: {name}")
            continue
        print(f"Running {name}...")
        r = await runner(args.url)
        results.append(r)
        mark = "PASS" if r["ok"] else "FAIL"
        print(
            f"  [{mark}] {name}: ecs={r['ecs']} cf={r['cloudflare']} "
            f"status={r['status']} len={r['len']} {r['elapsed_ms']}ms"
            + (f" err={r['error']}" if r["error"] else "")
        )

    passed = [r["engine"] for r in results if r["ok"]]
    print("\n--- Summary ---")
    if passed:
        print(f"Passed: {', '.join(passed)}")
    else:
        print("No engine passed. Try warm profile (scripts/warm-camoufox-profile.ps1) or residential proxy.")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
