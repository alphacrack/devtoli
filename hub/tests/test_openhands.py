"""The OpenHands engine: the bridge's event conversion, the runner's argv for it, engine selection in the front desk
and its workers, and (when the OpenHands venv exists) one real bridge run against a scripted fake LLM."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.claude_cli import ChatThreads
from app.memory import FileMemory
from app.runner import Runner
from app.store import Store
from app.runner import openhands_python

try:  # the fake `claude` script used by the runner tests
    from test_runner import FAKE, TRANSCRIPT
except ImportError:  # pragma: no cover
    from tests.test_runner import FAKE, TRANSCRIPT  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = ROOT / "scripts" / "oh_bridge.py"
OH_PYTHON = openhands_python()  # the same lookup the runner uses (DEVTOLI_OPENHANDS_DIR, home directory fallback)


def load_bridge():
    spec = importlib.util.spec_from_file_location("oh_bridge", BRIDGE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


# ---------- pure conversion ----------
def test_convert_action_observation_message_and_finish():
    b = load_bridge()
    sid = "c-1"
    action = {"kind": "ActionEvent", "source": "agent", "tool_name": "terminal", "tool_call_id": "call_1",
              "thought": [{"type": "text", "text": "Let me look."}], "tool_call": {"id": "call_1", "name": "terminal", "arguments": json.dumps({"command": "ls -la"})}}
    (line,) = b.convert(action, sid)
    assert line["type"] == "assistant" and line["session_id"] == sid
    blocks = line["message"]["content"]
    assert blocks[0] == {"type": "text", "text": "Let me look."}
    assert blocks[1] == {"type": "tool_use", "id": "call_1", "name": "terminal", "input": {"command": "ls -la"}}
    obs = {"kind": "ObservationEvent", "source": "environment", "tool_name": "terminal", "tool_call_id": "call_1",
           "observation": {"content": [{"type": "text", "text": "total 0"}], "is_error": False}}
    (line,) = b.convert(obs, sid)
    assert line["type"] == "user" and line["message"]["content"][0] == {"type": "tool_result", "tool_use_id": "call_1", "content": "total 0", "is_error": False}
    msg = {"kind": "MessageEvent", "source": "agent", "llm_message": {"role": "assistant", "content": [{"type": "text", "text": "All good."}]}}
    (line,) = b.convert(msg, sid)
    assert line["message"]["content"] == [{"type": "text", "text": "All good."}]
    assert b.convert({"kind": "MessageEvent", "source": "user", "llm_message": {"content": [{"type": "text", "text": "hi"}]}}, sid) == []
    finish = {"kind": "ActionEvent", "source": "agent", "tool_name": "finish", "tool_call_id": "call_2", "thought": [],
              "tool_call": {"id": "call_2", "name": "finish", "arguments": json.dumps({"message": "Done: fixed it."})}}
    (line,) = b.convert(finish, sid)
    assert line["message"]["content"] == [{"type": "text", "text": "Done: fixed it."}]  # the answer, not a tool call
    assert b.final_text_from(finish) == "Done: fixed it."
    assert b.convert({"kind": "ObservationEvent", "tool_name": "finish", "tool_call_id": "call_2", "observation": {"content": []}}, sid) == []
    err = {"kind": "AgentErrorEvent", "source": "agent", "tool_name": "terminal", "error": "boom"}
    assert b.convert(err, sid) == [{"type": "error", "message": "boom", "tool_name": "terminal"}]
    st = {"kind": "ConversationStateUpdateEvent", "key": "execution_status", "value": "running"}
    assert b.convert(st, sid)[0]["subtype"] == "status"
    assert b.convert({"kind": "SystemPromptEvent"}, sid) == []


# ---------- the runner's argv ----------
def test_build_argv_openhands(monkeypatch, tmp_path):
    monkeypatch.setenv("DEVTOLI_OPENHANDS_PYTHON", "/opt/oh/bin/python")
    monkeypatch.setenv("DEVTOLI_OPENHANDS_DIR", str(tmp_path / "oh"))
    run = {"engine": "openhands", "prompt": "fix the flaky test", "cwd": "/w/repo", "repo": "me/app", "system_prompt": "be brief",
           "resume_session": "abc-1", "max_turns": 40, "budget_usd": 1.5, "agent_name": "Maya", "model": None}
    a = Runner.build_argv(run, claude_bin="claude")
    assert a[0] == "/opt/oh/bin/python" and a[1].endswith("scripts/oh_bridge.py")
    assert a[a.index("--workspace") + 1] == "/w/repo" and a[a.index("--prompt") + 1] == "fix the flaky test"
    assert a[a.index("--resume") + 1] == "abc-1" and a[a.index("--max-budget-usd") + 1] == "1.5" and a[a.index("--agent-name") + 1] == "Maya"
    assert a[a.index("--state-dir") + 1] == str(tmp_path / "oh" / "state" / "me" / "app")
    assert a[a.index("--max-iterations") + 1] == "120" and "--system-prompt" in a and "--permission-mode" not in a
    b = Runner.build_argv({**run, "resume_session": None, "model": "openai/gpt-5.5"}, claude_bin="claude")
    assert "--resume" not in b and b[b.index("--model") + 1] == "openai/gpt-5.5"
    c = Runner.build_argv({"prompt": "p"}, claude_bin="claude")  # no engine = Claude Code, unchanged
    assert c[:3] == ["claude", "-p", "p"]


def test_child_env_never_carries_the_model_key_and_strips_the_claude_login_for_openhands(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-xyz")
    r = Runner(Store(tmp_path / "db.sqlite"), claude_bin="claude")
    for run in ({"id": "x", "engine": "claude"}, {"id": "x"}, {"id": "x", "engine": "openhands"}):
        assert "LLM_API_KEY" not in r._child_env(run)  # the key goes to the bridge over stdin, never into an environment
    assert r._child_env({"id": "x", "engine": "claude"}).get("CLAUDE_CODE_OAUTH_TOKEN") == "oauth-xyz"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in r._child_env({"id": "x", "engine": "openhands"})
    assert r._secrets_for({"id": "x", "engine": "openhands"}) == {"LLM_API_KEY": "sk-test"}
    assert Runner.build_argv({"engine": "openhands", "prompt": "p", "cwd": "/w"}, claude_bin="claude")[-1] == "--secrets-stdin"


# ---------- engine selection at the front desk ----------
@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    d = tmp_path / "bin"
    d.mkdir()
    script = d / "claude"
    script.write_text(FAKE)
    script.chmod(0o755)
    transcript = d / "transcript.jsonl"
    transcript.write_text("\n".join(l if isinstance(l, str) else json.dumps(l) for l in TRANSCRIPT) + "\n")
    monkeypatch.setenv("FAKE_CLAUDE_SCRIPT", str(transcript))
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP", raising=False)
    monkeypatch.setenv("DEVTOLI_OPENHANDS_PYTHON", str(script))  # an "openhands" run then plays the same transcript
    return script


async def settle(runner, store, timeout: float = 30.0) -> None:
    """Wait until every run (including the front desk's report relays) is terminal and no report is pending, then
    shut the runner down: on Linux a loop closed with a relay still spawning waits forever."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        active = [r for r in store.runs(limit=100) if r["status"] in ("running", "queued")]
        if not active and not store.pending_reports():
            break
        await asyncio.sleep(0.05)
    await runner.shutdown()


async def test_front_desk_and_workers_follow_the_engine(tmp_path, monkeypatch, fake_claude):
    monkeypatch.setenv("DEVTOLI_ENGINE", "openhands")
    store = Store(tmp_path / "db.sqlite")
    runner = Runner(store, claude_bin=str(fake_claude), scripts_dir=tmp_path / "scripts")
    t = ChatThreads(store, runner, repos=["me/app"], workdir=tmp_path / "wd", memory=FileMemory(tmp_path / "memory"))
    (tmp_path / "repo").mkdir()  # the repo's clone: OpenHands workers run inside it
    try:
        chat = await t.ask("s1", "hello")
        assert chat["engine"] == "openhands"
        await runner.wait(chat["id"])
        w1 = await t.assign("check CI", repo="me/app", category="ci", cwd=str(tmp_path / "repo"))
        assert w1["engine"] == "openhands" and w1["cwd"] == str(tmp_path / "repo") and w1["resume_session"] is None
        await runner.wait(w1["id"])
        assert store.run(w1["id"])["status"] == "done"
        w2 = await t.assign("check CI again", repo="me/app", category="ci", cwd=str(tmp_path / "repo"))
        assert w2["agent_name"] == w1["agent_name"] and w2["resume_session"] == "sess-9"  # same engine, same place: resumed
        await runner.wait(w2["id"])
        w3 = await t.assign("check CI on claude", repo="me/app", category="ci", engine="claude")
        assert w3["engine"] == "claude" and w3["resume_session"] is None and w3["cwd"] == str(tmp_path / "wd")  # other engine: fresh session
        await runner.wait(w3["id"])
    finally:
        await settle(runner, store)
    assert store.pending_reports() == [] and all(r["status"] not in ("running", "queued") for r in store.runs(limit=100))


async def test_follow_up_keeps_the_engine(tmp_path, monkeypatch, fake_claude):
    store = Store(tmp_path / "db.sqlite")
    runner = Runner(store, claude_bin=str(fake_claude))
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path), engine="openhands")
    await runner.launch(run)
    await runner.wait(run["id"])
    assert store.run(run["id"])["session_id"] == "sess-9"
    child = await runner.follow_up(run["id"], "and tests")
    await runner.wait(child["id"])
    assert child["engine"] == "openhands" and child["resume_session"] == "sess-9"
    args = json.loads((fake_claude.parent / "args.txt").read_text())
    assert args[0].endswith("scripts/oh_bridge.py") and args[args.index("--resume") + 1] == "sess-9"  # the bridge, not claude -p


