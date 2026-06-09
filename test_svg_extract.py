import asyncio
import json
import re
from main import open_scrape_session, wait_for_twitchtracker_ready, SVG_CHART_SAMPLE_JS, inject_viewer_chart_script

URL = "https://twitchtracker.com/jynxzi/streams/318832886110"

async def main():
    session = await open_scrape_session(use_proxy=False)
    try:
        page = await session.context.new_page()
        await page.goto(URL, wait_until="domcontentloaded", timeout=120000)
        await wait_for_twitchtracker_ready(page, "318832886110", timeout_ms=90000)
        raw = await page.evaluate(SVG_CHART_SAMPLE_JS)
        print("raw:", json.dumps(raw)[:500] if raw else None)
        if raw and isinstance(raw, list):
            ys = [p["y"] for p in raw]
            print("y range:", min(ys), max(ys), "count:", len(ys))
        html = await page.content()
        html = inject_viewer_chart_script(html, raw or [])
        m = re.search(r'id="streamclone-viewer-chart"[^>]*>([^<]+)</script>', html)
        if m:
            inj = json.loads(m.group(1))
            ys = [p["y"] for p in inj]
            print("injected y range:", min(ys), max(ys), "count:", len(ys))
    finally:
        await session.close()

asyncio.run(main())
