"""What the supervisor asks every instance: are you up, what are you still doing, stop taking new work."""
from __future__ import annotations

import os
import time

from fastapi import APIRouter, Request

from .common import auth, role

router = APIRouter()


def status_of(s) -> dict:
    runner = getattr(s, "runner", None)
    active = (runner.active() if runner else 0) + int(getattr(s, "inflight", 0))
    return {"ok": True, "role": getattr(s, "role", role()), "id": os.environ.get("DEVTOLI_INSTANCE_ID"), "instance": getattr(runner, "instance_url", None),
            "generation": os.environ.get("DEVTOLI_GENERATION"), "pid": os.getpid(), "active": active,
            "draining": bool(getattr(runner, "draining", False)), "uptime": round(time.time() - getattr(s, "started", time.time()), 1)}


@router.get("/internal/status", dependencies=auth)
async def internal_status(request: Request):
    return status_of(request.app.state)


@router.post("/internal/drain", dependencies=auth)
async def internal_drain(request: Request):
    """No new runs from now on; the supervisor waits for `active` to reach zero before it stops this instance."""
    s = request.app.state
    if getattr(s, "runner", None):
        s.runner.drain()
    return status_of(s)
