"""The `core` service: everything that reads (GitHub, the store, worktree diffs) and the two event streams that any
instance can serve from the store. Nothing here starts a process, so core can be replaced at any time; event-stream
clients reconnect on their own."""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel

from ..github import STAGE_ORDER, TRANSITIONS
from ..runner import TERMINAL
from ..workspace import WorkspaceError
from .common import default_engine, DecisionIn, MemoryIn, auth, auth_or_query, compact, repo_or_400, run_or_404
from ..paths import setting_dir

router = APIRouter()
POLL = 0.4  # seconds between store reads when streaming a run another instance executes


# ---------- health / overview ----------
@router.get("/api/health")
async def health(request: Request):
    s = request.app.state
    try:
        repos, err = await s.gh.repos(), None
    except Exception as e:  # noqa: BLE001
        repos, err = [], str(e)
    return {"ok": True, "demo": s.demo, "chat": s.chat.available(), "runner": s.runner.available(), "repos": repos,
            "github_error": err or getattr(s, "github_error", None), "workspace": str(s.ws.root), "data": str(s.store.path),
            "max_parallel": s.runner.max_parallel, "max_parallel_chats": getattr(s.runner, "max_parallel_chats", None),
            "max_parallel_workers": getattr(s.runner, "max_parallel_workers", None), "role": getattr(s, "role", "all"), "instance": s.runner.instance_url,
            "errors": {"hooks": getattr(s.runner, "hook_errors", 0), "repos": dict(getattr(s.gh, "repo_errors", {}) or {})},
            "permissions": getattr(s.runner, "permissions", "guarded"), "models": models_setting(), "supervisor": supervisor_state(),
            "update_ahead": getattr(s, "update_ahead", 0),
            "engines": s.runner.engines() if hasattr(s.runner, "engines") else {"claude": s.runner.available()}, "engine": default_engine()}


@router.get("/api/overview", dependencies=auth)
async def overview(request: Request):
    gh = request.app.state.gh
    issues, pulls, runs = await asyncio.gather(gh.all_issues(), gh.all_pulls(), gh.all_runs(), return_exceptions=True)
    out: dict = {"errors": {}}
    for name, value in (("issues", issues), ("pulls", pulls), ("runs", runs)):
        if isinstance(value, Exception):
            out[name] = []
            out["errors"][name] = str(value)
        else:
            out[name] = value
    pipeline = {stage: [] for stage in STAGE_ORDER}
    backlog = []
    for i in out["issues"]:
        if i.get("stage"):
            pipeline[i["stage"]].append(i)
        elif i.get("isStory"):
            backlog.append(i)
    out["pipeline"] = pipeline
    out["backlog"] = backlog
    out["other"] = [i for i in out["issues"] if not i.get("stage") and not i.get("isStory")]
    return out


def supervisor_state() -> dict:
    """What the supervisor wrote last (any core instance can read its state file)."""
    p = setting_dir("RUN_DIR", "run") / "state.json"
    try:
        state = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    out = {"pid": (state.get("supervisor") or {}).get("pid"), "watch": (state.get("supervisor") or {}).get("watch"), "services": {}}
    for name, svc in (state.get("services") or {}).items():
        out["services"][name] = {"active": svc.get("active_id"), "generation": (state.get("generations") or {}).get(name),
                                 "instances": [{"id": i.get("id"), "state": i.get("state"), "uptime": i.get("uptime")} for i in svc.get("instances") or []],
                                 "error": svc.get("error")}
    return out


def services_down() -> list[dict]:
    """Services the supervisor gave up on (a crash loop): read from its state file, which any core instance can see."""
    p = setting_dir("RUN_DIR", "run") / "state.json"
    try:
        state = json.loads(p.read_text())
    except (OSError, ValueError):
        return []
    return [{"service": name, "error": svc["error"]} for name, svc in (state.get("services") or {}).items() if svc.get("error")]


