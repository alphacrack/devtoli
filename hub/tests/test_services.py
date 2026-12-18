"""The cockpit as services: state in the store instead of a process, event streams from any instance, the gateway's
routing and live static version, and the supervisor's blue/green rollouts with a stand-in service."""
import asyncio
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.claude_cli import ChatThreads
from app.memory import FileMemory
from app.runner import Runner, RunnerDraining
from app.store import Store

HERE = Path(__file__).parent
H = {"X-Devtoli-Token": "t0k"}


# ---------- store: what survives a rollout ----------
def test_store_threads_reports_feed_and_owned_interrupts(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    mine = s.insert_run(repo="me/app", kind="agent", status="running", owner="http://127.0.0.1:1")
    theirs = s.insert_run(repo="me/app", kind="agent", status="running", owner="http://127.0.0.1:2")
    nobody = s.insert_run(repo="me/app", kind="agent", status="running")
    assert s.mark_interrupted(owner="http://127.0.0.1:9", include_unowned=False) == 0
    assert s.mark_interrupted(owner="http://127.0.0.1:1") == 2  # mine + the unowned one
    assert s.run(mine["id"])["status"] == "interrupted" and s.run(nobody["id"])["status"] == "interrupted"
    assert s.run(theirs["id"])["status"] == "running" and [r["id"] for r in s.active_runs()] == [theirs["id"]]
    s.set_thread("dash", mine["id"]); s.set_thread("dash", theirs["id"])
    assert s.thread("dash") == theirs["id"] and s.threads() == {"dash": theirs["id"]}
    s.add_report("dash", mine["id"], "first"); s.add_report("dash", theirs["id"], "second"); s.add_report("other", mine["id"], "x")
    assert [r["text"] for r in s.pending_reports("dash")] == ["first", "second"]
    assert s.take_report("dash")["text"] == "first" and [r["text"] for r in s.pending_reports()] == ["second", "x"]
    assert s.clear_thread("dash") and s.thread("dash") is None and s.pending_reports("dash") == []  # a reset drops its reports
    assert s.publish("delegated", {"worker": "Maya"}) == 1 and s.publish("assistant_message", {"text": "hi"}) == 2
    assert s.feed_last() == 2 and [e["type"] for e in s.feed(0)] == ["delegated", "assistant_message"]
    assert s.feed(1)[0]["text"] == "hi" and [e["seq"] for e in s.feed_tail(1)] == [2]


# ---------- runner: ownership and draining ----------
@pytest.fixture
def fake_claude(tmp_path):
    script = tmp_path / "claude"
    script.write_text("#!/usr/bin/env python3\nimport json, os, sys, time\nsys.stdin.read()\n"
                      "time.sleep(float(os.environ.get('FAKE_CLAUDE_SLEEP', '0')))\n"
                      "print(json.dumps({'type':'system','subtype':'init','session_id':'s'}), flush=True)\n"
                      "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'ok','session_id':'s','total_cost_usd':0.01,'num_turns':1}), flush=True)\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


async def test_runner_records_owner_and_refuses_work_while_draining(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "0.6")
    store = Store(tmp_path / "db.sqlite")
    r = Runner(store, claude_bin=str(fake_claude), instance_url="http://127.0.0.1:4242")
    run = await r.launch(store.insert_run(repo="me/app", kind="agent", prompt="x", cwd=str(tmp_path)))
    assert run["owner"] == "http://127.0.0.1:4242" and r.has(run["id"]) and r.active() == 1
    assert r.drain() == 1 and r.draining
    with pytest.raises(RunnerDraining):
        await r.launch(store.insert_run(repo="me/app", kind="agent", prompt="y", cwd=str(tmp_path)))
    await r.wait(run["id"])
    assert store.run(run["id"])["status"] == "done" and r.active() == 0 and not r.has(run["id"])


async def test_report_left_by_a_draining_instance_is_delivered_by_the_next_one(fake_claude, tmp_path, monkeypatch):
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP", raising=False)
    store = Store(tmp_path / "db.sqlite")
    mem = FileMemory(tmp_path / "memory")
    blue = ChatThreads(store, Runner(store, claude_bin=str(fake_claude), instance_url="http://127.0.0.1:1"), repos=["me/app"], workdir=tmp_path / "wd", memory=mem)
    first = await blue.ask("dash", "hello")
    await blue.runner.wait(first["id"])
    assert store.thread("dash") == first["id"] and store.run(first["id"])["session_key"] == "dash"
    worker = await blue.assign("review PR 7", repo="me/app", caller=first["id"], category="review")
    blue.runner.drain()                      # the supervisor is replacing blue while Maya is still working
    await blue.runner.wait(worker["id"])
    await asyncio.sleep(0.05)                # on_run_finished ran: the report is in the store, not relayed by blue
    assert [r["run_id"] for r in store.pending_reports("dash")] == [worker["id"]]
    assert [e["type"] for e in store.feed(0)] == ["delegated", "assistant_message", "worker_done"] or "worker_done" in [e["type"] for e in store.feed(0)]
    assert blue.runner.active() == 0
    green = ChatThreads(store, Runner(store, claude_bin=str(fake_claude), instance_url="http://127.0.0.1:2"), repos=["me/app"], workdir=tmp_path / "wd", memory=mem)
    loop = asyncio.create_task(green.report_loop(0.05))
    try:
        for _ in range(100):
            await asyncio.sleep(0.05)
            if not store.pending_reports("dash") and store.thread("dash") != first["id"] and not green.busy("dash"):
                break
        relay = store.run(store.thread("dash"))
        assert relay["report_of"] == worker["id"] and relay["owner"] == "http://127.0.0.1:2" and "[Worker report]" in relay["prompt"]
        assert relay["resume_session"] == "s"  # the same conversation continues on the new instance
    finally:
        loop.cancel()


# ---------- the api: streams any instance can serve ----------
@pytest.fixture
def api(monkeypatch, tmp_path):
    from app import main
    from app.demo import DemoGitHub, DemoRunner, DemoWorkspace
    from app.voice import Voice
    monkeypatch.setenv("DEVTOLI_TOKEN", "t0k")
    monkeypatch.setenv("DEVTOLI_ALLOWED_HOSTS", "testserver")
    store = Store(tmp_path / "db.sqlite")
    main.app.state.gh = DemoGitHub()
    main.app.state.demo = True
    main.app.state.store = store
    main.app.state.ws = DemoWorkspace(root=tmp_path / "repos", delay=0)
    main.app.state.runner = DemoRunner(store, delay=0)
    main.app.state.memory = FileMemory(tmp_path / "memory")
    main.app.state.chat = ChatThreads(store, main.app.state.runner, repos=["me/app"], workdir=tmp_path / "wd", memory=main.app.state.memory)
    main.app.state.voice = Voice(None, None)
    with TestClient(main.app) as c:
        c.store = store
        yield c
    for k in ("gh", "demo", "chat", "store", "ws", "runner", "voice", "memory"):
        delattr(main.app.state, k)


def _sse(client, path):
    out, cur = [], {}
    with client.stream("GET", path, headers=H) as r:
        assert r.status_code == 200
        for raw in r.iter_lines():
            line = raw.rstrip("\r\n")
            if line.startswith("event:"):
                cur["event"] = line[6:].strip()
            elif line.startswith("data:"):
                cur["data"] = json.loads(line[5:].strip())
            elif line == "" and cur:
                out.append(cur)
                if cur.get("event") == "done":
                    break
                cur = {}
    return out


def test_events_of_a_run_executed_elsewhere_are_followed_in_the_store(api):
    store = api.store
    run = store.insert_run(repo="me/app", kind="agent", status="running", owner="http://127.0.0.1:7")  # another jobs instance owns it
    store.append_event(run["id"], "system", {"subtype": "init"})

    def elsewhere():
        time.sleep(0.3)
        store.append_event(run["id"], "assistant", {"blocks": [{"type": "text", "text": "working"}]})
        time.sleep(0.3)
        # the runner's order: the result event is written before the run is marked done, so a follower that sees
        # "done" has every event (the other order raced: the follower could end between the two writes)
        store.append_event(run["id"], "result", {"subtype": "success"})
        store.update_run(run["id"], status="done", cost_usd=0.5, ended_at="now")

    threading.Thread(target=elsewhere).start()
    events = _sse(api, f"/api/runs/{run['id']}/events")
    assert [e["event"] for e in events] == ["system", "assistant", "result", "done"]
    assert events[-1]["data"]["status"] == "done" and events[-1]["data"]["cost_usd"] == 0.5
    tok = {"X-Devtoli-Token": os.environ.get("DEVTOLI_TOKEN", "")}
    assert api.get("/internal/status", headers=tok).json()["role"] == "all" and api.get("/internal/status", headers=tok).json()["active"] == 0


def test_chat_feed_streams_what_other_instances_publish(api):
    store = api.store
    store.publish("assistant_message", {"text": "earlier"})
    threading.Timer(0.3, lambda: store.publish("delegated", {"worker": "Leo", "task": "x"})).start()
    out, cur = [], {}
    with api.stream("GET", "/api/chat/events?replay=1", headers=H) as r:
        for raw in r.iter_lines():
            line = raw.rstrip("\r\n")
            if line.startswith("event:"):
                cur["event"] = line[6:].strip()
            elif line.startswith("data:"):
                cur["data"] = json.loads(line[5:].strip())
            elif line == "" and cur:
                out.append(cur); cur = {}
                if len(out) == 2:
                    break
    assert out[0]["event"] == "assistant_message" and out[0]["data"]["text"] == "earlier"
    assert out[1]["event"] == "delegated" and out[1]["data"]["worker"] == "Leo" and out[1]["data"]["seq"] == 2


def test_drain_route_and_stop_forwarding(api, monkeypatch):
    s = api.app.state
    run = s.store.insert_run(repo="me/app", kind="agent", status="running", owner="http://127.0.0.1:1")
    calls = []

    async def fake_forward(base, method, path, body=None):
        calls.append((base, method, path))
        return {"stopped": True}

    monkeypatch.setattr("app.routes.jobs.forward", fake_forward)
    assert api.post(f"/api/runs/{run['id']}/stop", headers=H).json() == {"stopped": True}
    assert calls == [("http://127.0.0.1:1", "POST", f"/api/runs/{run['id']}/stop")]
    st = api.post("/internal/drain", headers=H).json()
    assert st["draining"] is True
    r = api.post("/api/runs", json={"repo": "acme/iac-scanner", "prompt": "x", "mode": "local"}, headers=H)
    assert r.status_code == 503 and "draining" in r.json()["detail"] and r.headers["retry-after"] == "1"
    s.runner.draining = False


# ---------- the gateway ----------
def test_gateway_routing_table():
    from app.gateway import route_for
    assert route_for("GET", "/api/repos") == "core" and route_for("POST", "/api/runs") == "jobs" and route_for("GET", "/api/runs") == "core"
    assert route_for("GET", "/api/runs/abc/events") == "core" and route_for("POST", "/api/runs/abc/stop") == "jobs"
    assert route_for("DELETE", "/api/runs/abc") == "jobs" and route_for("GET", "/api/runs/abc") == "core"
    assert route_for("POST", "/api/repos/me/app/onboard") == "jobs" and route_for("POST", "/api/repos/me/app/health") == "core"
    assert route_for("POST", "/api/chat") == "jobs" and route_for("GET", "/api/chat/events") == "core" and route_for("POST", "/api/chat/assign") == "jobs"
    assert route_for("POST", "/api/voice/transcribe") == "voice" and route_for("POST", "/api/tasks") == "jobs" and route_for("GET", "/api/memory") == "core"
    assert route_for("GET", "/api/chat/history") == "core" and route_for("POST", "/api/chat") == "jobs"


def test_static_version_follows_file_changes(tmp_path):
    from app.gateway import StaticVersion
    (tmp_path / "a.js").write_text("1")
    sv = StaticVersion(tmp_path)
    v1 = sv.current()
    sv._checked = 0
    assert sv.current() == v1
    time.sleep(0.01)
    (tmp_path / "a.js").write_text("22")
    sv._checked = 0  # past the one-second check interval
    v2 = sv.current()
    assert v2 != v1 and len(v2) == 12
    assert StaticVersion(tmp_path).current() == v2  # content hash: the same files give the same version in a new process


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    from app import gateway as gw
    monkeypatch.setenv("DEVTOLI_ALLOWED_HOSTS", "testserver")
    upstream = FastAPI()
    seen = []

    @upstream.get("/api/ping")
    async def ping(request: Request):
        seen.append(("GET", dict(request.headers)))
        return {"pong": True, "service": os.environ.get("X", "core")}

    @upstream.post("/api/runs")
    async def runs(request: Request):
        body = await request.json()
        seen.append(("POST", body))
        return {"id": "r1", "prompt": body["prompt"]}

    @upstream.get("/api/runs/r1/events")
    async def events():
        from fastapi.responses import StreamingResponse

        async def gen():
            yield "id: 1\nevent: a\ndata: {}\n\n"
            yield "event: done\ndata: {}\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    state = tmp_path / "state.json"
    state.write_text(json.dumps({"services": {"core": {"active": "http://core"}, "jobs": {"active": "http://jobs"}}}))
    gw.app.state.upstreams = gw.Upstreams(state)
    gw.app.state.transport = httpx.ASGITransport(app=upstream)
    with TestClient(gw.app) as c:
        c.seen, c.state = seen, state
        yield c
    del gw.app.state.upstreams, gw.app.state.transport


def test_gateway_proxies_by_route_streams_and_serves_the_cockpit(gateway):
    r = gateway.get("/api/ping?x=1", headers={"X-Devtoli-Token": "t"})
    assert r.status_code == 200 and r.json()["pong"] is True and r.headers["x-devtoli-service"] == "core"
    assert gateway.seen[-1][1]["host"] == "core" and gateway.seen[-1][1]["x-devtoli-token"] == "t"
    r = gateway.post("/api/runs", json={"prompt": "hi"})
    assert r.json() == {"id": "r1", "prompt": "hi"} and r.headers["x-devtoli-service"] == "jobs"
    with gateway.stream("GET", "/api/runs/r1/events") as s:
        assert s.headers["content-type"].startswith("text/event-stream") and s.headers["x-devtoli-service"] == "core"
        assert "event: done" in "".join(s.iter_text())
    r = gateway.post("/api/voice/speak", json={"text": "x"})
    assert r.status_code == 503 and "voice service is not running" in r.json()["detail"]
    time.sleep(0.6)
    gateway.state.write_text(json.dumps({"services": {"core": {"active": None}}}))  # the supervisor took core away
    assert gateway.get("/api/ping").status_code == 503
    html = gateway.get("/")
    ver = gateway.get("/api/gateway").json()["static_version"]
    assert html.status_code == 200 and f"/s/{ver}/app.js" in html.text and html.headers["cache-control"] == "no-cache"
    f = gateway.get(f"/s/{ver}/api.js")
    assert f.status_code == 200 and "immutable" in f.headers["cache-control"]
    assert "no-cache" in gateway.get("/s/oldversion/api.js").headers["cache-control"]  # a stale tab still gets the file
    assert gateway.get("/static/..%2Fmain.py").status_code == 404 and gateway.get("/static/nope.js").status_code == 404  # no path escape
    assert gateway.get("/api/gateway", headers={"host": "evil.example"}).status_code == 400


class GenStream(httpx.AsyncByteStream):
    """A response body read lazily from an async generator (httpx.ASGITransport buffers the whole body up front)."""

    def __init__(self, gen):
        self.gen = gen

    def __aiter__(self):
        return self.gen

    async def aclose(self):
        await self.gen.aclose()


class RollingUpstream(httpx.AsyncBaseTransport):
    """A service mid-rollout: refuses the first `fail` connections, then serves `app`; a path in `streams` is answered
    chunk by chunk from its generator, so one that raises is a stream cut by a retired instance."""

    def __init__(self, app, fail=0, streams=None):
        self.inner, self.fail, self.streams, self.attempts = httpx.ASGITransport(app=app), fail, streams or {}, 0

    async def handle_async_request(self, request):
        self.attempts += 1
        if self.attempts <= self.fail:
            raise httpx.ConnectError("boom", request=request)
        if gen := self.streams.get(request.url.path):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=GenStream(gen()), request=request)
        return await self.inner.handle_async_request(request)


@pytest.fixture
def rolling_gateway(tmp_path, monkeypatch):
    from app import gateway as gw
    monkeypatch.setenv("DEVTOLI_ALLOWED_HOSTS", "testserver")
    monkeypatch.setattr(gw, "CONNECT_RETRY_DELAY", 0.01)
    upstream = FastAPI()
    posts = []

    @upstream.get("/api/ping")
    async def ping():
        return {"pong": True}

    @upstream.post("/api/chat")
    async def chat(request: Request):
        posts.append(await request.json())
        return {"ok": True}

    async def cut():
        yield b"id: 1\nevent: a\ndata: {}\n\n"
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    state = tmp_path / "state.json"
    state.write_text(json.dumps({"services": {"core": {"active": "http://core"}, "jobs": {"active": "http://jobs"}}}))
    gw.app.state.upstreams = gw.Upstreams(state)
    gw.app.state.transport = RollingUpstream(upstream, streams={"/api/chat/events": cut})
    with TestClient(gw.app) as c:
        c.transport, c.posts, c.state = gw.app.state.transport, posts, state
        yield c
    del gw.app.state.upstreams, gw.app.state.transport


def test_gateway_retries_a_rollout_gap_and_ends_a_cut_stream_quietly(rolling_gateway):
    c, t = rolling_gateway, rolling_gateway.transport
    t.fail = 2
    r = c.get("/api/ping")
    assert r.status_code == 200 and r.json() == {"pong": True} and t.attempts == 3  # two refused connections, then served
    t.attempts, t.fail = 0, 3
    r = c.post("/api/chat", json={"text": "hi"})
    assert r.status_code == 200 and r.json() == {"ok": True} and t.attempts == 4
    assert c.posts == [{"text": "hi"}]  # the body went up exactly once: nothing was sent on the refused attempts
    t.attempts, t.fail = 0, 10 ** 6
    r = c.get("/api/ping")
    assert r.status_code == 502 and "ConnectError: boom" in r.json()["detail"] and r.headers["retry-after"] == "2" and t.attempts == 4
    t.attempts, t.fail = 0, 0
    with c.stream("GET", "/api/chat/events") as s:
        assert s.status_code == 200 and s.headers["x-devtoli-service"] == "core"
        assert "".join(s.iter_text()) == "id: 1\nevent: a\ndata: {}\n\n"  # the cut stream ends after what arrived, no 500
    assert t.attempts == 1
    t.attempts, t.fail = 0, 10 ** 6
    c.state.write_text(json.dumps({"services": {"core": {"active": None}}}))  # the instance went away between attempts
    c.app.state.upstreams._checked = time.monotonic()  # the throttled refresh still serves the old URL for the first attempt
    r = c.get("/api/ping")
    assert r.status_code == 503 and "core service is not running" in r.json()["detail"] and t.attempts == 1  # one refusal, then it waited for a new instance that never came


# ---------- the supervisor ----------
def test_supervisor_rolls_out_blue_green_and_drains(tmp_path):
    from app.supervisor import Supervisor, ctl_socket, free_port, render_status
    fake = str(HERE / "fake_service.py")
    services = {
        "jobs": {"argv": [sys.executable, fake, "--port", "{port}"], "role": "jobs", "drain": True},
        "voice": {"argv": [sys.executable, fake, "--port", "{port}"], "role": "voice", "drain": True},
        "gateway": {"argv": [sys.executable, fake, "--fd", "{fd}"], "socket": True},
    }
    port = free_port()
    sup = Supervisor(port=port, run_dir=tmp_path / "run", services=services, env={**os.environ, "DEVTOLI_DATA": str(tmp_path / "data")}, ready_timeout=20)
    sup.bind()
    sup.running = True
    try:
        for s in services:
            assert sup.rollout(s)["ok"], sup.status()
        state = json.loads(sup.state_file.read_text())
        jobs1 = state["services"]["jobs"]["active"]
        assert jobs1.startswith("http://127.0.0.1:") and state["services"]["gateway"]["active_id"] == "gateway-1"
        assert httpx.get(f"http://127.0.0.1:{port}/api/gateway").json()["instance"] == "gateway-1"  # the shared socket answers
        v1 = sup.active["voice"]
        voice_port = httpx.get(f"{v1.url}/internal/status").json()["whisper_port"]
        assert voice_port and voice_port != str(port)
        old = sup.active["jobs"]
        out = sup.rollout("jobs", wait=True)  # blue/green: the new one is active first, the old one drains, then stops
        assert out["ok"] and out["retiring"] == ["jobs-1"] and sup.active["jobs"].id == "jobs-2"
        assert json.loads(sup.state_file.read_text())["services"]["jobs"]["active"] != jobs1
        assert not old.alive() and [i.id for i in sup.instances["jobs"]] == ["jobs-2"]
        assert any("retiring jobs-1" in e["msg"] for e in sup.events) and any("stopped jobs-1" in e["msg"] for e in sup.events)
        g1 = sup.active["gateway"]
        assert sup.rollout("gateway", wait=True)["ok"] and not g1.alive()
        assert httpx.get(f"http://127.0.0.1:{port}/api/gateway").json()["instance"] == "gateway-2"  # the port never closed
        st = sup.status()
        assert st["services"]["jobs"]["active_id"] == "jobs-2" and "jobs-2" in render_status(st)
        assert ctl_socket(Path("/tmp/x")) == Path("/tmp/x/ctl.sock")
        # a crashed active instance is restarted
        crash = sup.active["voice"]
        os.kill(crash.proc.pid, 9)
        time.sleep(0.3)
        sup.reap()
        deadline = time.time() + 20
        while time.time() < deadline and (sup.active["voice"] is None or sup.active["voice"] is crash):
            time.sleep(0.2)
        assert sup.active["voice"] is not None and sup.active["voice"].id == "voice-2"
    finally:
        sup.shutdown()
    assert not sup.state_file.exists() and all(not i.alive() for lst in sup.instances.values() for i in lst)


# ---------- shutting down must not start new work ----------
async def test_loop_cancellation_skips_finish_hooks_but_an_operator_stop_runs_them(fake_claude, tmp_path, monkeypatch):
    """A worker whose task is cancelled because the process is going away must not trigger the report relay (which
    would spawn a new claude inside a dying event loop: on Linux the loop then waits forever for the child)."""
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "5")
    store = Store(tmp_path / "db.sqlite")
    r = Runner(store, claude_bin=str(fake_claude))
    seen = []

    async def hook(run):
        seen.append((run["id"], run["status"]))

    r.on_finish(hook)
    cancelled = await r.launch(store.insert_run(repo="me/app", kind="worker", prompt="x", cwd=str(tmp_path)))
    await asyncio.sleep(0.3)
    r._tasks[cancelled["id"]].cancel()           # what pytest-asyncio / uvicorn do at shutdown
    await r.wait(cancelled["id"])
    stopped = await r.launch(store.insert_run(repo="me/app", kind="worker", prompt="y", cwd=str(tmp_path)))
    await asyncio.sleep(0.3)
    assert await r.stop(stopped["id"])           # an operator pressed Stop: the front desk should hear about it
    await r.wait(stopped["id"])
    await asyncio.sleep(0.05)
    assert store.run(cancelled["id"])["status"] == "stopped" and store.run(stopped["id"])["status"] == "stopped"
    assert seen == [(stopped["id"], "stopped")]


