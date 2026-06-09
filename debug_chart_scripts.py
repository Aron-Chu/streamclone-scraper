import asyncio
import re

async def main():
    from camoufox.async_api import AsyncCamoufox
    async with AsyncCamoufox(headless=True, persistent_context=True, user_data_dir="/data/camoufox-profile", geoip=False) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://twitchtracker.com/jynxzi/streams/318832886110", wait_until="networkidle", timeout=90000)
        html = await page.content()
        print("highcharts global", "Highcharts" in html)
        for pat in [r"Highcharts\.chart", r"new Highcharts", r'"series"\s*:', r"viewer", r"chartData", r"/api/"]:
            print(pat, len(re.findall(pat, html, re.I)))
        # network responses
        found = []
        page.on("response", lambda r: found.append(r.url) if "twitchtracker" in r.url and r.request.resource_type in ("xhr", "fetch") else None)
        await page.reload(wait_until="networkidle", timeout=90000)
        for u in found[:20]:
            print("xhr", u)

asyncio.run(main())
