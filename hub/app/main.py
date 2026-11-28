"""devtoli cockpit: API + dashboard. Repos and one-click onboarding, agent runs with live event streams, task
delegation into GitHub or a local worktree, the label pipeline across repos, approvals as labels, chat via claude -p.

One package, several processes: DEVTOLI_ROLE picks which routers this process serves (`all` = everything, the
single-process cockpit; `core`, `jobs`, `voice` = one service each behind app/gateway.py, started and rolled out by
app/supervisor.py). The routes live in app/routes/*."""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .claude_cli import ChatThreads
from .envfile import load_env
from .memory import FileMemory
from .routes import core, internal, jobs, voice
from .routes.common import host_allowed, role
from .runner import Runner, RunnerDraining
from .store import Store
from .voice import Voice, build_voice
from .workspace import Workspace
from .paths import database, setting_dir

STATIC = Path(__file__).parent / "static"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _static_version() -> str:
    """Content hash of the cockpit's files: the page links them under /s/<version>/ so browsers never serve a stale
    module after an update (relative imports between modules resolve under the same versioned path)."""
    h = hashlib.sha1()
    for f in sorted(STATIC.rglob("*")):
        if f.is_file():
            h.update(f.relative_to(STATIC).as_posix().encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:12]


STATIC_VERSION = _static_version()


def build_state() -> tuple:
    """Build the live or demo backends from the environment (and the repo's .env for native runs)."""
    load_env(os.environ.get("DEVTOLI_ENV_FILE") or REPO_ROOT / ".env")
    templates = Path(os.environ.get("DEVTOLI_TEMPLATES") or REPO_ROOT / "templates" / "repo")
    settings_file = templates / ".claude" / "settings.json"
    data_dir = setting_dir("DATA", "data")
    workspace_dir = setting_dir("WORKSPACE", "repos")
    max_parallel = int(os.environ.get("DEVTOLI_MAX_PARALLEL_RUNS") or 3)
    demo = os.environ.get("DEVTOLI_DEMO") == "1" or not os.environ.get("GITHUB_TOKEN")
    store = Store(database(data_dir))
    if demo:
        from .demo import DemoGitHub, DemoRunner, DemoWorkspace

        runner = DemoRunner(store)
        runner.scripts_dir = str(REPO_ROOT / "scripts")
        return DemoGitHub(), True, store, DemoWorkspace(workspace_dir), runner
    from .github import GitHub

    onboard_secrets = (os.environ.get("DEVTOLI_ONBOARD_SECRETS") or "1").strip().lower()  # 1 = private repos only, public = any repo, 0 = never
    ws = Workspace(workspace_dir, templates, set_secrets=onboard_secrets != "0", secrets_to_public=onboard_secrets == "public")
    runner = Runner(store, claude_bin=os.environ.get("CLAUDE_BIN", "claude"), max_parallel=max_parallel,
                    settings_file=str(settings_file) if settings_file.exists() else None, scripts_dir=REPO_ROOT / "scripts")
    return GitHub(), False, store, ws, runner


