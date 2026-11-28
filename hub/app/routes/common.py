"""Shared by every service process: the role, auth, the host check, request models and small helpers."""
from __future__ import annotations

import hmac
import os
from typing import Literal

import httpx
from fastapi import Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..store import Store
from ..workspace import Workspace

ROLES = ("all", "core", "jobs", "voice")


def role() -> str:
    """Which part of the cockpit this process is (DEVTOLI_ROLE): `all` is the single-process cockpit (tests, Docker);
    the supervisor starts one process per role and the gateway routes to them."""
    r = os.environ.get("DEVTOLI_ROLE") or "all"
    return r if r in ROLES else "all"


# ---------- host check ----------
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1", "hub"}


def host_allowed(host: str) -> bool:
    """The cockpit can start processes on this machine, so only local hostnames may address it (blocks DNS rebinding).
    Add names with DEVTOLI_ALLOWED_HOSTS=a,b when you put it behind a proxy."""
    name = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
    allowed = LOCAL_HOSTS | {h.strip() for h in os.environ.get("DEVTOLI_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return name.lower() in allowed


# ---------- auth ----------
def _same(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and hmac.compare_digest(a.encode(), b.encode())


def origin_allowed(request: Request) -> None:
    """A browser page from another site may not drive the cockpit (state-changing requests carry an Origin header)."""
    origin = request.headers.get("origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        host = origin.split("://", 1)[-1]
        if not host_allowed(host):
            raise HTTPException(403, f"requests from {origin} are not allowed")


def _sent_token(request: Request, header: str | None) -> str | None:
    return header or request.headers.get("x-devhub-token")  # the header's former name


def require_token(request: Request, x_devtoli_token: str | None = Header(default=None)) -> None:
    origin_allowed(request)
    expected = os.environ.get("DEVTOLI_TOKEN")
    if expected and not _same(_sent_token(request, x_devtoli_token), expected):
        raise HTTPException(401, "Missing or wrong X-Devtoli-Token")


def require_token_or_query(request: Request, x_devtoli_token: str | None = Header(default=None), token: str | None = Query(default=None)) -> None:
    """EventSource cannot send headers, so the events routes also accept ?token=."""
    origin_allowed(request)
    expected = os.environ.get("DEVTOLI_TOKEN")
    if expected and not (_same(_sent_token(request, x_devtoli_token), expected) or _same(token, expected)):
        raise HTTPException(401, "Missing or wrong X-Devtoli-Token")


auth = [Depends(require_token)]
auth_or_query = [Depends(require_token_or_query)]

# ---------- models ----------
Mode = Literal["local", "worktree"]
Perm = Literal["acceptEdits", "auto", "dontAsk", "plan", "manual", "bypassPermissions"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
Engine = Literal["claude", "openhands"]  # what executes a run: headless Claude Code, or the OpenHands SDK via scripts/oh_bridge.py


def default_engine() -> str:
    e = (os.environ.get("DEVTOLI_ENGINE") or "claude").strip().lower()
    return e if e in ("claude", "openhands") else "claude"


class RunOptions(BaseModel):
    mode: Mode = "worktree"
    model: str | None = None
    effort: Effort | None = None
    permission_mode: Perm = "acceptEdits"
    max_turns: int = Field(40, ge=1, le=500)
    budget_usd: float | None = Field(None, ge=0)
    engine: Engine | None = None  # default: DEVTOLI_ENGINE


class RunIn(RunOptions):
    repo: str
    prompt: str = Field(min_length=1)
    title: str | None = None


class MessageIn(BaseModel):
    message: str = Field(min_length=1)


class PrIn(BaseModel):
    title: str | None = None
    body: str | None = None


class TaskIn(RunOptions):
    repo: str
    title: str = Field(min_length=1)
    story: str = ""
    acceptance: list[str] = []
    out_of_scope: str = ""
    notes: str = ""
    route: Literal["github", "local"] = "github"


class ChatIn(BaseModel):
    message: str
    session_id: str = "dashboard"


class SpeakIn(BaseModel):
    text: str


class DecisionIn(BaseModel):
    reason: str = ""


class ResetIn(BaseModel):
    session_id: str = "dashboard"


class AssignIn(BaseModel):
    task: str = Field(min_length=3)
    repo: str | None = None
    session_id: str = "dashboard"
    caller: str | None = None  # the run id of the assistant run that is delegating (DEVTOLI_RUN_ID)
    category: str = "other"
    engine: Engine | None = None  # default: DEVTOLI_ENGINE


class MemoryIn(BaseModel):
    scope: str = "assistant"
    text: str = Field(min_length=1)
    tags: list[str] = []
    caller: str | None = None  # DEVTOLI_RUN_ID of the run writing the note; workers' notes are candidates until promoted


# ---------- helpers ----------
def repo_or_400(ws: Workspace, name: str) -> str:
    try:
        return ws.validate_repo(name)
    except ValueError as e:
        raise HTTPException(400, str(e))


def run_or_404(store: Store, run_id: str) -> dict:
    run = store.run(run_id)
    if not run:
        raise HTTPException(404, f"no run {run_id}")
    return run


async def silent(_: str) -> None:
    pass


def compact(events: list[dict], n: int = 6) -> list[str]:
    """The last few things a run did, one short line each (for speech bubbles and tooltips)."""
    lines: list[str] = []
    for e in events:
        t, p = e.get("type"), e.get("payload") or {}
        if t == "assistant":
            for b in p.get("blocks", []):
                if b.get("type") == "text" and (b.get("text") or "").strip():
                    lines.append(b["text"].strip().replace("\n", " ")[:160])
                elif b.get("type") == "tool_use":
                    i = b.get("input") or {}
                    what = i.get("file_path") or i.get("path") or i.get("command") or i.get("pattern") or i.get("url") or ""
                    lines.append(f"> {b.get('name')} {str(what)[:90]}".rstrip())
        elif t == "user":
            for b in p.get("blocks", []):
                if b.get("type") == "tool_result" and b.get("is_error"):
                    lines.append("! " + (b.get("content") or "").strip().splitlines()[0][:120] if (b.get("content") or "").strip() else "! error")
        elif t in ("log", "raw"):
            lines.append((p.get("line") or "")[:120])
        elif t == "error":
            lines.append("error: " + str(p.get("message"))[:120])
        elif t == "result":
            lines.append(("done: " + str(p.get("result") or "").strip().replace("\n", " ")[:140]) if p.get("result") else f"done ({p.get('subtype')})")
    return lines[-n:]


async def forward(base: str, method: str, path: str, body: dict | None = None) -> dict:
    """Call another instance of this cockpit directly (the one that owns a run), with our token."""
    headers = {"X-Devtoli-Token": os.environ["DEVTOLI_TOKEN"]} if os.environ.get("DEVTOLI_TOKEN") else {}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.request(method, base.rstrip("/") + path, json=body, headers=headers)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"the instance that owns this run ({base}) is unreachable: {e}")
    if r.status_code >= 400:
        detail = r.json().get("detail", r.text) if r.headers.get("content-type", "").startswith("application/json") else r.text
        raise HTTPException(r.status_code, detail)
    return r.json()