async def inbox_items(s) -> list[dict]:
    """What needs the operator. An outage is an item too, never an empty list that reads as \"nothing to do\"."""
    issues, pulls, ci = await asyncio.gather(s.gh.all_issues(), s.gh.all_pulls(), s.gh.all_runs(), return_exceptions=True)
    items = []
    errors = {name: str(v)[:200] for name, v in (("issues", issues), ("pulls", pulls), ("ci", ci)) if isinstance(v, Exception)}
    if errors:
        items.append({"kind": "github_error", "repo": "", "ref": "GitHub", "title": "GitHub could not be read: " + "; ".join(f"{k}: {v}" for k, v in errors.items()),
                      "detail": "approvals, PRs and CI failures below may be incomplete"})
    issues = [] if isinstance(issues, Exception) else issues
    pulls = [] if isinstance(pulls, Exception) else pulls
    ci = [] if isinstance(ci, Exception) else ci
    for svc in services_down():
        items.append({"kind": "service_down", "repo": "", "ref": svc["service"], "title": f"{svc['service']} service is down: {svc['error']}",
                      "detail": "scripts/devtoli rollout " + svc["service"]})
    ahead = int(getattr(s, "update_ahead", 0) or 0)
    if ahead:
        items.append({"kind": "cockpit_update", "repo": "", "ref": "cockpit", "title": f"the cockpit is {ahead} commit(s) behind origin",
                      "detail": "run scripts/devtoli update (fast-forward + rollout)"})
    for i in issues:
        if i.get("stage") == "ready":
            items.append({"kind": "approve", "repo": i["repo"], "ref": f"{i['repo']}#{i['number']}", "number": i["number"], "title": i["title"], "url": i["url"]})
        elif i.get("stage") == "blocked":
            items.append({"kind": "answer", "repo": i["repo"], "ref": f"{i['repo']}#{i['number']}", "number": i["number"], "title": i["title"], "url": i["url"]})
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds").replace("+00:00", "Z")
    for r in s.store.runs(status=["blocked", "failed"], limit=50):
        if r.get("kind") in ("chat", "worker"):
            continue  # the front desk reports these itself
        if (r.get("ended_at") or r.get("created_at") or "") >= cutoff:
            items.append({"kind": f"run_{r['status']}", "repo": r["repo"], "ref": f"run {r['id']}", "title": r.get("title") or r["id"], "run_id": r["id"], "detail": r.get("error")})
    ci_cutoff = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds").replace("+00:00", "Z")
    seen_ci: set[tuple] = set()
    for r in sorted(ci, key=lambda x: x.get("updated") or "", reverse=True):  # newest first: one item per workflow+branch
        key = (r["repo"], r.get("name"), r.get("branch"))
        if key in seen_ci:
            continue
        seen_ci.add(key)
        if r.get("conclusion") == "failure" and (r.get("updated") or "") >= ci_cutoff:
            items.append({"kind": "ci_failed", "repo": r["repo"], "ref": f"{r['repo']} {r.get('name')}", "title": f"CI failed: {r.get('name')} on {r.get('branch')}",
                          "url": r.get("url"), "age": r.get("updated")})
    for p in pulls:
        if p.get("agent") and not p.get("isDraft"):
            items.append({"kind": "pr_review", "repo": p["repo"], "ref": f"{p['repo']}!{p['number']}", "number": p["number"], "title": p["title"], "url": p["url"], "age": p.get("updated")})
    hidden = s.store.dismissed()
    for it in items:
        it["key"] = f"{it['kind']}:{it.get('ref') or it.get('run_id')}"
    return [it for it in items if it["key"] not in hidden]


class DismissIn(BaseModel):
    key: str
    hours: float = 24


@router.post("/api/inbox/dismiss", dependencies=auth)
async def inbox_dismiss(body: DismissIn, request: Request):
    """Hide an inbox item for a while (a CI failure you know about, a PR you will review later)."""
    return {"key": body.key, "until": request.app.state.store.dismiss(body.key, body.hours)}


@router.get("/api/inbox", dependencies=auth)
async def inbox(request: Request):
    return await inbox_items(request.app.state)


