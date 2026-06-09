import asyncio
import re

async def main():
    from camoufox.async_api import AsyncCamoufox
    async with AsyncCamoufox(headless=True, persistent_context=True, user_data_dir="/data/camoufox-profile", geoip=False) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://twitchtracker.com/jynxzi/streams/318832886110", wait_until="networkidle", timeout=90000)
        html = await page.content()
        for pat in [r"52661", r"chart.*?data", r"viewers?[_\"]?\s*:\s*\[", r"\[\d+,\s*\d+", r"data-graph"]:
            m = re.search(pat, html, re.I)
            print(pat, bool(m))
        # jquery highcharts
        hc = await page.evaluate("""() => {
          try {
            const el = document.querySelector('#chart-wrapper, [class*=highcharts]');
            if (window.jQuery) {
              const hc = window.jQuery(el).highcharts && window.jQuery(el).highcharts();
              if (hc && hc.series) return hc.series.map(s => ({type:s.type, n:(s.points||[]).length}));
            }
            return null;
          } catch(e) { return String(e); }
        }""")
        print("jquery hc", hc)

asyncio.run(main())