async def test_front_desk_starts_fresh_after_an_engine_switch(tmp_path, monkeypatch, fake_claude):
    store = Store(tmp_path / "db.sqlite")
    runner = Runner(store, claude_bin=str(fake_claude), scripts_dir=tmp_path / "scripts")
    monkeypatch.setenv("DEVTOLI_ENGINE", "claude")
    t = ChatThreads(store, runner, repos=["me/app"], workdir=tmp_path / "wd", memory=FileMemory(tmp_path / "memory"))
    try:
        first = await t.ask("s1", "hello")
        await runner.wait(first["id"])
        assert store.run(first["id"])["session_id"] == "sess-9" and first["engine"] == "claude"
        monkeypatch.setenv("DEVTOLI_ENGINE", "openhands")  # the operator switched engines and the jobs service rolled
        t2 = ChatThreads(store, runner, repos=["me/app"], workdir=tmp_path / "wd", memory=FileMemory(tmp_path / "memory"))
        second = await t2.ask("s1", "still there?")
        assert second["engine"] == "openhands" and second["resume_session"] is None and second["system_prompt"]  # fresh, with its prompt
        await runner.wait(second["id"])
        third = await t2.ask("s1", "and now?")
        assert third["resume_session"] == "sess-9" and third["system_prompt"]  # OpenHands re-applies the prompt on every run
        await runner.wait(third["id"])
    finally:
        await settle(runner, store)


