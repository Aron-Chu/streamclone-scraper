"""Minimal orchestrator for remote scraper workers."""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Streamclone Scraper Orchestrator", version="0.1.0")

ORCHESTRATOR_TOKEN = os.environ.get("ORCHESTRATOR_TOKEN", "").strip()
WORKER_STALE_SEC = int(os.environ.get("WORKER_STALE_SEC", "120"))

_workers: Dict[str, Dict[str, Any]] = {}


class WorkerRegisterRequest(BaseModel):
    id: str
    url: str
    hostname: Optional[str] = None
    capabilities: Dict[str, Any] = Field(default_factory=dict)


class WorkerHeartbeatRequest(BaseModel):
    id: str
    url: Optional[str] = None
    status: str = "healthy"
    health: Dict[str, Any] = Field(default_factory=dict)
    capabilities: Dict[str, Any] = Field(default_factory=dict)


def _auth_ok(authorization: Optional[str]) -> bool:
    if not ORCHESTRATOR_TOKEN:
        return True
    if not authorization or not authorization.startswith("Bearer "):
        return False
    return authorization.removeprefix("Bearer ").strip() == ORCHESTRATOR_TOKEN


@app.get("/health")
def health():
    return {"status": "ok", "workers": len(_workers)}


@app.post("/workers/register")
def register_worker(
    req: WorkerRegisterRequest,
    authorization: Optional[str] = Header(default=None),
):
    if not _auth_ok(authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")
    now = time.time()
    _workers[req.id] = {
        "id": req.id,
        "url": req.url,
        "hostname": req.hostname,
        "capabilities": req.capabilities,
        "status": "registered",
        "registered_at": now,
        "last_seen": now,
        "health": {},
    }
    return {"ok": True, "workerId": req.id}


@app.post("/workers/heartbeat")
def worker_heartbeat(
    req: WorkerHeartbeatRequest,
    authorization: Optional[str] = Header(default=None),
):
    if not _auth_ok(authorization):
        raise HTTPException(status_code=401, detail="Unauthorized")
    now = time.time()
    existing = _workers.get(req.id, {"id": req.id, "registered_at": now})
    existing.update(
        {
            "url": req.url or existing.get("url"),
            "status": req.status,
            "health": req.health,
            "capabilities": req.capabilities or existing.get("capabilities", {}),
            "last_seen": now,
        }
    )
    _workers[req.id] = existing
    return {"ok": True}


@app.get("/workers")
def list_workers(stale: bool = False):
    now = time.time()
    workers: List[Dict[str, Any]] = []
    for worker in _workers.values():
        age = now - float(worker.get("last_seen", 0))
        entry = dict(worker)
        entry["ageSec"] = int(age)
        entry["stale"] = age > WORKER_STALE_SEC
        if stale or not entry["stale"]:
            workers.append(entry)
    workers.sort(key=lambda w: w.get("last_seen", 0), reverse=True)
    return {"workers": workers, "count": len(workers)}


@app.get("/workers/{worker_id}")
def get_worker(worker_id: str):
    worker = _workers.get(worker_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found")
    entry = dict(worker)
    entry["ageSec"] = int(time.time() - float(worker.get("last_seen", 0)))
    return entry
