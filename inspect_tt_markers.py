import asyncio
import os
import re

PROFILE = os.environ.get("BROWSER_PROFILE_DIR", "/data/camoufox-profile")
URL = os.environ.get("SCRAPE_URL", "https://twitchtracker.com/jynxzi/streams/318832886110")


async def main():
    from camoufox.async_api import AsyncCamoufox

    os.makedirs(PROFILE, exist_ok=True)
    async with AsyncCamoufox(
        headless=True,
        persistent_context=True,
        user_data_dir=PROFILE,
        geoip=False,
    ) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        resp = await page.goto(URL, wait_until="domcontentloaded", timeout=90000)
        await page.wait_for_selector(".stream-timestamp-dt", timeout=30000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        html = await page.content()
        print("status", resp.status if resp else None, "len", len(html))
        for pat in [
            r'id="ecs"',
            r"meta[^>]+id=[\"']ecs[\"']",
            r"Peak viewers",
            r"chart",
            r"highcharts",
            r"stream-timestamp-dt",
            r"Access Denied",
            r"blocked",
        ]:
            m = re.search(pat, html, re.I)
            print(pat, "->", bool(m))
        idx = html.lower().find("ecs")
        if idx >= 0:
            print("ecs_context:", html[max(0, idx - 80) : idx + 120].replace("\n", " ")[:200])
        s = html.find("<svg")
        e = html.find("</svg>")
        print("svg_span", e - s if s >= 0 and e > s else 0)
        if s >= 0 and e > s:
            svg = html[s : e + 6]
            paths = re.findall(r"<path\b([^>]*?)d=\"([^\"]+)\"", svg, re.I)
            for attrs, d in paths:
                if 'fill="none"' in attrs:
                    ys = []
                    toks = d.split()
                    i = 0
                    while i < len(toks):
                        if toks[i] in ("M", "L") and i + 2 < len(toks):
                            ys.append(float(toks[i + 2]))
                            i += 3
                        elif toks[i] == "C" and i + 6 < len(toks):
                            ys.append(float(toks[i + 6]))
                            i += 7
                        else:
                            i += 1
                    yrange = max(ys) - min(ys) if ys else 0
                    print("path", attrs[:80], "tokens", len(toks), "yrange", yrange)


if __name__ == "__main__":
    asyncio.run(main())