async def test_claude_workers_stay_in_the_workdir_and_openhands_workers_follow_their_repo(tmp_path, monkeypatch, fake_claude):
    monkeypatch.setenv("DEVTOLI_ENGINE", "openhands")
    store = Store(tmp_path / "db.sqlite")
    runner = Runner(store, claude_bin=str(fake_claude), scripts_dir=tmp_path / "scripts")
    t = ChatThreads(store, runner, repos=["me/app", "me/other"], workdir=tmp_path / "wd", memory=FileMemory(tmp_path / "memory"))
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    try:
        c = await t.assign("triage", repo="me/app", category="ci", engine="claude", cwd=str(tmp_path / "a"))
        assert c["cwd"] == str(tmp_path / "wd")  # a Claude worker is never moved into a repo
        await runner.wait(c["id"])
        c2 = await t.assign("triage again", repo="me/other", category="ci", engine="claude", cwd=str(tmp_path / "b"))
        assert c2["resume_session"] == "sess-9" and c2["system_prompt"] is None  # same engine, same workdir: continues across repos
        await runner.wait(c2["id"])
        o = await t.assign("fix it", repo="me/app", category="coding", cwd=str(tmp_path / "a"))
        assert o["engine"] == "openhands" and o["cwd"] == str(tmp_path / "a") and o["resume_session"] is None
        await runner.wait(o["id"])
        o2 = await t.assign("fix more", repo="me/app", category="coding", cwd=str(tmp_path / "a"))
        assert o2["resume_session"] == "sess-9" and o2["system_prompt"]  # same repo: its OpenHands conversation continues
        await runner.wait(o2["id"])
        o3 = await t.assign("fix there", repo="me/other", category="coding", cwd=str(tmp_path / "b"))
        assert o3["resume_session"] is None  # another repo keeps its own OpenHands state: no foreign id
        await runner.wait(o3["id"])
    finally:
        await settle(runner, store)