def _stream(gen) -> StreamingResponse:
    return StreamingResponse(gen, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@asynccontextmanager
async def lifespan(app: FastAPI):
    r = app.state.role = role()
    app.state.started = time.time()
    app.state.inflight = 0
    app.state.stream = _stream
    built = not hasattr(app.state, "gh")  # tests inject their own state
    if built:
        app.state.gh, app.state.demo, app.state.store, app.state.ws, app.state.runner = build_state()
        # local whisper.cpp + say when installed (the voice service); otherwise the page falls back to browser speech
        app.state.voice = build_voice() if r in ("all", "voice") else Voice(None, None)
    app.state.github_error = None
    if built or getattr(app.state, "chat", None) is None:
        repos: list = []
        if r in ("all", "jobs"):
            try:
                repos = await app.state.gh.repos()
            except Exception as e:  # noqa: BLE001 - GitHub down or rate limited must not keep the cockpit from starting
                app.state.github_error = str(e)
                print(f"WARNING: GitHub unavailable at startup ({e}); the cockpit starts with no repo list", flush=True)
        app.state.memory = getattr(app.state, "memory", None) or FileMemory(Path(app.state.store.path).parent / "memory")
        app.state.chat = ChatThreads(app.state.store, app.state.runner, repos=repos, memory=app.state.memory)
    tasks: list[asyncio.Task] = []
    if r in ("all", "jobs"):  # only a process that executes runs may declare in-flight runs dead, and only its own
        owner = app.state.runner.instance_url
        from .runner import kill_stray
        stray = app.state.store.active_runs(owner=owner) if owner else app.state.store.active_runs()
        if owner:
            stray += [r for r in app.state.store.active_runs() if not r.get("owner")]
        app.state.store.mark_interrupted(owner=owner) if owner else app.state.store.mark_interrupted()
        if kill_stray(stray):
            print(f"devtoli {r}: ended {len(stray)} stray run process(es) left by a previous process", flush=True)
        tasks.append(asyncio.create_task(app.state.chat.report_loop()))
    if r in ("all", "core"):  # housekeeping lives with the reads: old events, feed lines, reports and runs
        tasks.append(asyncio.create_task(core.prune_loop(app.state.store)))
        tasks.append(asyncio.create_task(core.health_loop(app.state)))
        app.state.update_ahead = 0
        tasks.append(asyncio.create_task(core.update_loop(app.state)))
    if app.state.github_error:  # GitHub was down at startup: keep trying in the background until the repo list is in
        tasks.append(asyncio.create_task(_github_retry(app)))
    print(f"devtoli {r} ready" + (f" as {app.state.runner.instance_url}" if app.state.runner.instance_url else ""), flush=True)
    yield
    for t in tasks:
        t.cancel()
    if r in ("all", "jobs"):
        n = await app.state.runner.shutdown()  # stop what is left properly; never let the loop cancel a spawn mid-way
        if n:
            print(f"devtoli {r}: stopped {n} run(s) on shutdown", flush=True)
    await app.state.gh.aclose()
    if built:
        await app.state.voice.close()
        app.state.store.close()


async def _github_retry(app: FastAPI, interval: float = 60) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            repos = await app.state.gh.repos(refresh=True)
        except Exception as e:  # noqa: BLE001
            app.state.github_error = str(e)
            continue
        app.state.github_error = None
        app.state.chat.repos = repos
        print(f"GitHub is back: {len(repos)} repo(s) in scope", flush=True)
        return


app = FastAPI(title="devtoli", lifespan=lifespan)


@app.middleware("http")
async def only_local_hosts(request: Request, call_next):
    if not host_allowed(request.headers.get("host", "")):
        return JSONResponse({"detail": f"Host {request.headers.get('host', '')!r} is not allowed; set DEVTOLI_ALLOWED_HOSTS"}, status_code=400)
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"  # revalidate on every load so an updated cockpit is never stale
    elif request.url.path.startswith("/s/") and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"  # versioned: cache forever
    return response


@app.exception_handler(RunnerDraining)
async def draining(request: Request, exc: RunnerDraining):
    return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "1"})


_ROLE = role()
app.include_router(internal.router)
if _ROLE in ("all", "core"):
    app.include_router(core.router)
if _ROLE in ("all", "jobs"):
    app.include_router(jobs.router)
if _ROLE in ("all", "voice"):
    app.include_router(voice.router)

app.mount(f"/s/{STATIC_VERSION}", StaticFiles(directory=STATIC), name="static-versioned")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def index():
    html = (STATIC / "index.html").read_text().replace("/static/", f"/s/{STATIC_VERSION}/")
    return Response(html, media_type="text/html")


# kept for callers that imported these from here
cockpit_brief = jobs.cockpit_brief
inbox_items = core.inbox_items
_compact = core.compact
