import asyncio
import re

async def main():
    from camoufox.async_api import AsyncCamoufox
    async with AsyncCamoufox(headless=True, persistent_context=True, user_data_dir="/data/camoufox-profile", geoip=False) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://twitchtracker.com/jynxzi/streams/318832886110", wait_until="networkidle", timeout=90000)
        html = await page.content()
        for label in ("peak viewers", "stream duration", "avg viewers"):
            idx = html.lower().find(label)
            print(f"--- {label} ---")
            print(html[max(0, idx - 250) : idx + 120].replace("\n", " "))

if __name__ == "__main__":
    asyncio.run(main())