# ---------- repos ----------
@router.get("/api/repos", dependencies=auth)
async def repos(request: Request, response: Response):
    """The rail. Health comes from the store: a clone the store has not seen yet is checked once and remembered, after
    that the background sweep keeps it current (a health check runs gh and git, so never per poll). A GitHub error is
    reported in the X-Devtoli-Error header and the known repos are still listed."""
    s = request.app.state
    errors = []
    try:
        names = list(await s.gh.repos())
    except Exception as e:  # noqa: BLE001 - GitHub down or rate limited: show the repos the hub already knows
        names, errors = [], [f"repos: {e}"]
    known = {r["full_name"]: r for r in s.store.repos()}
    for k in known:
        if k not in names:
            names.append(k)
    running = Counter(r["repo"] for r in s.store.runs(status=["running", "queued"], limit=500))
    try:
        issues = await s.gh.all_issues()
    except Exception as e:  # noqa: BLE001 - the rail must render even when GitHub is down
        issues, errors = [], errors + [f"issues: {e}"]
    if errors:
        response.headers["X-Devtoli-Error"] = "; ".join(errors)[:500]
    waiting = Counter(i["repo"] for i in issues if i.get("stage") in ("ready", "blocked"))
    out = []
    for n in names:
        rec = known.get(n) or {}
        health = rec.get("health")
        if not health and s.ws.is_cloned(n):  # first sight of a clone: check it once, keep the result
            health = await s.ws.health(n)
            s.store.upsert_repo(n, path=str(s.ws.path_for(n)), health=health)
        health = health or {"cloned": {"ok": False}, "score": "grey"}
        out.append({"full_name": n, "onboarded": health.get("cloned", {}).get("ok") is True, "path": rec.get("path") or str(s.ws.path_for(n)),
                    "health": health, "score": health.get("score", "grey"), "running": running.get(n, 0), "waiting": waiting.get(n, 0),
                    "onboarded_at": rec.get("onboarded_at")})
    return out


async def health_loop(s, interval: float = 600) -> None:
    """Runs in the core service: every ten minutes recompute the health of every known repo (gh label/secret lists and
    a git fetch), so the rail is current without ever paying for it inside a request."""
    await asyncio.sleep(20)
    while True:
        for rec in s.store.repos():
            try:
                h = await s.ws.health(rec["full_name"])
                if h.get("cloned", {}).get("ok"):
                    s.store.upsert_repo(rec["full_name"], path=rec.get("path") or str(s.ws.path_for(rec["full_name"])), health=h)
            except Exception as e:  # noqa: BLE001 - one repo's trouble must not stop the sweep
                print(f"health {rec['full_name']}: {type(e).__name__}: {e}", flush=True)
            await asyncio.sleep(2)
        await asyncio.sleep(interval)


@router.post("/api/repos/{owner}/{repo}/health", dependencies=auth)
async def repo_health(owner: str, repo: str, request: Request):
    s = request.app.state
    full = repo_or_400(s.ws, f"{owner}/{repo}")
    h = await s.ws.health(full)
    if h.get("cloned", {}).get("ok"):
        s.store.upsert_repo(full, path=str(s.ws.path_for(full)), health=h)
    return h


# ---------- runs (reads) ----------
@router.get("/api/runs", dependencies=auth)
async def list_runs(request: Request, repo: str | None = None, status: str | None = None, kind: str | None = None, limit: int = 50):
    runs = request.app.state.store.runs(repo=repo, status=status.split(",") if status else None, limit=min(max(limit, 1), 500))
    return [r for r in runs if not kind or r.get("kind") == kind]


@router.get("/api/runs/live", dependencies=auth)
async def live_runs(request: Request):
    """What every agent is doing right now: active runs (and ones finished in the last two minutes) with their last lines."""
    s = request.app.state
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
    out = []
    for r in s.store.runs(limit=100):
        active = r["status"] in ("running", "queued")
        if not active and (r.get("ended_at") or "") < cutoff:
            continue
        lines = compact(s.store.events(r["id"], limit=40))
        out.append({"id": r["id"], "kind": r.get("kind"), "status": r["status"], "repo": r["repo"], "title": r.get("title"),
                    "agent_name": r.get("agent_name"), "assistant": r.get("kind") == "chat", "parent_id": r.get("parent_id"),
                    "report_of": r.get("report_of"), "lines": lines, "last": lines[-1] if lines else "", "cost_usd": r.get("cost_usd")})
    return out


@router.get("/api/runs/{run_id}", dependencies=auth)
async def get_run(run_id: str, request: Request):
    s = request.app.state
    run = run_or_404(s.store, run_id)
    run["children"] = s.store.children(run_id)
    return run


