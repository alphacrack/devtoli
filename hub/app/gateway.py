"""The cockpit's front door: serves the dashboard files and proxies every API call to the service that owns it.

It never restarts for a change elsewhere: the static files are re-hashed when they change (a reload shows the new
cockpit), and the routing table comes from the supervisor's state file (re-read when it changes), so a blue/green
rollout of a service is a one-line change the gateway follows within a second. The listening socket is inherited from
the supervisor (`uvicorn --fd`), so even a rollout of the gateway itself keeps the port open.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from .routes.common import host_allowed
from .paths import setting_dir

STATIC = Path(__file__).parent / "static"
RUN_DIR = setting_dir("RUN_DIR", "run")
STATE_FILE = RUN_DIR / "state.json"
SERVICES = ("core", "jobs", "voice")
CONNECT_RETRY_DELAY = 0.5  # seconds between connection attempts while a rollout swaps instances
CONNECT_RETRIES = 3

# first match wins: (methods or None for any, path pattern, service)
ROUTES: list[tuple[set[str] | None, re.Pattern, str]] = [(m, re.compile(p), s) for m, p, s in [
    (None, r"^/api/voice(/|$)", "voice"),
    ({"POST"}, r"^/api/runs$", "jobs"),
    ({"POST"}, r"^/api/runs/[^/]+/(stop|message|pr)$", "jobs"),
    ({"DELETE"}, r"^/api/runs/[^/]+$", "jobs"),
    ({"POST"}, r"^/api/repos/[^/]+/[^/]+/onboard$", "jobs"),
    ({"POST"}, r"^/api/tasks$", "jobs"),
    (None, r"^/api/chat/(events|history)$", "core"),
    (None, r"^/api/chat(/|$)", "jobs"),
    (None, r"^/api(/|$)", "core"),
]]
HOP_REQ = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
           "host", "accept-encoding", "content-length"}
HOP_RESP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
            "content-encoding", "date", "server"}


def route_for(method: str, path: str) -> str:
    for methods, pattern, service in ROUTES:
        if pattern.search(path) and (methods is None or method.upper() in methods):
            return service
    return "core"


class Upstreams:
    """Where each service is right now: the supervisor's state file (checked at most twice a second), or
    DEVTOLI_UPSTREAM_<SERVICE>=http://127.0.0.1:port when there is no supervisor."""

    def __init__(self, state_file: Path = STATE_FILE) -> None:
        self.state_file = state_file
        self._checked = 0.0
        self._mtime: float | None = None
        self._urls: dict[str, str | None] = {}

    def refresh(self, force: bool = False) -> None:
        t = time.monotonic()
        if not force and t - self._checked < 0.5:
            return
        self._checked = t
        try:
            mtime = self.state_file.stat().st_mtime
        except OSError:
            mtime = None
        if mtime == self._mtime and not force:
            return
        self._mtime = mtime
        urls: dict[str, str | None] = {}
        if mtime is not None:
            try:
                state = json.loads(self.state_file.read_text())
                for name, svc in (state.get("services") or {}).items():
                    urls[name] = svc.get("active") or None
            except (OSError, ValueError):
                pass
        self._urls = urls

    def url(self, service: str) -> str | None:
        self.refresh()
        return self._urls.get(service) or os.environ.get(f"DEVTOLI_UPSTREAM_{service.upper()}") or None

    def all(self) -> dict[str, str | None]:
        self.refresh()
        return {s: self.url(s) for s in SERVICES}


class StaticVersion:
    """Content hash of the cockpit's files, recomputed when any of them changes (checked at most once a second)."""

    def __init__(self, root: Path = STATIC) -> None:
        self.root = root
        self._checked = 0.0
        self._key: tuple = ()
        self.version = ""

    def current(self) -> str:
        t = time.monotonic()
        if self.version and t - self._checked < 1.0:
            return self.version
        self._checked = t
        files = sorted(f for f in self.root.rglob("*") if f.is_file())
        key = tuple((f.relative_to(self.root).as_posix(), f.stat().st_mtime_ns, f.stat().st_size) for f in files)
        if key != self._key:
            h = hashlib.sha1()
            for f in files:
                h.update(f.relative_to(self.root).as_posix().encode())
                h.update(f.read_bytes())
            self._key, self.version = key, h.hexdigest()[:12]
        return self.version


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.upstreams = getattr(app.state, "upstreams", None) or Upstreams()
    app.state.static_version = StaticVersion()
    app.state.started = time.time()
    transport = getattr(app.state, "transport", None)  # tests hand in an ASGI or mock transport
    app.state.client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(10, read=None, pool=None),
                                         limits=httpx.Limits(max_connections=256, max_keepalive_connections=32))
    print(f"devtoli gateway ready as {os.environ.get('DEVTOLI_INSTANCE_ID') or 'gateway'}", flush=True)
    yield
    await app.state.client.aclose()


