import json
import time

import pytest
from fastapi.testclient import TestClient

from app.claude_cli import ChatThreads
from app.demo import DemoGitHub, DemoRunner, DemoWorkspace
from app.store import Store
from app.voice import Voice

H = {"X-Devtoli-Token": "t0k"}
NEW = "acme/cdk-nag-extension"  # in the demo repo scope, not onboarded


@pytest.fixture
def api(monkeypatch, tmp_path):
    from app import main
    monkeypatch.setenv("DEVTOLI_TOKEN", "t0k")
    monkeypatch.setenv("DEVTOLI_ALLOWED_HOSTS", "testserver")
    store = Store(tmp_path / "db.sqlite")
    main.app.state.gh = DemoGitHub()
    main.app.state.demo = True
    main.app.state.store = store
    main.app.state.ws = DemoWorkspace(root=tmp_path / "repos", delay=0)
    main.app.state.runner = DemoRunner(store, delay=0)
    from app.memory import FileMemory
    main.app.state.memory = FileMemory(tmp_path / "memory")
    main.app.state.chat = ChatThreads(store, main.app.state.runner, repos=["me/app"], workdir=tmp_path / "wd", memory=main.app.state.memory)
    main.app.state.voice = Voice(None, None)
    with TestClient(main.app) as c:
        c.store = store
        yield c
    for k in ("gh", "demo", "chat", "store", "ws", "runner", "voice", "memory"):
        delattr(main.app.state, k)


def sse(client, path, headers=None):
    events, cur = [], {}
    with client.stream("GET", path, headers=headers or {}) as r:
        assert r.status_code == 200, r.read()
        assert r.headers["content-type"].startswith("text/event-stream")
        for raw in r.iter_lines():
            line = raw.rstrip("\r\n")
            if line.startswith("id:"):
                cur["id"] = int(line[3:].strip())
            elif line.startswith("event:"):
                cur["event"] = line[6:].strip()
            elif line.startswith("data:"):
                cur["data"] = json.loads(line[5:].strip())
            elif line == "" and cur:
                events.append(cur)
                if cur.get("event") == "done":
                    break
                cur = {}
    return events