async def test_shutdown_stops_running_and_queued_runs_and_takes_nothing_new(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "5")
    store = Store(tmp_path / "db.sqlite")
    r = Runner(store, claude_bin=str(fake_claude), max_parallel=1)
    seen = []
    r.on_finish(lambda run: _record(seen, run))
    running = await r.launch(store.insert_run(repo="me/app", kind="agent", prompt="x", cwd=str(tmp_path)))
    queued = await r.launch(store.insert_run(repo="me/app", kind="agent", prompt="y", cwd=str(tmp_path)))
    spawning = await r.launch(store.insert_run(repo="me/app", kind="agent", prompt="z", cwd=str(tmp_path)))
    await asyncio.sleep(0.3)
    t0 = time.monotonic()
    assert await r.shutdown(timeout=10) == 3
    assert time.monotonic() - t0 < 8 and r.draining and r.active() == 0
    assert {store.run(x["id"])["status"] for x in (running, queued, spawning)} == {"stopped"}
    await asyncio.sleep(0.05)
    assert sorted(x[0] for x in seen) == sorted([running["id"], queued["id"], spawning["id"]])  # an operator-style stop: reported
    with pytest.raises(RunnerDraining):
        await r.launch(store.insert_run(repo="me/app", kind="agent", prompt="late", cwd=str(tmp_path)))