@router.get("/api/runs/{run_id}/tail", dependencies=auth)
async def run_tail(run_id: str, request: Request, n: int = 20):
    s = request.app.state
    run = run_or_404(s.store, run_id)
    events = s.store.events(run_id)
    return {"run": run, "events": events[-max(1, min(n, 200)):]}


def _sse(ev: dict) -> str:
    return f"id: {ev['seq']}\nevent: {ev['type']}\ndata: {json.dumps(ev['payload'])}\n\n"


@router.get("/api/runs/{run_id}/events", dependencies=auth_or_query)
async def run_events(run_id: str, request: Request, after: int = 0, last_event_id: str | None = Header(default=None)):
    """The run's events as they happen. When this process executes the run they are fanned out in memory; otherwise
    (another instance runs it, or it already ended) they are followed in the store, so any service can serve them."""
    s = request.app.state
    run_or_404(s.store, run_id)
    if last_event_id and last_event_id.strip().isdigit():  # EventSource auto-reconnect resumes where it left off
        after = max(after, int(last_event_id))

    async def gen() -> AsyncIterator[str]:
        last = after
        if s.runner.has(run_id):
            q = s.runner.subscribe(run_id)  # subscribe before the replay so nothing falls between the two
            try:
                for ev in s.store.events(run_id, after):
                    last = ev["seq"]
                    yield _sse(ev)
                while True:
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if item is None:
                        break
                    if item["seq"] <= last:
                        continue
                    last = item["seq"]
                    yield _sse(item)
            finally:
                s.runner.unsubscribe(run_id, q)
        else:
            quiet = 0.0
            while True:
                status = (s.store.run(run_id) or {}).get("status")  # status first, events second: nothing is missed at the end
                new = s.store.events(run_id, last)
                for ev in new:
                    last = ev["seq"]
                    yield _sse(ev)
                if status in TERMINAL or status is None:
                    for ev in s.store.events(run_id, last):
                        last = ev["seq"]
                        yield _sse(ev)
                    break
                quiet = 0.0 if new else quiet + POLL
                if quiet >= 15:
                    yield ": ping\n\n"
                    quiet = 0.0
                await asyncio.sleep(POLL)
        run = s.store.run(run_id) or {}
        yield "event: done\ndata: " + json.dumps({"status": run.get("status"), "cost_usd": run.get("cost_usd"), "turns": run.get("turns"),
                                                 "pr_url": run.get("pr_url"), "error": run.get("error")}) + "\n\n"

    return request.app.state.stream(gen())


@router.get("/api/runs/{run_id}/diff", dependencies=auth)
async def run_diff(run_id: str, request: Request):
    s = request.app.state
    run = run_or_404(s.store, run_id)
    if run.get("mode") != "worktree" or not run.get("worktree"):
        raise HTTPException(400, "diffs are only available for worktree runs")
    try:
        base = await s.ws.default_branch(s.ws.path_for(run["repo"]))
        return await s.ws.diff(Path(run["cwd"]), base)
    except WorkspaceError as e:
        raise HTTPException(502, str(e))


# ---------- issues ----------
@router.get("/api/issues/{owner}/{repo}/{number}", dependencies=auth)
async def issue_detail(owner: str, repo: str, number: int, request: Request):
    try:
        return await request.app.state.gh.issue(f"{owner}/{repo}", number)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e))


@router.post("/api/issues/{owner}/{repo}/{number}/{decision}", dependencies=auth)
async def decide(owner: str, repo: str, number: int, decision: str, body: DecisionIn | None, request: Request):
    if decision not in TRANSITIONS:
        raise HTTPException(400, f"decision must be one of {', '.join(TRANSITIONS)}")
    try:
        return await request.app.state.gh.transition(f"{owner}/{repo}", number, decision, (body.reason if body else ""))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e))


# ---------- memory ----------
@router.post("/api/prune", dependencies=auth)
async def prune(request: Request, keep_days: int | None = None):
    """Drop old events, feed lines, reports and runs (the daily job does this on its own; here it runs now)."""
    s = request.app.state
    return s.store.prune(keep_days or keep_days_setting())


def models_setting() -> list[str]:
    import os
    raw = os.environ.get("DEVTOLI_MODELS") or "claude-opus-5-5,claude-sonnet-5-5,claude-haiku-5-5"
    return [m.strip() for m in raw.split(",") if m.strip()]


