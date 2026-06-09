import asyncio

async def main():
    from camoufox.async_api import AsyncCamoufox
    async with AsyncCamoufox(headless=True, persistent_context=True, user_data_dir="/data/camoufox-profile", geoip=False) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://twitchtracker.com/jynxzi/streams/318832886110", wait_until="networkidle", timeout=90000)
        info = await page.evaluate("""() => {
          const out = { hasHC: typeof Highcharts !== 'undefined', charts: [] };
          if (!out.hasHC) return out;
          for (const chart of Highcharts.charts) {
            if (!chart) continue;
            out.charts.push({
              series: (chart.series || []).map(s => ({
                type: s.type,
                points: (s.points || []).length,
                data: (s.data || []).length,
                sample: (s.points && s.points[0]) ? { x: s.points[0].x, y: s.points[0].y } : null,
              })),
            });
          }
          return out;
        }""")
        print(info)

asyncio.run(main())