async def _record(seen, run):
    seen.append((run["id"], run["status"]))


def test_supervisor_state_writes_are_safe_from_threads_and_stale_actives_are_retired(tmp_path):
    from app.supervisor import Supervisor, free_port
    fake = str(HERE / "fake_service.py")
    services = {"jobs": {"argv": [sys.executable, fake, "--port", "{port}"], "role": "jobs", "drain": True}}
    sup = Supervisor(port=free_port(), run_dir=tmp_path / "run", services=services, env={**os.environ, "DEVTOLI_DATA": str(tmp_path / "data")}, ready_timeout=20)
    sup.bind()
    sup.running = True
    try:
        assert sup.rollout("jobs")["ok"]
        errors = []

        def hammer():
            try:
                for _ in range(40):
                    sup.write_state()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=hammer) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errors and json.loads(sup.state_file.read_text())["services"]["jobs"]["active_id"] == "jobs-1"
        assert not list((tmp_path / "run").glob("state.*.tmp"))
        # an instance a failed rollout left "active" next to the real one is retired by the reaper
        stale = sup.spawn("jobs")
        assert sup.wait_ready(stale)
        stale.state = "active"
        sup.reap()
        deadline = time.time() + 20
        while time.time() < deadline and stale in sup.instances["jobs"]:
            time.sleep(0.2)
        assert stale not in sup.instances["jobs"] and not stale.alive() and sup.active["jobs"].id == "jobs-1"
        assert any("left behind" in e["msg"] for e in sup.events)
        # a new supervisor adopts the running cockpit from state.json and the inherited socket (what `reload` does in place)
        sup.write_state()
        state = json.loads(sup.state_file.read_text())
        assert state["supervisor"]["listen_fd"] == sup.sock.fileno()
        twin = Supervisor(port=sup.port, run_dir=tmp_path / "run", services=services, env=sup.env, ready_timeout=20)
        assert twin.adopt(state, os.dup(sup.sock.fileno())) == 1
        assert twin.active["jobs"].id == "jobs-1" and twin.active["jobs"].proc.poll() is None and twin.probe(twin.active["jobs"])["ok"]
        assert twin.rollout("jobs", wait=True)["ok"] and twin.active["jobs"].id == "jobs-3" and sup.active["jobs"].proc.poll() is not None
        twin.running = True
        twin.shutdown()
        assert all(not i.alive() for i in twin.instances["jobs"])
    finally:
        sup.running = True
        sup.shutdown()


