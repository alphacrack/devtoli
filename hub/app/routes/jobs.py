"""The `jobs` service: everything that starts or owns a process (agent runs, onboarding, worktrees and pull
requests, the front desk and its workers). Rolled out blue/green: a draining instance finishes its runs while the new
one takes the new work; `stop` is forwarded to the instance that owns the run."""
from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Request

from ..runner import openhands_available, is_god
from ..store import now
from ..tasks import cockpit_system_prompt, issue_body, local_prompt, short_title
from ..workspace import Workspace, WorkspaceError
from .common import AssignIn, ChatIn, MessageIn, PrIn, ResetIn, RunIn, RunOptions, TaskIn, auth, default_engine, forward, repo_or_400, run_or_404, silent
from .core import inbox_items

router = APIRouter()
OPENHANDS_UNAVAILABLE = "the OpenHands engine is not available: run scripts/setup-openhands.sh and set LLM_MODEL and LLM_API_KEY in .env"
CLAUDE_UNAVAILABLE = "claude CLI not found. Install Claude Code and log in (or set CLAUDE_CODE_OAUTH_TOKEN)."


async def _start_run(request: Request, repo: str, prompt: str, title: str | None, opts: RunOptions) -> dict:
    s = request.app.state
    ws: Workspace = s.ws
    repo = repo_or_400(ws, repo)
    engine = opts.engine or default_engine()
    if opts.permission_mode == "bypassPermissions" and not is_god(getattr(s.runner, "permissions", "guarded")):
        # also what stops the assistant or a worker from starting an unguarded run through devtolictl
        raise HTTPException(403, "bypassPermissions needs god mode (DEVTOLI_AGENT_PERMISSIONS=god); this cockpit is guarded")
    if engine == "openhands" and not openhands_available():  # before any worktree is cut
        raise HTTPException(503, OPENHANDS_UNAVAILABLE)
    if not ws.is_cloned(repo):
        raise HTTPException(404, f"{repo} is not onboarded yet; onboard it first")
    if getattr(s.runner, "draining", False):  # before any worktree or row exists: the gateway retries on the replacement
        from ..runner import RunnerDraining
        raise RunnerDraining("this instance is draining; retry through the gateway")
    title = short_title(title or prompt) or "run"
    fields: dict = dict(repo=repo, kind="agent", title=title, prompt=prompt, mode=opts.mode, model=opts.model, effort=opts.effort,
                        permission_mode=opts.permission_mode, max_turns=opts.max_turns, budget_usd=opts.budget_usd, engine=engine)
    if opts.mode == "worktree":
        try:
            path, branch = await ws.worktree_add(repo, title, silent)
        except WorkspaceError as e:
            raise HTTPException(502, str(e))
        fields.update(cwd=str(path), worktree=str(path), branch=branch)
    else:
        fields["cwd"] = str(ws.path_for(repo))
    fields["system_prompt"] = cockpit_system_prompt(repo, fields.get("branch"), opts.mode)
    run = s.store.insert_run(**fields)
    return await s.runner.launch(run)


# ---------- runs ----------
@router.post("/api/runs", dependencies=auth)
async def launch_run(body: RunIn, request: Request):
    return await _start_run(request, body.repo, body.prompt, body.title, body)


@router.post("/api/runs/{run_id}/stop", dependencies=auth)
async def stop_run(run_id: str, request: Request):
    s = request.app.state
    run = run_or_404(s.store, run_id)
    if await s.runner.stop(run_id):
        return {"stopped": True}
    owner = run.get("owner")
    if run["status"] in ("running", "queued") and owner and owner != s.runner.instance_url:
        return await forward(owner, "POST", f"/api/runs/{run_id}/stop")  # another instance executes it (a rollout in progress)
    return {"stopped": False}


@router.post("/api/runs/{run_id}/message", dependencies=auth)
async def message_run(run_id: str, body: MessageIn, request: Request):
    s = request.app.state
    run = run_or_404(s.store, run_id)
    if run["status"] in ("running", "queued"):
        raise HTTPException(409, "the run is still going; wait for it or stop it first")
    try:
        return await s.runner.follow_up(run_id, body.message)
    except ValueError as e:
        raise HTTPException(409, str(e))


@router.post("/api/runs/{run_id}/pr", dependencies=auth)
async def run_pr(run_id: str, body: PrIn, request: Request):
    s = request.app.state
    run = run_or_404(s.store, run_id)
    if run.get("mode") != "worktree" or not run.get("worktree"):
        raise HTTPException(400, "pull requests are opened from worktree runs")
    if run["status"] in ("running", "queued"):
        raise HTTPException(409, "the run is still going")
    title = (body.title or run.get("title") or "Agent change").strip()
    text = body.body or ((run.get("result") or {}).get("result") if isinstance(run.get("result"), dict) else "") or ""
    text = f"{text}\n\n_Implemented by Claude Code from the devtoli cockpit (run {run_id}). Review before merging._"
    try:
        await s.ws.commit_all(Path(run["cwd"]), f"{title} (devtoli run {run_id})")
        url = await s.ws.push_and_pr(Path(run["cwd"]), title, text)
    except WorkspaceError as e:
        raise HTTPException(502, str(e))
    s.store.update_run(run_id, pr_url=url)
    return {"url": url}


