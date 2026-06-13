#!/usr/bin/env python3
"""Minimal worker agent: registers with orchestrator and reports health."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import time
import uuid
from typing import Any, Dict, Optional

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("worker_agent")


def worker_capabilities() -> Dict[str, Any]:
    return {
        "camoufox": os.environ.get("SCRAPER_BROWSER", "camoufox") == "camoufox",
        "cdp": bool(os.environ.get("CDP_URL")),
        "headless": os.environ.get("SCRAPER_HEADLESS", "true").lower() in ("1", "true", "yes"),
    }


async def camoufox_health_probe() -> Dict[str, Any]:
    try:
        from camoufox.async_api import AsyncCamoufox

        async with AsyncCamoufox(headless=True) as browser:
            context = browser if hasattr(browser, "new_page") else await browser.new_context()
            page = await context.new_page()
            await page.goto("about:blank")
            await page.close()
        return {"ok": True, "engine": "camoufox"}
    except Exception as err:
        return {"ok": False, "engine": "camoufox", "error": str(err)}


async def register_worker(
    orchestrator_url: str,
    worker_id: str,
    worker_url: str,
    token: Optional[str],
) -> None:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = {
        "id": worker_id,
        "url": worker_url,
        "hostname": socket.gethostname(),
        "capabilities": worker_capabilities(),
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(f"{orchestrator_url.rstrip('/')}/workers/register", json=payload, headers=headers)
        resp.raise_for_status()
        logger.info("Registered worker %s", worker_id)


async def heartbeat_loop(
    orchestrator_url: str,
    worker_id: str,
    worker_url: str,
    token: Optional[str],
    interval_sec: float,
) -> None:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            health = await camoufox_health_probe()
            payload = {
                "id": worker_id,
                "url": worker_url,
                "status": "healthy" if health.get("ok") else "degraded",
                "health": health,
                "capabilities": worker_capabilities(),
            }
            try:
                resp = await client.post(
                    f"{orchestrator_url.rstrip('/')}/workers/heartbeat",
                    json=payload,
                    headers=headers,
                )
                resp.raise_for_status()
                logger.info("Heartbeat ok (camoufox=%s)", health.get("ok"))
            except Exception as err:
                logger.warning("Heartbeat failed: %s", err)
            await asyncio.sleep(interval_sec)


async def run_agent(args: argparse.Namespace) -> None:
    worker_id = args.worker_id or os.environ.get("WORKER_ID") or str(uuid.uuid4())
    worker_url = args.worker_url or os.environ.get("WORKER_URL") or f"http://{socket.gethostname()}:8000"
    orchestrator_url = args.orchestrator_url or os.environ.get("ORCHESTRATOR_URL")
    if not orchestrator_url:
        raise SystemExit("ORCHESTRATOR_URL is required")
    token = args.token or os.environ.get("ORCHESTRATOR_TOKEN")
    await register_worker(orchestrator_url, worker_id, worker_url, token)
    await heartbeat_loop(
        orchestrator_url,
        worker_id,
        worker_url,
        token,
        interval_sec=args.interval,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Streamclone scraper worker agent")
    parser.add_argument("--orchestrator-url", default=os.environ.get("ORCHESTRATOR_URL"))
    parser.add_argument("--worker-id", default=os.environ.get("WORKER_ID"))
    parser.add_argument("--worker-url", default=os.environ.get("WORKER_URL"))
    parser.add_argument("--token", default=os.environ.get("ORCHESTRATOR_TOKEN"))
    parser.add_argument("--interval", type=float, default=float(os.environ.get("WORKER_HEARTBEAT_SEC", "30")))
    args = parser.parse_args()
    try:
        asyncio.run(run_agent(args))
    except KeyboardInterrupt:
        logger.info("Worker agent stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