def test_update_checkout_fast_forwards_only_when_clean(tmp_path):
    import subprocess
    from app.supervisor import update_checkout
    origin, work = tmp_path / "origin", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    (origin / "a").write_text("1"); subprocess.run(["git", "-C", str(origin), "add", "a"], check=True)
    subprocess.run(["git", "-C", str(origin), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "one"], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    (origin / "a").write_text("2"); subprocess.run(["git", "-C", str(origin), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-am", "two"], check=True)
    logs = []
    assert update_checkout(work, log=logs.append) == {"ahead": 1, "updated": True} and "fast-forwarded 1" in logs[-1]
    assert update_checkout(work, log=logs.append)["ahead"] == 0
    (origin / "a").write_text("3"); subprocess.run(["git", "-C", str(origin), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-am", "three"], check=True)
    (work / "a").write_text("local change")
    out = update_checkout(work, log=logs.append)
    assert out["dirty"] and not out["updated"] and (work / "a").read_text() == "local change"  # never over local changes


def test_supervisor_shutdown_finishes_before_serve_returns_and_adoption_resumes_retirements(tmp_path):
    """`down` must not let the process exit with services still up, and a rollout interrupted by `reload` is finished
    by the supervisor that adopts the cockpit."""
    from app.supervisor import Supervisor, free_port
    fake = str(HERE / "fake_service.py")
    services = {"jobs": {"argv": [sys.executable, fake, "--port", "{port}"], "role": "jobs", "drain": True}}
    env = {**os.environ, "DEVTOLI_DATA": str(tmp_path / "data"), "FAKE_ACTIVE": "0"}
    sup = Supervisor(port=free_port(), run_dir=tmp_path / "run", services=services, env=env, ready_timeout=20)
    sup.bind()
    sup.running = True
    try:
        assert sup.rollout("jobs")["ok"]
        leftover = sup.spawn("jobs")                 # a second instance, as if a rollout was retiring the first one
        assert sup.wait_ready(leftover)
        leftover.state = "retiring"
        sup.write_state()
        twin = Supervisor(port=sup.port, run_dir=tmp_path / "run", services=services, env=env, ready_timeout=20)
        assert twin.adopt(json.loads(sup.state_file.read_text()), os.dup(sup.sock.fileno())) == 2
        twin.running = True
        assert twin.resume_retirements() == 1
        deadline = time.time() + 20
        while time.time() < deadline and len(twin.instances["jobs"]) > 1:
            time.sleep(0.2)
        assert [i.id for i in twin.instances["jobs"]] == ["jobs-1"] and leftover.proc.poll() is not None
        # shutdown runs on its own thread (as the `down` command does); `stopped` is what serve() waits for
        assert not twin.stopped.is_set()
        t = threading.Thread(target=twin.shutdown, daemon=True)
        t.start()
        assert twin.stopped.wait(20) and not twin.state_file.exists()
        assert sup.active["jobs"].proc.poll() is not None
    finally:
        sup.running = True
        sup.shutdown()


def test_a_long_run_dir_gets_its_control_socket_in_a_private_directory(tmp_path, monkeypatch):
    """Unix socket paths are short, so a deep run dir cannot hold the socket. The fallback is a directory only this user
    can enter, never a guessable name directly in a shared /tmp that someone else could have taken first."""
    import stat
    import tempfile
    from app.supervisor import ctl_socket, own_dir
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sock = ctl_socket(Path("/very/long" * 20))
    assert sock.parent == tmp_path / f"devtoli-{os.getuid()}" and sock.suffix == ".sock" and len(sock.name) == 15
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700
    assert ctl_socket(Path("/very/long" * 20)) == sock                      # stable: the CLI finds the supervisor's socket
    os.chmod(sock.parent, 0o755)
    assert stat.S_IMODE(own_dir(sock.parent).stat().st_mode) == 0o700       # loosened by hand: tightened again
    link = tmp_path / "taken"
    link.symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere").mkdir()
    with pytest.raises(RuntimeError, match="not a directory of this user"):
        own_dir(link)                                                       # a link someone planted is never followed
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "elsewhere"))
    assert ctl_socket(Path("/very/long" * 20)).parent == tmp_path / "elsewhere" / f"devtoli-{os.getuid()}"


def test_the_launch_agent_keeps_the_path_that_finds_claude_and_gh():
    from app.supervisor import launchd_plist
    text = launchd_plist(8080, shell_rc="~/.zshrc", path="/opt/homebrew/bin:/usr/bin:/bin")
    assert "<key>PATH</key><string>/opt/homebrew/bin:/usr/bin:/bin</string>" in text and "<key>DEVTOLI_SHELL_RC</key><string>~/.zshrc</string>" in text
    assert "EnvironmentVariables" not in launchd_plist(8080) and "<string>--port</string><string>8080</string>" in launchd_plist(8080)
    assert "a&amp;b" in launchd_plist(8080, path="/a&b")