def wait_status(client, run_id, wanted, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/runs/{run_id}", headers=H).json()
        if r["status"] in wanted:
            return r
        time.sleep(0.03)
    raise AssertionError(f"run {run_id} never reached {wanted}: {r['status']}")


def onboard(client, repo=NEW):
    rid = client.post(f"/api/repos/{repo}/onboard", headers=H).json()["run_id"]
    ev = sse(client, f"/api/runs/{rid}/events", H)
    assert ev[-1]["event"] == "done"
    return rid, ev


def test_repos_lists_scope_with_onboarding_state(api):
    assert api.get("/api/repos").status_code == 401
    repos = {r["full_name"]: r for r in api.get("/api/repos", headers=H).json()}
    assert repos["acme/iac-scanner"]["onboarded"] is True and repos["acme/iac-scanner"]["score"] == "green"
    assert repos["acme/bastion-web"]["score"] == "amber" and repos["acme/bastion-web"]["waiting"] == 1
    assert repos[NEW]["onboarded"] is False and repos[NEW]["score"] == "grey" and repos[NEW]["running"] == 0
    assert repos["acme/iac-scanner"]["waiting"] == 1  # #131 spec:ready


def test_onboard_streams_log_then_done(api):
    rid, ev = onboard(api)
    kinds = [e["event"] for e in ev]
    assert kinds[0] == "log" and "health" in kinds and kinds[-1] == "done" and ev[-1]["data"]["status"] == "done"
    assert any("label  story" in e["data"]["line"] for e in ev if e["event"] == "log")
    assert [e["id"] for e in ev[:-1]] == list(range(1, len(ev)))
    repo = next(r for r in api.get("/api/repos", headers=H).json() if r["full_name"] == NEW)
    assert repo["onboarded"] is True and repo["score"] == "green" and repo["health"]["claude_app"]["ok"] is None
    run = api.get(f"/api/runs/{rid}", headers=H).json()
    assert run["kind"] == "onboard" and run["status"] == "done" and run["repo"] == NEW
    assert api.get("/api/runs?kind=onboard", headers=H).json()[0]["id"] == rid


def test_health_route_recomputes(api):
    assert api.post("/api/repos/acme/iac-scanner/health", headers=H).json()["score"] == "green"
    assert api.post(f"/api/repos/{NEW}/health", headers=H).json()["score"] == "grey"


def test_launch_run_requires_onboarded_repo(api):
    body = {"repo": NEW, "prompt": "add a --json flag"}
    assert api.post("/api/runs", json=body, headers=H).status_code == 404
    onboard(api)
    r = api.post("/api/runs", json=body, headers=H)
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["mode"] == "worktree" and run["branch"] == "agent/add-a-json-flag" and run["title"] == "add a --json flag"
    assert run["cwd"].endswith("/.worktrees/acme/cdk-nag-extension/add-a-json-flag") and run["permission_mode"] == "acceptEdits"
    done = wait_status(api, run["id"], {"done"})
    assert done["cost_usd"] > 0 and done["session_id"]
    local = api.post("/api/runs", json={**body, "mode": "local", "title": "Quick look"}, headers=H).json()
    assert local["mode"] == "local" and local["branch"] is None and local["cwd"].endswith("/acme/cdk-nag-extension") and local["title"] == "Quick look"


def test_events_replay_after_seq_no_duplicates(api):
    onboard(api)
    run = api.post("/api/runs", json={"repo": NEW, "prompt": "p"}, headers=H).json()
    wait_status(api, run["id"], {"done"})
    ev = sse(api, f"/api/runs/{run['id']}/events?after=2", H)
    ids = [e["id"] for e in ev if e["event"] != "done"]
    assert ids and ids[0] == 3 and ids == sorted(set(ids)) and ev[-1]["event"] == "done"  # Review Focus 3
    assert ev[-1]["data"]["status"] == "done" and ev[-1]["data"]["cost_usd"] > 0
    resumed = sse(api, f"/api/runs/{run['id']}/events", {**H, "Last-Event-ID": "4"})
    assert [e["id"] for e in resumed if e["event"] != "done"][0] == 5
    full = sse(api, f"/api/runs/{run['id']}/events", H)
    assert [e["id"] for e in full if e["event"] != "done"] == list(range(1, len(full)))
    assert full[0]["event"] == "system" and full[-2]["event"] == "result"
    # EventSource cannot send headers: the token may come as a query parameter on this route only
    assert sse(api, f"/api/runs/{run['id']}/events?token=t0k")[-1]["event"] == "done"
    assert api.get(f"/api/runs/{run['id']}/events").status_code == 401
    assert api.get("/api/runs/nope/events", headers=H).status_code == 404


def test_stop_and_follow_up_routes(api):
    onboard(api)
    api.app.state.runner.delay = 0.3
    run = api.post("/api/runs", json={"repo": NEW, "prompt": "slow"}, headers=H).json()
    time.sleep(0.1)
    assert api.post(f"/api/runs/{run['id']}/stop", headers=H).json() == {"stopped": True}
    assert wait_status(api, run["id"], {"stopped"})["status"] == "stopped"
    assert api.post(f"/api/runs/{run['id']}/stop", headers=H).json() == {"stopped": False}
    api.app.state.runner.delay = 0
    child = api.post(f"/api/runs/{run['id']}/message", json={"message": "and tests"}, headers=H).json()
    assert child["parent_id"] == run["id"] and child["cwd"] == run["cwd"] and child["prompt"] == "and tests"
    wait_status(api, child["id"], {"done"})
    detail = api.get(f"/api/runs/{run['id']}", headers=H).json()
    assert [c["id"] for c in detail["children"]] == [child["id"]]
    orphan = api.store.insert_run(repo=NEW, kind="agent", title="t", prompt="p", mode="local")
    assert api.post(f"/api/runs/{orphan['id']}/message", json={"message": "x"}, headers=H).status_code == 409


def test_task_github_creates_issue_in_pipeline(api):
    body = {"repo": "acme/bastion-web", "title": "Export audit log", "story": "As an admin I want CSV export",
            "acceptance": ["Given 10 rows when I export then I get 10 lines", ""], "out_of_scope": "PDF", "route": "github"}
    r = api.post("/api/tasks", json=body, headers=H).json()
    issue = r["issue"]
    assert issue["number"] == 132 and issue["stage"] == "spec" and issue["labels"] == ["story", "agent:spec"]
    assert issue["body"].startswith("### Story\n\nAs an admin") and "- [ ] Given 10 rows" in issue["body"] and "### Out of scope\n\nPDF" in issue["body"]
    assert "run" not in r
    assert 132 in [i["number"] for i in api.get("/api/overview", headers=H).json()["pipeline"]["spec"]]


def test_task_local_launches_run(api):
    body = {"repo": "acme/iac-scanner", "title": "Add --json flag", "story": "As a CI user I want JSON output",
            "acceptance": ["scan --json prints valid JSON"], "route": "local", "model": "claude-opus-5-5", "budget_usd": 3}
    r = api.post("/api/tasks", json=body, headers=H).json()
    run = r["run"]
    assert "issue" not in r and run["mode"] == "worktree" and run["title"] == "Add --json flag" and run["model"] == "claude-opus-5-5" and run["budget_usd"] == 3
    assert "# Add --json flag" in run["prompt"] and "- scan --json prints valid JSON" in run["prompt"]
    assert "acme/iac-scanner" in run["system_prompt"] and run["branch"] in run["system_prompt"]
    wait_status(api, run["id"], {"done"})


def test_diff_and_pr_on_worktree_run(api):
    run = api.post("/api/runs", json={"repo": "acme/iac-scanner", "prompt": "p"}, headers=H).json()
    wait_status(api, run["id"], {"done"})
    d = api.get(f"/api/runs/{run['id']}/diff", headers=H).json()
    assert d["files"] == ["src/scan.py", "tests/test_scan_json.py"] and d["patch"].startswith("diff --git")
    pr = api.post(f"/api/runs/{run['id']}/pr", json={}, headers=H).json()
    assert pr["url"].startswith("https://github.com/acme/iac-scanner/pull/")
    assert api.get(f"/api/runs/{run['id']}", headers=H).json()["pr_url"] == pr["url"]
    assert api.delete(f"/api/runs/{run['id']}", headers=H).json() == {"ok": True, "removed": True}
    assert api.get(f"/api/runs/{run['id']}", headers=H).json()["worktree"] is None
    local = api.post("/api/runs", json={"repo": "acme/iac-scanner", "prompt": "p", "mode": "local"}, headers=H).json()
    assert api.get(f"/api/runs/{local['id']}/diff", headers=H).status_code == 400
    assert api.delete(f"/api/runs/{local['id']}", headers=H).json() == {"ok": True, "removed": False}


def test_chat_run_streams_and_tail_and_brief(api):
    r = api.post("/api/chat", json={"message": "what is waiting on me?"}, headers=H).json()
    run = wait_status(api, r["run_id"], {"done"})
    assert run["kind"] == "chat" and run["repo"] == "cockpit/assistant" and "[Cockpit now]" in run["prompt"] and "approve: 1" in run["prompt"]
    tail = api.get(f"/api/runs/{r['run_id']}/tail?n=3", headers=H).json()
    assert tail["run"]["id"] == r["run_id"] and len(tail["events"]) == 3 and tail["events"][-1]["type"] == "result"
    assert api.get("/api/runs/nope/tail", headers=H).status_code == 404
    bad = api.store.insert_run(repo="cockpit/assistant", kind="chat", title="Broken chat", prompt="p", mode="local")
    api.store.update_run(bad["id"], status="failed", error="boom", ended_at="2099-01-01T00:00:00Z")
    assert not [i for i in api.get("/api/inbox", headers=H).json() if i["kind"] == "run_failed"]  # chat failures are not inbox items



def test_the_demo_assistant_answers_the_question_and_agents_keep_the_coding_transcript():
    """The first thing a visitor asks in demo mode is a suggestion chip; the front desk must answer it, not play an agent run."""
    from app.demo import DEMO_FALLBACK, demo_reply, demo_transcript

    assert "131" in demo_reply("What is waiting on me?") and "57" in demo_reply("What is waiting on me?")
    assert "61" in demo_reply("Why did the last CI run fail?")
    assert "132" in demo_reply("Summarise the open PRs")
    assert demo_reply("how is the progress on the roadmap") == DEMO_FALLBACK      # "progress" is not "pr"
    chat = demo_transcript({"kind": "chat", "title": "What is waiting on me?"}, "s")
    assert [e for e, _ in chat] == ["system", "assistant", "result"] and "131" in chat[-1][1]["result"]
    follow_up = demo_transcript({"kind": "chat", "title": "Summarise the open PRs", "resume_session": "s"}, "s")
    assert "132" in follow_up[-1][1]["result"]                                      # a follow-up in the same chat answers too
    agent = demo_transcript({"kind": "agent", "prompt": "add a flag"}, "s")
    assert any(b.get("name") == "Bash" for _, p in agent for b in p.get("blocks", []))

def test_memory_routes(api):
    r = api.post("/api/memory", json={"scope": "assistant", "text": "Prefers squash merges", "tags": ["prefs"]}, headers=H).json()
    assert r["scope"] == "assistant" and r["id"]
    hits = api.get("/api/memory?scope=assistant&q=squash", headers=H).json()
    assert hits and hits[0]["text"] == "Prefers squash merges"
    assert api.get("/api/memory/scopes", headers=H).json() == ["assistant"]
    w = api.store.insert_run(repo="cockpit/assistant", kind="worker", title="Maya: x", prompt="p", mode="local", agent_name="Maya")
    c = api.post("/api/memory", json={"scope": "pr-merge", "text": "fork PRs need a rebase", "caller": w["id"]}, headers=H).json()
    assert c["status"] == "candidate" and c["source"] == w["id"]  # notes from workers are candidates until promoted
    assert api.post(f"/api/memory/pr-merge/{c['id']}/promote", headers=H).json() == {"ok": True}
    assert api.get("/api/memory?scope=pr-merge", headers=H).json()[0]["status"] == "trusted"
    assert api.delete(f"/api/memory/assistant/{r['id']}", headers=H).json() == {"ok": True}
    assert api.get("/api/memory?scope=assistant", headers=H).json() == []


def test_assign_route_and_chat_feed(api):
    w = api.post("/api/chat/assign", json={"task": "merge PR 7", "repo": "acme/iac-scanner", "category": "pr-merge"}, headers=H).json()
    assert w["worker"] and w["run_id"]
    run = wait_status(api, w["run_id"], {"done"})
    assert run["kind"] == "worker" and run["agent_name"] == w["worker"]
    events = []
    with api.stream("GET", "/api/chat/events?replay=10", headers=H) as r:
        assert r.status_code == 200
        cur = {}
        for raw in r.iter_lines():
            line = raw.rstrip("\r\n")
            if line.startswith("event:"):
                cur["event"] = line[6:].strip()
            elif line.startswith("data:"):
                cur["data"] = json.loads(line[5:].strip())
            elif line == "" and cur:
                events.append(cur); cur = {}
                if len(events) >= 2:
                    break
    assert events[0]["event"] == "delegated" and events[0]["data"]["worker"] == w["worker"]
    assert events[1]["event"] in ("worker_done", "assistant_message")


def test_live_runs_carry_their_last_lines(api):
    api.app.state.runner.delay = 0.25
    run = api.post("/api/runs", json={"repo": "acme/iac-scanner", "prompt": "add a --json flag"}, headers=H).json()
    time.sleep(1.2)
    live = api.get("/api/runs/live", headers=H).json()
    me = next(r for r in live if r["id"] == run["id"])
    assert me["status"] == "running" and me["kind"] == "agent" and me["lines"] and me["last"] == me["lines"][-1]
    assert any(l.startswith("> ") for l in me["lines"]) or any(l for l in me["lines"])  # tool calls render as "> Tool …"
    assert "assistant" in me and me["title"] == "add a --json flag"
    api.app.state.runner.delay = 0
    wait_status(api, run["id"], {"done"})
    live = api.get("/api/runs/live", headers=H).json()
    done = next((r for r in live if r["id"] == run["id"]), None)
    assert done and done["status"] == "done" and done["last"]  # recently finished runs stay for a short while
    assert api.get("/api/runs/live", headers=H).json() == live


def test_bad_repo_name_is_400(api):
    assert api.post("/api/runs", json={"repo": "../x", "prompt": "p"}, headers=H).status_code == 400
    assert api.post("/api/repos/acme/../onboard", headers=H).status_code in (400, 404)
    assert api.post("/api/tasks", json={"repo": "bad", "title": "t", "story": "s", "acceptance": []}, headers=H).status_code == 400
    assert api.post("/api/runs", json={"repo": NEW, "prompt": "p", "mode": "actions"}, headers=H).status_code == 422
    assert api.post("/api/runs", json={"repo": NEW, "prompt": "p", "permission_mode": "yolo"}, headers=H).status_code == 422


def test_a_run_cannot_ask_to_bypass_permissions_in_guarded_mode(api, monkeypatch):
    # the same route serves the Launch dialog and `devtolictl launch`, so this is also what stops the assistant or a
    # worker from starting an unguarded run
    runner = api.app.state.runner
    monkeypatch.setattr(runner, "permissions", "guarded", raising=False)
    r = api.post("/api/runs", json={"repo": NEW, "prompt": "p", "permission_mode": "bypassPermissions"}, headers=H)
    assert r.status_code == 403 and "god mode" in r.json()["detail"]
    monkeypatch.setattr(runner, "permissions", "god", raising=False)
    assert api.post("/api/runs", json={"repo": NEW, "prompt": "p", "permission_mode": "bypassPermissions"}, headers=H).status_code != 403


def test_inbox_groups_items(api):
    items = api.get("/api/inbox", headers=H).json()
    by = {}
    for it in items:
        by.setdefault(it["kind"], []).append(it)
    assert [i["ref"] for i in by["approve"]] == ["acme/iac-scanner#131"] and by["approve"][0]["url"].endswith("/issues/131")
    assert [i["ref"] for i in by["answer"]] == ["acme/bastion-web#57"]
    assert [i["ref"] for i in by["ci_failed"]] == ["acme/bastion-web CI"] and by["ci_failed"][0]["title"].startswith("CI failed")
    assert [i["ref"] for i in by["pr_review"]] == ["acme/iac-scanner!132"]
    assert "run_failed" not in by
    bad = api.store.insert_run(repo="acme/iac-scanner", kind="agent", title="Broken run", prompt="p", mode="local")
    api.store.update_run(bad["id"], status="failed", error="boom", ended_at="2099-01-01T00:00:00Z")
    items = api.get("/api/inbox", headers=H).json()
    fails = [i for i in items if i["kind"] == "run_failed"]
    assert fails and fails[0]["run_id"] == bad["id"] and fails[0]["title"] == "Broken run"


def test_issue_detail_route(api):
    i = api.get("/api/issues/acme/iac-scanner/131", headers=H).json()
    assert i["stage"] == "ready" and "Spec ready" in i["comments"][0]["body"] and i["body"].startswith("### Story")
    assert api.get("/api/issues/acme/iac-scanner/9999", headers=H).status_code == 502


def test_rejects_foreign_host_header(api):
    assert api.get("/api/health", headers={"Host": "evil.example"}).status_code == 400
    assert api.get("/api/health", headers={"Host": "localhost:8080"}).status_code == 200
    assert api.get("/api/health", headers={"Host": "127.0.0.1"}).status_code == 200


def test_page_uses_versioned_static_urls(api):
    from app.main import STATIC_VERSION
    html = api.get("/", headers=H).text
    assert f'src="/s/{STATIC_VERSION}/app.js"' in html and f'href="/s/{STATIC_VERSION}/styles.css"' in html and "/static/" not in html
    r = api.get(f"/s/{STATIC_VERSION}/app.js", headers=H)
    assert r.status_code == 200 and "createVoice" in r.text and r.headers.get("cache-control") == "public, max-age=31536000, immutable"
    assert api.get("/", headers=H).headers.get("cache-control") == "no-cache"
    assert api.get("/static/app.js", headers=H).headers.get("cache-control") == "no-cache"  # unversioned path still works, revalidated
    assert len(STATIC_VERSION) == 12


def test_health_endpoint_reports_cockpit_state(api):
    h = api.get("/api/health").json()
    assert h["demo"] is True and h["runner"] is True and h["repos"] == ["acme/iac-scanner", "acme/bastion-web", NEW]
    assert h["workspace"].endswith("/repos") and h["max_parallel"] == 3
    assert h["engines"]["claude"] is True and h["engines"]["openhands"] is False and h["engine"] == "claude"  # no OpenHands venv or key in tests
    assert h["max_parallel_chats"] == 6 and h["max_parallel_workers"] == 4


def test_launch_refuses_an_unavailable_engine_before_cutting_a_worktree(api):
    r = api.post("/api/runs", json={"repo": "acme/iac-scanner", "prompt": "fix it", "engine": "openhands"}, headers=H)
    assert r.status_code == 503 and "setup-openhands.sh" in r.json()["detail"]
    assert all(x.get("engine") != "openhands" for x in api.get("/api/runs", headers=H).json())
    r = api.post("/api/chat/assign", json={"task": "triage CI", "engine": "openhands"}, headers=H)
    assert r.status_code == 503


class _FakeSTT:
    provider, model = "fake", "fake.bin"

    def __init__(self):
        self.calls = []

    def available(self):
        return True

    def server_running(self):
        return False

    async def warm(self):
        return True

    reply = "launch an agent on billing-api"

    async def transcribe(self, audio, mime):
        self.calls.append((len(audio), mime))
        return {"text": self.reply, "ms": 12}

    async def close(self):
        pass


class _FakeTTS:
    provider, voice, media_type = "fake", "Samantha", "audio/wav"

    def available(self):
        return True

    async def speak(self, text):
        return b"RIFF....WAVEfake:" + text.encode()


def test_voice_status_transcribe_speak(api):
    api.app.state.voice = Voice(_FakeSTT(), _FakeTTS())
    s = api.get("/api/voice/status", headers=H).json()
    assert s["stt"]["provider"] == "fake" and s["tts"]["available"] is True
    assert api.post("/api/voice/warm", headers=H).json() == {"ready": True}
    r = api.post("/api/voice/transcribe", content=b"z" * 600, headers={**H, "Content-Type": "audio/webm;codecs=opus"})
    assert r.status_code == 200 and r.json() == {"text": "launch an agent on billing-api", "ms": 12, "send": True, "reason": None}
    api.app.state.voice.stt.reply = "Thank you."
    r = api.post("/api/voice/transcribe", content=b"z" * 600, headers={**H, "Content-Type": "audio/webm"}).json()
    assert r["send"] is False and r["reason"] == "filler" and r["text"] == "Thank you."
    r = api.post("/api/voice/transcribe?require_name=1", content=b"z" * 600, headers={**H, "Content-Type": "audio/webm"}).json()
    assert r["send"] is False
    assert api.app.state.voice.stt.calls == [(600, "audio/webm;codecs=opus"), (600, "audio/webm"), (600, "audio/webm")]
    assert api.post("/api/voice/transcribe", content=b"", headers={**H, "Content-Type": "audio/webm"}).status_code == 400
    r = api.post("/api/voice/speak", json={"text": "**Done.** Two runs finished."}, headers=H)
    assert r.status_code == 200 and r.headers["content-type"].startswith("audio/wav") and r.content.startswith(b"RIFF")
    assert api.post("/api/voice/speak", json={"text": "   "}, headers=H).status_code == 400
    api.app.state.voice = Voice(None, None)
    assert api.post("/api/voice/transcribe", content=b"z" * 600, headers={**H, "Content-Type": "audio/webm"}).status_code == 503
    assert api.post("/api/voice/speak", json={"text": "hi"}, headers=H).status_code == 503
    assert api.post("/api/voice/warm", headers=H).json() == {"ready": False}


def test_foreign_origins_cannot_change_state(api):
    r = api.post("/api/chat/reset", json={"session_id": "x"}, headers={**H, "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = api.post("/api/chat/reset", json={"session_id": "x"}, headers={**H, "Origin": "http://localhost:8080"})
    assert r.status_code != 403


def test_repos_rail_never_computes_health_inline_and_reports_github_errors(api, monkeypatch):
    calls = []

    async def health(full):
        calls.append(full)
        return {"cloned": {"ok": True}, "score": "green"}

    api.get("/api/repos", headers=H)  # first sight of the demo clones: checked once and remembered
    monkeypatch.setattr(api.app.state.ws, "health", health)
    r = api.get("/api/repos", headers=H)
    assert r.status_code == 200 and calls == []  # served from the store now; the sweep keeps it current

    async def boom():
        raise RuntimeError("rate limited")

    monkeypatch.setattr(api.app.state.gh, "repos", boom)
    r = api.get("/api/repos", headers=H)
    assert r.status_code == 200 and "rate limited" in r.headers.get("x-devtoli-error", "")
    h = api.get("/api/health").json()
    assert h["permissions"] in ("god", "guarded") and isinstance(h["models"], list) and h["models"]
