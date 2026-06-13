#!/usr/bin/env python3
"""Manual login helper: export encrypted Playwright storageState into the session vault."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("import_session")


async def capture_storage_state(
    url: str,
    headless: bool,
    timeout_ms: int,
    profile_dir: str,
) -> dict:
    from camoufox.async_api import AsyncCamoufox

    os.makedirs(profile_dir, exist_ok=True)
    launch_kwargs = {
        "headless": headless,
        "geoip": os.environ.get("CAMOUFOX_GEOIP", "false").lower() in ("1", "true", "yes"),
        "persistent_context": True,
        "user_data_dir": profile_dir,
    }
    proxy_server = os.environ.get("PROXY_SERVER")
    if proxy_server:
        proxy = {"server": proxy_server}
        if os.environ.get("PROXY_USERNAME"):
            proxy["username"] = os.environ["PROXY_USERNAME"]
        if os.environ.get("PROXY_PASSWORD"):
            proxy["password"] = os.environ["PROXY_PASSWORD"]
        launch_kwargs["proxy"] = proxy

    logger.info("Opening Camoufox at %s (headless=%s). Log in manually, then press Enter.", url, headless)
    async with AsyncCamoufox(**launch_kwargs) as context:
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_navigation_timeout(timeout_ms)
        await page.goto(url, wait_until="domcontentloaded")
        print(
            "\nComplete login in the browser window, then press Enter here to export storageState...",
            flush=True,
        )
        await asyncio.get_event_loop().run_in_executor(None, sys.stdin.readline)
        state = await context.storage_state()
        return state


def main() -> int:
    parser = argparse.ArgumentParser(description="Import a manual browser session into the encrypted vault.")
    parser.add_argument("--url", required=True, help="Login/start URL (e.g. https://www.reddit.com/login)")
    parser.add_argument("--label", required=True, help="Human label for this session")
    parser.add_argument("--site", required=True, help="Site key (reddit, twitchtracker, youtube, etc.)")
    parser.add_argument("--proxy-id", default=None, help="Optional proxy pool id to bind")
    parser.add_argument("--worker-id", default=None, help="Optional worker id hint")
    parser.add_argument("--id", dest="session_id", default=None, help="Optional fixed session id")
    parser.add_argument("--session-id", dest="session_id", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--headless", action="store_true", help="Run headless (usually false for manual login)")
    parser.add_argument("--timeout", type=int, default=60000, help="Navigation timeout ms")
    parser.add_argument(
        "--profile-dir",
        default=os.environ.get("IMPORT_SESSION_PROFILE_DIR", "/tmp/import-session-profile"),
        help="Temporary Camoufox profile directory",
    )
    parser.add_argument(
        "--vault-dir",
        default=os.environ.get("SESSION_VAULT_DIR", "/data/sessions"),
        help="Session vault directory",
    )
    parser.add_argument("--generate-key", action="store_true", help="Print a Fernet SESSION_VAULT_KEY and exit")
    args = parser.parse_args()

    from sessions import generate_vault_key, save_session

    if args.generate_key:
        print(generate_vault_key())
        return 0

    if not os.environ.get("SESSION_VAULT_KEY"):
        logger.error("SESSION_VAULT_KEY env var is required (or use --generate-key)")
        return 1

    state = asyncio.run(
        capture_storage_state(
            url=args.url,
            headless=args.headless,
            timeout_ms=args.timeout,
            profile_dir=args.profile_dir,
        )
    )
    record = save_session(
        label=args.label,
        site=args.site,
        storage_state=state,
        proxy_id=args.proxy_id,
        worker_id=args.worker_id,
        session_id=args.session_id,
        base_dir=args.vault_dir,
    )
    print(json.dumps({"sessionId": record.id, "label": record.label, "site": record.site}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