def keep_days_setting() -> int:
    import os
    return max(1, int(os.environ.get("DEVTOLI_KEEP_DAYS") or 30))


async def update_loop(s, interval: float = 600) -> None:
    """Runs in the core service: is the checkout the cockpit runs from behind origin? The count feeds the inbox."""
    root = Path(__file__).resolve().parents[3]
    await asyncio.sleep(30)
    while True:
        try:
            async def git(*args: str) -> str:
                p = await asyncio.create_subprocess_exec("git", "-C", str(root), *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                out, _ = await asyncio.wait_for(p.communicate(), timeout=120)
                return out.decode(errors="replace").strip()
            await git("fetch", "-q", "origin")
            head = await git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD") or "origin/main"
            s.update_ahead = int(await git("rev-list", "--count", f"HEAD..{head}") or 0)
        except Exception as e:  # noqa: BLE001 - no origin, no git: nothing to report
            print(f"update check: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(interval)


async def prune_loop(store, interval: float = 6 * 3600) -> None:
    """Runs in the core service: prune once an hour after start, then every `interval` seconds."""
    await asyncio.sleep(3600 if interval > 3600 else interval)
    while True:
        try:
            out = store.prune(keep_days_setting())
            if any(out.values()):
                print(f"prune: {out}", flush=True)
        except Exception as e:  # noqa: BLE001 - never let housekeeping kill the service
            print(f"prune failed: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(interval)


@router.post("/api/memory", dependencies=auth)
async def memory_add(body: MemoryIn, request: Request):
    s = request.app.state
    caller = s.store.run(body.caller) if body.caller else None
    status = "candidate" if caller and caller.get("kind") == "worker" else "trusted"
    try:
        return s.memory.add(body.scope, body.text, body.tags, status=status, source=body.caller if caller else None)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/memory/{scope}/{entry_id}/promote", dependencies=auth)
async def memory_promote(scope: str, entry_id: str, request: Request):
    if not request.app.state.memory.promote(scope, entry_id):
        raise HTTPException(404, "no such memory")
    return {"ok": True}


@router.get("/api/memory", dependencies=auth)
async def memory_search(request: Request, scope: str = "assistant", q: str | None = None, k: int = 10):
    m = request.app.state.memory
    return m.search(scope, q, k=k) if q else list(reversed(m.all(scope)))[:k]


@router.get("/api/memory/scopes", dependencies=auth)
async def memory_scopes(request: Request):
    return request.app.state.memory.scopes()


@router.delete("/api/memory/{scope}/{entry_id}", dependencies=auth)
async def memory_forget(scope: str, entry_id: str, request: Request):
    if not request.app.state.memory.forget(scope, entry_id):
        raise HTTPException(404, "no such memory")
    return {"ok": True}


@router.get("/api/chat/history", dependencies=auth)
async def chat_history(request: Request, session_id: str = "dashboard", limit: int = 30):
    """What the page shows after a reload: the conversation so far, plus the newest feed seq so replayed events are not shown twice."""
    s = request.app.state
    return {"items": s.store.chat_history(session_id, limit), "feed_last": s.store.feed_last()}


# ---------- the assistant's feed ----------
@router.get("/api/chat/events", dependencies=auth_or_query)
async def chat_events(request: Request, replay: int = 0):
    """Everything the assistant says and every delegation, as server-sent events (the page speaks and shows them).
    Read from the store, so it survives a rollout of the jobs service; local publishes wake it at once."""
    s = request.app.state

    def line(ev: dict) -> str:
        return f"id: {ev['seq']}\nevent: {ev['type']}\ndata: {json.dumps(ev)}\n\n"

    async def gen():
        q = s.chat.subscribe()
        try:
            last = s.store.feed_last()
            for ev in s.store.feed_tail(replay) if replay else []:
                last = ev["seq"]
                yield line(ev)
            quiet = 0.0
            while True:
                try:
                    await asyncio.wait_for(q.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
                evs = s.store.feed(last)
                for ev in evs:
                    last = ev["seq"]
                    yield line(ev)
                quiet = 0.0 if evs else quiet + 0.5
                if quiet >= 15:
                    yield ": ping\n\n"
                    quiet = 0.0
        finally:
            s.chat.unsubscribe(q)

    return request.app.state.stream(gen())