app = FastAPI(title="devtoli gateway", lifespan=lifespan)


@app.middleware("http")
async def only_local_hosts(request: Request, call_next):
    if not host_allowed(request.headers.get("host", "")):
        return JSONResponse({"detail": f"Host {request.headers.get('host', '')!r} is not allowed; set DEVTOLI_ALLOWED_HOSTS"}, status_code=400)
    return await call_next(request)


def _file(rel: str) -> Path | None:
    p = (STATIC / rel).resolve()
    return p if p.is_file() and STATIC.resolve() in p.parents else None


@app.get("/")
async def index(request: Request):
    ver = request.app.state.static_version.current()
    html = (STATIC / "index.html").read_text().replace("/static/", f"/s/{ver}/")
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/s/{ver}/{rel:path}")
async def versioned(ver: str, rel: str, request: Request):
    f = _file(rel)
    if f is None:
        return JSONResponse({"detail": "no such file"}, status_code=404)
    current = ver == request.app.state.static_version.current()
    return FileResponse(f, headers={"Cache-Control": "public, max-age=31536000, immutable" if current else "no-cache"})


@app.get("/static/{rel:path}")
async def plain(rel: str):
    f = _file(rel)
    if f is None:
        return JSONResponse({"detail": "no such file"}, status_code=404)
    return FileResponse(f, headers={"Cache-Control": "no-cache"})


@app.get("/api/gateway")
async def gateway_status(request: Request):
    s = request.app.state
    return {"ok": True, "instance": os.environ.get("DEVTOLI_INSTANCE_ID") or "gateway", "generation": os.environ.get("DEVTOLI_GENERATION"),
            "pid": os.getpid(), "uptime": round(time.time() - s.started, 1), "static_version": s.static_version.current(),
            "services": s.upstreams.all(), "state_file": str(s.upstreams.state_file)}


def _not_running(service: str) -> JSONResponse:
    return JSONResponse({"detail": f"the {service} service is not running (scripts/devtoli status)"}, status_code=503, headers={"Retry-After": "2"})


def _no_answer(service: str, e: Exception) -> JSONResponse:
    return JSONResponse({"detail": f"the {service} service did not answer: {type(e).__name__}: {e}"}, status_code=502, headers={"Retry-After": "2"})


async def _relay(upstream: httpx.Response, service: str):
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout) as e:  # the instance was retired mid-stream; the client reconnects
        print(f"devtoli gateway: {service} stream cut: {type(e).__name__}", flush=True)


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def proxy(path: str, request: Request):
    s = request.app.state
    service = route_for(request.method, "/" + path)
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_REQ}
    headers["x-forwarded-for"] = request.client.host if request.client else "127.0.0.1"
    body = await request.body()
    base = s.upstreams.url(service)
    for attempt in range(CONNECT_RETRIES + 1):
        # a rollout (or crash-restart) gap: the instance is not listed yet or refuses connections; nothing was sent, so
        # even a POST can be retried against whichever instance is active once the supervisor has written it down
        if not base:
            if attempt == CONNECT_RETRIES:
                return _not_running(service)
            await asyncio.sleep(CONNECT_RETRY_DELAY)
            s.upstreams.refresh(force=True)
            base = s.upstreams.url(service)
            continue
        url = base.rstrip("/") + "/" + path + (f"?{request.url.query}" if request.url.query else "")
        headers["host"] = urlsplit(base).netloc
        try:
            upstream = await s.client.send(s.client.build_request(request.method, url, headers=headers, content=body), stream=True)
            break
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            if attempt == CONNECT_RETRIES:
                return _no_answer(service, e)
            await asyncio.sleep(CONNECT_RETRY_DELAY)
            s.upstreams.refresh(force=True)
            base = s.upstreams.url(service)
        except httpx.HTTPError as e:
            return _no_answer(service, e)
    out = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP_RESP}
    out["x-devtoli-service"] = service
    return StreamingResponse(_relay(upstream, service), status_code=upstream.status_code, headers=out, background=BackgroundTask(upstream.aclose))
