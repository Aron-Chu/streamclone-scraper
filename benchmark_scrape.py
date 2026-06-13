"""
Benchmark POST /v2/scrape latency, phase timing, and concurrency.

Usage:
  python benchmark_scrape.py
  python benchmark_scrape.py --workload twitchtracker --concurrency 1,2,4
  SCRAPER_URL=http://localhost:8000/v2/scrape python benchmark_scrape.py --output report.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore

DEFAULT_SCRAPER = os.environ.get("SCRAPER_URL", "http://127.0.0.1:8000/v2/scrape")
DEFAULT_HEALTH = os.environ.get("SCRAPER_HEALTH_URL", "http://127.0.0.1:8000/health")
DEFAULT_LOGIN = os.environ.get("BENCH_LOGIN", "jynxzi")
DEFAULT_STREAM_ID = os.environ.get("BENCH_STREAM_ID", "318832886110")
DEFAULT_TIMEOUT_MS = int(os.environ.get("SCRAPE_TIMEOUT_MS", "90000"))


@dataclass
class Workload:
    name: str
    url: str
    site_profile: Optional[str] = None
    use_proxy: Optional[bool] = None
    pass_check: str = "generic"


WORKLOADS: Dict[str, Workload] = {
    "tt_detail": Workload(
        name="tt_detail",
        url=f"https://twitchtracker.com/{DEFAULT_LOGIN}/streams/{DEFAULT_STREAM_ID}",
        pass_check="twitchtracker_detail",
    ),
    "tt_list": Workload(
        name="tt_list",
        url=f"https://twitchtracker.com/{DEFAULT_LOGIN}/streams",
        pass_check="twitchtracker_list",
    ),
    "generic": Workload(
        name="generic",
        url="https://example.com",
        site_profile="generic",
        pass_check="generic",
    ),
    "reddit": Workload(
        name="reddit",
        url=f"https://www.reddit.com/r/LivestreamFail/search?q={DEFAULT_LOGIN}&restrict_sr=1&sort=new&t=all&limit=8",
        site_profile="reddit_search",
        use_proxy=None,
        pass_check="reddit",
    ),
    "youtube": Workload(
        name="youtube",
        url="https://www.youtube.com/@jynxzi",
        site_profile="social_public",
        pass_check="generic",
    ),
}

WORKLOAD_GROUPS = {
    "twitchtracker": ["tt_detail", "tt_list"],
    "mixed": ["tt_detail", "generic", "reddit", "youtube"],
    "all": list(WORKLOADS.keys()),
}


@dataclass
class ScrapeResult:
    ok: bool
    status_code: int
    total_ms: int
    error: str = ""
    used_proxy: bool = False
    site_profile: str = ""
    timing: Dict[str, Any] = field(default_factory=dict)
    chart_ok: bool = False
    cloudflare: bool = False
    html_len: int = 0
    validation_ok: bool = False
    protection_state: str = ""


def validate_html(html: str, check: str) -> tuple[bool, bool]:
    lower = html.lower()
    cf = "just a moment" in lower or "cf_chl_opt" in lower
    if check == "twitchtracker_detail":
        chart = (
            'id="ecs"' in html
            or 'id="streamclone-viewer-chart"' in html
            or (
                "stream-timestamp-dt" in html
                and "highcharts" in lower
                and "<svg" in lower
            )
        )
        return chart, cf
    if check == "twitchtracker_list":
        return 'id="streams"' in html or "streams-table" in html, cf
    if check == "reddit":
        return "reddit" in lower and len(html) > 5000, cf
    return len(html) > 200, cf


async def scrape_once(
    client: "httpx.AsyncClient",
    scraper_url: str,
    workload: Workload,
    timeout_ms: int,
    max_age_ms: int,
) -> ScrapeResult:
    body: Dict[str, Any] = {
        "url": workload.url,
        "formats": ["rawHtml"],
        "useProxy": workload.use_proxy,
        "timeout": timeout_ms,
        "maxAge": max_age_ms,
    }
    if workload.site_profile:
        body["siteProfile"] = workload.site_profile

    start = time.time()
    try:
        resp = await client.post(scraper_url, json=body, timeout=timeout_ms / 1000 + 60)
        total_ms = int((time.time() - start) * 1000)
        if resp.status_code != 200:
            return ScrapeResult(ok=False, status_code=resp.status_code, total_ms=total_ms, error=f"HTTP {resp.status_code}")
        data = resp.json()
        if not data.get("success"):
            payload = data.get("data") or {}
            validation = payload.get("validation") or {}
            protection = payload.get("protection") or {}
            return ScrapeResult(
                ok=False,
                status_code=resp.status_code,
                total_ms=total_ms,
                error=str(data.get("error") or "scrape failed"),
                validation_ok=bool(validation.get("ok")),
                protection_state=str(
                    protection.get("state")
                    or validation.get("cloudflareState")
                    or ""
                ),
            )
        payload = data.get("data") or {}
        html = payload.get("rawHtml") or payload.get("html") or ""
        chart_ok, cf = validate_html(html, workload.pass_check)
        timing = payload.get("timing") or {}
        validation = payload.get("validation") or {}
        protection = payload.get("protection") or {}
        validation_ok = bool(validation.get("ok", chart_ok))
        protection_state = str(
            protection.get("state")
            or validation.get("cloudflareState")
            or ("challenge_visible" if cf else "none")
        )
        return ScrapeResult(
            ok=chart_ok and validation_ok,
            status_code=resp.status_code,
            total_ms=payload.get("responseTimeMs") or total_ms,
            used_proxy=bool(payload.get("usedProxy")),
            site_profile=str(payload.get("siteProfile") or ""),
            timing=timing,
            chart_ok=chart_ok,
            cloudflare=cf,
            html_len=len(html),
            validation_ok=validation_ok,
            protection_state=protection_state,
        )
    except Exception as err:
        return ScrapeResult(
            ok=False,
            status_code=0,
            total_ms=int((time.time() - start) * 1000),
            error=str(err),
        )


def percentile(values: List[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = int(round((pct / 100.0) * (len(ordered) - 1)))
    return ordered[max(0, min(idx, len(ordered) - 1))]


def summarize(results: List[ScrapeResult]) -> Dict[str, Any]:
    totals = [r.total_ms for r in results if r.total_ms > 0]
    ok = [r for r in results if r.ok]
    phases = ["queueWaitMs", "sessionOpenMs", "navigationMs", "cloudflareDetectMs", "profileWaitMs", "postProcessMs", "teardownMs"]
    phase_stats: Dict[str, Dict[str, int]] = {}
    for phase in phases:
        vals = [int(r.timing.get(phase, 0) or 0) for r in results if r.timing.get(phase) is not None]
        vals = [v for v in vals if v >= 0]
        if vals:
            phase_stats[phase] = {
                "p50": percentile(vals, 50),
                "p95": percentile(vals, 95),
                "mean": int(statistics.mean(vals)),
            }
    validation_failures = [r for r in results if not r.validation_ok]
    protection_states: Dict[str, int] = {}
    for r in results:
        state = r.protection_state or "unknown"
        protection_states[state] = protection_states.get(state, 0) + 1
    return {
        "runs": len(results),
        "success_rate": round(len(ok) / len(results), 3) if results else 0,
        "total_ms": {
            "p50": percentile(totals, 50),
            "p95": percentile(totals, 95),
            "mean": int(statistics.mean(totals)) if totals else 0,
            "min": min(totals) if totals else 0,
            "max": max(totals) if totals else 0,
        },
        "phases": phase_stats,
        "validation_failure_rate": round(len(validation_failures) / len(results), 3) if results else 0,
        "protection_state_counts": protection_states,
    }


async def run_workload(
    scraper_url: str,
    workload_key: str,
    repeats: int,
    concurrency: int,
    timeout_ms: int,
    matrix: str,
    max_age_ms: int,
) -> Dict[str, Any]:
    matrix = (matrix or "A").upper()
    effective_key = "tt_list" if matrix == "C" else workload_key
    workload = WORKLOADS[effective_key]
    cache_warm_ms = max_age_ms if max_age_ms > 0 else 86400000
    if httpx is None:
        raise RuntimeError("httpx is required: pip install httpx")

    async with httpx.AsyncClient() as client:
        sem = asyncio.Semaphore(concurrency)

        async def one_run(run_index: int) -> ScrapeResult:
            age = 0
            if matrix == "B" and run_index > 0:
                age = cache_warm_ms
            async with sem:
                return await scrape_once(client, scraper_url, workload, timeout_ms, age)

        wall_start = time.time()
        tasks = [one_run(i) for i in range(repeats)]
        results = await asyncio.gather(*tasks)
        wall_ms = int((time.time() - wall_start) * 1000)

    summary = summarize(list(results))
    summary["wall_ms"] = wall_ms
    summary["throughput_rps"] = round(
        len([r for r in results if r.ok]) / max(wall_ms / 1000.0, 0.001), 3
    )
    cache_hits = sum(1 for r in results if int(r.timing.get("cacheHitMs", 0) or 0) >= 0 and r.total_ms < 500)
    if matrix == "B" and repeats > 1:
        summary["cache_warm_ms"] = cache_warm_ms
    return {
        "workload": effective_key,
        "url": workload.url,
        "repeats": repeats,
        "concurrency": concurrency,
        "matrix": matrix,
        "max_age_ms": max_age_ms,
        "cache_hits_heuristic": cache_hits,
        "summary": summary,
        "samples": [asdict(r) for r in results],
    }


async def fetch_health(health_url: str) -> Dict[str, Any]:
    if httpx is None:
        return {}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(health_url)
            return resp.json() if resp.status_code == 200 else {}
    except Exception:
        return {}


async def main_async(args: argparse.Namespace) -> int:
    health = await fetch_health(args.health_url)
    if health:
        print(
            f"Scraper health: browser={health.get('browser')} mode={health.get('mode')} "
            f"max_concurrent={health.get('max_concurrent')} cache={health.get('scrape_cache_count')}"
        )

    group = WORKLOAD_GROUPS.get(args.workload, WORKLOAD_GROUPS["twitchtracker"])
    if args.workloads:
        group = [w.strip() for w in args.workloads.split(",") if w.strip() in WORKLOADS]

    concurrencies = [int(c.strip()) for c in args.concurrency.split(",") if c.strip()]
    report: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scraper_url": args.scraper_url,
        "health": health,
        "runs": [],
    }

    matrices = [m.strip().upper() for m in args.matrix.split(",") if m.strip()]
    if not matrices:
        matrices = ["A"]

    for matrix in matrices:
        for workload_key in group:
            for conc in concurrencies:
                print(f"\n=== matrix={matrix} {workload_key} concurrency={conc} repeats={args.repeats} ===")
                run = await run_workload(
                    args.scraper_url,
                    workload_key,
                    repeats=args.repeats,
                    concurrency=conc,
                    timeout_ms=args.timeout_ms,
                    matrix=matrix,
                    max_age_ms=args.max_age_ms,
                )
                report["runs"].append(run)
                s = run["summary"]
                t = s["total_ms"]
                print(
                    f"  success={s['success_rate']:.0%} p50={t['p50']}ms p95={t['p95']}ms "
                    f"validation_fail={s['validation_failure_rate']:.0%} "
                    f"throughput={s['throughput_rps']}/s wall={s['wall_ms']}ms"
                )
                for phase, stats in s.get("phases", {}).items():
                    print(f"    {phase}: p50={stats['p50']}ms p95={stats['p95']}ms")
                print(f"    protection_states={s.get('protection_state_counts', {})}")

    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
        print(f"\nWrote {args.output}")

    any_ok = any(r["summary"]["success_rate"] > 0 for r in report["runs"])
    return 0 if any_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark streamclone-scraper /v2/scrape")
    parser.add_argument("--scraper-url", default=DEFAULT_SCRAPER)
    parser.add_argument("--health-url", default=DEFAULT_HEALTH)
    parser.add_argument("--workload", default="twitchtracker", choices=list(WORKLOAD_GROUPS.keys()))
    parser.add_argument("--workloads", default="", help="Override comma-separated workload keys")
    parser.add_argument("--concurrency", default="1,2,4")
    parser.add_argument("--matrix", default="A", help="A=cold, B=cache warm repeat, C=tt_list workload")
    parser.add_argument("--max-age-ms", type=int, default=0, help="maxAge for matrix B warm repeats")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS)
    parser.add_argument(
        "--output",
        default="",
        help="JSON report path (default: benchmark-scrape-<timestamp>.json in cwd)",
    )
    args = parser.parse_args()
    if not args.output:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        args.output = f"benchmark-scrape-{ts}.json"
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