def test_convert_conversation_error_and_editor_path():
    b = load_bridge()
    err = {"kind": "ConversationErrorEvent", "source": "environment", "code": "BudgetExceeded", "detail": "spent $2.01 of $2"}
    assert b.convert(err, "c") == [{"type": "error", "message": "BudgetExceeded: spent $2.01 of $2"}]
    assert b.fatal_error_from(err) == "BudgetExceeded: spent $2.01 of $2" and b.fatal_error_from({"kind": "MessageEvent"}) is None
    from app.routes.common import compact
    ev = {"type": "assistant", "payload": {"blocks": [{"type": "tool_use", "name": "file_editor", "input": {"command": "str_replace", "path": "src/a.py"}}]}}
    assert compact([ev]) == ["> file_editor src/a.py"]


# ---------- a real bridge run (needs scripts/setup-openhands.sh) ----------
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.mark.skipif(not OH_PYTHON.exists(), reason="OpenHands venv not installed (scripts/setup-openhands.sh)")
def test_bridge_runs_an_agent_against_a_scripted_llm(tmp_path):
    port = _free_port()
    script = tmp_path / "script.json"
    script.write_text(json.dumps([
        {"tool": "terminal", "args": {"command": "echo hello-from-openhands > oh.txt && cat oh.txt"}, "text": "Let me write the file."},
        {"tool": "finish", "args": {"message": "Done: oh.txt written."}},
        {"tool": "finish", "args": {"message": "Nothing more."}},
    ]))
    llm = subprocess.Popen([sys.executable, str(Path(__file__).parent / "fake_llm.py"), "--port", str(port), "--script", str(script)])
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        ws, state = tmp_path / "ws", tmp_path / "state"
        ws.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "LLM_API_KEY"}
        env.update({"LLM_MODEL": "openai/fake", "LLM_BASE_URL": f"http://127.0.0.1:{port}/v1", "OPENHANDS_SUPPRESS_BANNER": "1"})
        base = [str(OH_PYTHON), str(BRIDGE), "--workspace", str(ws), "--state-dir", str(state), "--agent-name", "Maya", "--secrets-stdin"]
        secrets = json.dumps({"LLM_API_KEY": "test"})  # the key arrives over stdin, never through the environment
        out = subprocess.run(base + ["--prompt", "write the file", "--max-budget-usd", "1"], input=secrets, env=env, capture_output=True, text=True, timeout=180)
        lines = [json.loads(l) for l in out.stdout.splitlines() if l.strip()]
        assert out.returncode == 0, out.stderr[-800:]
        assert lines[0]["type"] == "system" and lines[0]["engine"] == "openhands" and lines[0]["resumed"] is False and lines[0]["budget_usd"] == 1.0
        tool = next(l for l in lines if l["type"] == "assistant" and any(b.get("type") == "tool_use" for b in l["message"]["content"]))
        assert next(b for b in tool["message"]["content"] if b["type"] == "tool_use")["name"] == "terminal"
        assert any(l["type"] == "user" and "hello-from-openhands" in l["message"]["content"][0]["content"] for l in lines)
        res = lines[-1]
        assert res["type"] == "result" and res["subtype"] == "success" and res["result"] == "Done: oh.txt written." and res["session_id"]
        assert (ws / "oh.txt").read_text().strip() == "hello-from-openhands"
        assert (state / res["session_id"].replace("-", "")).is_dir()  # persisted: a later run can --resume it
        # resuming an id that was never persisted starts a new conversation and says so (no silent prompt-less resume)
        out2 = subprocess.run(base + ["--prompt", "anything?", "--resume", "0f0f0f0f-1111-2222-3333-444444444444"], input=secrets, env=env, capture_output=True, text=True, timeout=180)
        lines2 = [json.loads(l) for l in out2.stdout.splitlines() if l.strip()]
        assert out2.returncode == 0, out2.stderr[-800:]
        init = next(l for l in lines2 if l.get("subtype") == "init")
        assert init["resumed"] is False and init["session_id"] != "0f0f0f0f-1111-2222-3333-444444444444"
        assert any(l.get("subtype") == "note" and "starting a new one" in l.get("note", "") for l in lines2)
    finally:
        llm.terminate()