@router.delete("/api/runs/{run_id}", dependencies=auth)
async def delete_run(run_id: str, request: Request):
    s = request.app.state
    run = run_or_404(s.store, run_id)
    if run["status"] in ("running", "queued"):
        raise HTTPException(409, "stop the run first")
    removed = False
    if run.get("worktree"):
        try:
            await s.ws.worktree_remove(Path(run["worktree"]), branch=run.get("branch"))
        except WorkspaceError as e:
            raise HTTPException(502, str(e))
        s.store.update_run(run_id, worktree=None)
        for child in s.store.children(run_id):  # follow-ups share the worktree: their rows must not point at a gone directory
            if child.get("worktree") == run["worktree"]:
                s.store.update_run(child["id"], worktree=None)
        removed = True
    return {"ok": True, "removed": removed}


# ---------- onboarding ----------
@router.post("/api/repos/{owner}/{repo}/onboard", dependencies=auth)
async def onboard(owner: str, repo: str, request: Request):
    s = request.app.state
    full = repo_or_400(s.ws, f"{owner}/{repo}")
    run = s.store.insert_run(repo=full, kind="onboard", title=f"Onboard {full}", prompt="", mode="local")

    async def steps() -> AsyncIterator[tuple[str, dict]]:
        q: asyncio.Queue = asyncio.Queue()

        async def log(line: str) -> None:
            await q.put(("log", {"line": line}))

        async def work() -> None:
            err: BaseException | None = None
            try:
                await s.ws.bootstrap(full, log)
            except BaseException as e:  # noqa: BLE001 - reported through the run, health still recorded
                err = e
            try:
                h = await s.ws.health(full)
                await q.put(("health", h))
                if h.get("cloned", {}).get("ok"):
                    extra = {"onboarded_at": now()} if err is None else {}
                    s.store.upsert_repo(full, path=str(s.ws.path_for(full)), health=h, **extra)
            except BaseException as e:  # noqa: BLE001
                err = err or e
            await q.put(("__error__", err) if err else None)

        task = asyncio.create_task(work())
        try:
            while True:
                item = await q.get()
                if item is None:
                    break
                if item[0] == "__error__":
                    raise item[1]
                yield item
            await task
        finally:
            task.cancel()

    await s.runner.launch_steps(run, steps())
    return {"run_id": run["id"]}


# ---------- tasks ----------
@router.post("/api/tasks", dependencies=auth)
async def create_task(body: TaskIn, request: Request):
    s = request.app.state
    repo = repo_or_400(s.ws, body.repo)
    if body.route == "github":
        try:
            issue = await s.gh.create_issue(repo, body.title, issue_body(body.story, body.acceptance, body.out_of_scope, body.notes), ["story", "agent:spec"])
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e))
        return {"issue": issue}
    prompt = local_prompt(body.title, body.story, body.acceptance, body.out_of_scope, body.notes)
    return {"run": await _start_run(request, repo, prompt, body.title, body)}


# ---------- the front desk ----------
async def cockpit_brief(s) -> str:
    """A few lines about what is going on, prepended to every assistant message."""
    lines = []
    active = [r for r in s.store.runs(status=["running", "queued"], limit=20) if r.get("kind") != "chat"]
    for r in active:
        who = f"worker {r['agent_name']}" if r.get("kind") == "worker" else f"{r.get('kind')}/{r.get('mode')}"
        lines.append(f"- run {r['id']} {r['status']}: {r.get('title')} ({r['repo']}, {who})")
    if not active:
        lines.append("- no agent runs active")
    try:
        counts = Counter(i["kind"] for i in await inbox_items(s))
        lines.append("- needs you: " + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "nothing"))
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines)


@router.post("/api/chat/assign", dependencies=auth)
async def chat_assign(body: AssignIn, request: Request):
    """Hand a task to a named worker (used by the assistant through devtolictl, or directly)."""
    s = request.app.state
    if body.repo:
        repo_or_400(s.ws, body.repo)
    engine = body.engine or s.chat.engine
    if engine == "openhands" and not openhands_available():
        raise HTTPException(503, OPENHANDS_UNAVAILABLE)
    cwd = str(s.ws.path_for(body.repo)) if engine == "openhands" and body.repo and s.ws.is_cloned(body.repo) else None  # OpenHands workers work inside their repo
    run = await s.chat.assign(body.task, repo=body.repo, session_key=body.session_id, caller=body.caller, category=body.category,
                              engine=engine, cwd=cwd)
    return {"worker": run["agent_name"], "run_id": run["id"]}


@router.post("/api/chat/reset", dependencies=auth)
async def chat_reset(body: ResetIn, request: Request):
    return {"reset": request.app.state.chat.reset(body.session_id)}


@router.post("/api/chat", dependencies=auth)
async def chat(body: ChatIn, request: Request):
    """Non-blocking: the message becomes a chat run; stream it from /api/runs/{run_id}/events."""
    s = request.app.state
    if not s.chat.available():
        raise HTTPException(503, OPENHANDS_UNAVAILABLE if s.chat.engine == "openhands" else CLAUDE_UNAVAILABLE)
    run = await s.chat.ask(body.session_id, body.message, brief=await cockpit_brief(s))
    return {"run_id": run["id"], "status": run["status"], "parallel": bool(run.get("parent_id"))}
