"""Proxy pool loading and selection (round-robin or sticky-by-host)."""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger("scraper.proxy")

PROXY_SELECTION = os.environ.get("PROXY_SELECTION", "round_robin").strip().lower()

_lock = threading.Lock()
_rr_index = 0
_sticky_cache: Dict[str, str] = {}
_loaded_pool: Optional[List[Dict[str, Any]]] = None


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def resolve_pool_path(raw: str) -> str:
    """Accept PROXY_POOL as ``file:/path`` or a plain filesystem path."""
    path = raw.strip()
    if path.startswith("file:"):
        path = path[5:]
        if path.startswith("//"):
            path = path[2:] if len(path) > 2 and path[2] != "/" else path[1:]
    return path


def load_proxy_pool(force_reload: bool = False) -> List[Dict[str, Any]]:
    global _loaded_pool
    if _loaded_pool is not None and not force_reload:
        return _loaded_pool
    raw = _env("PROXY_POOL")
    if not raw:
        _loaded_pool = []
        return _loaded_pool
    path = resolve_pool_path(raw)
    if not os.path.isfile(path):
        logger.warning("PROXY_POOL file not found: %s", path)
        _loaded_pool = []
        return _loaded_pool
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            raise ValueError("PROXY_POOL JSON must be an array")
        _loaded_pool = [entry for entry in data if isinstance(entry, dict) and entry.get("server")]
        logger.info("Loaded %d proxies from %s", len(_loaded_pool), path)
    except Exception as err:
        logger.error("Failed to load PROXY_POOL from %s: %s", path, err)
        _loaded_pool = []
    return _loaded_pool


def proxy_entry_to_config(entry: Dict[str, Any], bypass: Optional[str] = None) -> Dict[str, Any]:
    config: Dict[str, Any] = {"server": entry["server"]}
    if entry.get("username"):
        config["username"] = entry["username"]
    if entry.get("password"):
        config["password"] = entry["password"]
    if bypass:
        config["bypass"] = bypass
    return config


def filter_pool_by_type(
    pool: List[Dict[str, Any]],
    pool_type: Optional[str],
) -> List[Dict[str, Any]]:
    if not pool_type:
        return pool
    filtered = [entry for entry in pool if entry.get("type") == pool_type]
    return filtered or pool


def select_proxy_entry(
    target_host: str,
    pool: Optional[List[Dict[str, Any]]] = None,
    mode: Optional[str] = None,
    pool_type: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    entries = pool if pool is not None else load_proxy_pool()
    entries = filter_pool_by_type(entries, pool_type)
    if not entries:
        return None
    selection = (mode or PROXY_SELECTION).lower()
    global _rr_index
    with _lock:
        if selection == "sticky_by_host":
            host = target_host or urlparse(f"https://{target_host}/").hostname or "default"
            cached_id = _sticky_cache.get(host)
            if cached_id:
                for entry in entries:
                    if entry.get("id") == cached_id:
                        return entry
            entry = entries[_rr_index % len(entries)]
            _rr_index += 1
            if entry.get("id"):
                _sticky_cache[host] = entry["id"]
            return entry
        entry = entries[_rr_index % len(entries)]
        _rr_index += 1
        return entry


def build_proxy_config(
    use_proxy: bool,
    target_host: str,
    proxy_id: Optional[str] = None,
    pool_type: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return a Playwright proxy dict or None. Falls back to PROXY_SERVER env."""
    if not use_proxy:
        return None
    pool = load_proxy_pool()
    if proxy_id and pool:
        for entry in filter_pool_by_type(pool, pool_type):
            if entry.get("id") == proxy_id:
                return proxy_entry_to_config(entry, _env("PROXY_BYPASS") or None)
    entry = select_proxy_entry(target_host, pool, pool_type=pool_type)
    if entry:
        return proxy_entry_to_config(entry, _env("PROXY_BYPASS") or None)
    server = _env("PROXY_SERVER")
    if not server:
        return None
    config: Dict[str, Any] = {"server": server}
    username = _env("PROXY_USERNAME")
    password = _env("PROXY_PASSWORD")
    bypass = _env("PROXY_BYPASS")
    if username:
        config["username"] = username
    if password:
        config["password"] = password
    if bypass:
        config["bypass"] = bypass
    return config


def proxy_pool_count() -> int:
    return len(load_proxy_pool())
