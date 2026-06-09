import asyncio

async def main():
    from camoufox.async_api import AsyncCamoufox
    from main import extract_highcharts_viewer_series, HIGHCHARTS_EXTRACT_JS

    async with AsyncCamoufox(headless=True, persistent_context=True, user_data_dir="/data/camoufox-profile", geoip=False) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://twitchtracker.com/jynxzi/streams/318832886110", wait_until="networkidle", timeout=90000)
        data = await extract_highcharts_viewer_series(page)
        print("points", len(data) if data else 0)
        if data:
            print("sample", data[:3], "...", data[-1])

if __name__ == "__main__":
    asyncio.run(main())
