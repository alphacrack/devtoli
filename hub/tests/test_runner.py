import asyncio
import json
import os
import stat

import pytest

from app.runner import Runner
from app.store import Store

TRANSCRIPT = [
    {"type": "system", "subtype": "init", "session_id": "sess-9", "model": "claude-sonnet-5-5", "cwd": "/tmp/x", "tools": ["Read"]},
    {"type": "assistant", "session_id": "sess-9", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "Looking at the repo."},
        {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"file_path": "README.md"}}]}},
    {"type": "user", "session_id": "sess-9", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "tu1", "content": "# App\n"}]}},
    "WARNING: something on stdout",
    {"type": "result", "subtype": "success", "is_error": False, "result": "Done.", "session_id": "sess-9",
     "total_cost_usd": 0.0421, "num_turns": 3, "duration_ms": 1234, "usage": {"input_tokens": 10, "output_tokens": 5}},
]

FAKE = '''#!/usr/bin/env python3
import os, sys, time, pathlib, json
here = pathlib.Path(__file__).parent
(here / "args.txt").write_text(json.dumps(sys.argv[1:]))
sys.stdin.read()
lines = pathlib.Path(os.environ["FAKE_CLAUDE_SCRIPT"]).read_text().splitlines()
for line in lines[:-1]:
    print(line, flush=True); time.sleep(0.02)
if os.environ.get("FAKE_CLAUDE_SLEEP"):
    time.sleep(float(os.environ["FAKE_CLAUDE_SLEEP"]))
print(lines[-1], flush=True)
'''


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "db.sqlite")


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    d = tmp_path / "bin"
    d.mkdir()
    script = d / "claude"
    script.write_text(FAKE)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    transcript = d / "transcript.jsonl"
    transcript.write_text("\n".join(l if isinstance(l, str) else json.dumps(l) for l in TRANSCRIPT) + "\n")
    monkeypatch.setenv("FAKE_CLAUDE_SCRIPT", str(transcript))
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP", raising=False)
    return script


@pytest.fixture
def runner(store, fake_claude):
    return Runner(store, claude_bin=str(fake_claude), max_parallel=3)


def drain(q):
    items = []
    while True:
        it = q.get_nowait()
        if it is None:
            return items
        items.append(it)


def test_build_argv_new_and_resume():
    run = {"prompt": "do it", "permission_mode": "acceptEdits", "max_turns": 40, "model": "claude-sonnet-5-5", "effort": "high", "budget_usd": 2.5}
    a = Runner.build_argv(run, claude_bin="claude")
    assert a[:3] == ["claude", "-p", "do it"] and "--session-id" in a and a[a.index("--max-budget-usd") + 1] == "2.5"
    assert a[a.index("--output-format") + 1] == "stream-json" and "--verbose" in a
    assert a[a.index("--permission-mode") + 1] == "acceptEdits" and a[a.index("--max-turns") + 1] == "40"
    assert a[a.index("--model") + 1] == "claude-sonnet-5-5" and a[a.index("--effort") + 1] == "high"
    b = Runner.build_argv({**run, "resume_session": "sess-9"}, claude_bin="claude")
    assert b[b.index("--resume") + 1] == "sess-9" and "--session-id" not in b
    c = Runner.build_argv({"prompt": "p", "system_prompt": "You are X"}, claude_bin="claude")
    assert c[c.index("--append-system-prompt") + 1] == "You are X" and "--model" not in c and "--max-budget-usd" not in c
    d = Runner.build_argv({"prompt": "p", "settings_file": "/t/settings.json"}, claude_bin="claude")
    assert d[d.index("--settings") + 1] == "/t/settings.json" and "--settings" not in c


def test_build_argv_allowed_tools_and_settings_only_for_agents():
    chat = {"prompt": "p", "kind": "chat", "permission_mode": "dontAsk", "allowed_tools": ["Bash(gh *)", "Bash(devtolictl *)"]}
    a = Runner.build_argv(chat, claude_bin="claude", settings_file="/t/settings.json")
    i = a.index("--allowedTools")
    assert a[i + 1:i + 3] == ["Bash(gh *)", "Bash(devtolictl *)"] and "--settings" not in a and a[a.index("--permission-mode") + 1] == "dontAsk"
    agent = {"prompt": "p", "kind": "agent"}
    b = Runner.build_argv(agent, claude_bin="claude", settings_file="/t/settings.json")
    assert b[b.index("--settings") + 1] == "/t/settings.json" and "--allowedTools" not in b


def test_guarded_mode_limits_the_assistant_and_never_bypasses():
    from app.runner import ASSISTANT_DENY, is_god
    for kind in ("chat", "worker"):
        a = Runner.build_argv({"prompt": "p", "kind": kind, "permission_mode": "dontAsk", "allowed_tools": ["Bash(gh *)", "Bash(devtolictl *)"]}, claude_bin="claude")
        denied = a[a.index("--disallowedTools") + 1:a.index("--disallowedTools") + 1 + len(ASSISTANT_DENY)]
        assert denied == ASSISTANT_DENY and a[a.index("--allowedTools") + 1:a.index("--disallowedTools")] == ["Bash(gh *)", "Bash(devtolictl *)"]
    for rule in ("Bash(gh auth *)", "Bash(gh secret *)", "Bash(gh api *)", "Bash(gh repo delete *)", "Bash(gh ssh-key *)", "Bash(gh extension *)",
                 "Bash(gh repo clone *)", "Bash(gh release download *)", "Bash(gh gist *)", "Bash(gh * --body-file*)", "Bash(gh * --admin*)"):
        assert rule in ASSISTANT_DENY, rule
    assert not [r for r in ASSISTANT_DENY if r.startswith(("Bash(gh pr", "Bash(gh issue", "Bash(gh label"))]  # everyday work stays

    assert "--disallowedTools" not in Runner.build_argv({"prompt": "p", "kind": "agent"}, claude_bin="claude")   # coding agents get the template's lists
    # a run asking to bypass does not get it in guarded mode, whoever wrote the row
    b = Runner.build_argv({"prompt": "p", "permission_mode": "bypassPermissions"}, claude_bin="claude")
    assert b[b.index("--permission-mode") + 1] == "acceptEdits" and "bypassPermissions" not in b
    g = Runner.build_argv({"prompt": "p", "kind": "chat", "permission_mode": "dontAsk", "allowed_tools": ["Bash(gh *)"]}, claude_bin="claude", permissions="god")
    assert g[g.index("--permission-mode") + 1] == "bypassPermissions" and "--disallowedTools" not in g
    assert is_god("God ") and is_god("bypass") and not is_god("guarded") and not is_god(None) and not is_god("")


def test_the_assistant_gets_named_gh_commands_in_guarded_mode_and_all_of_gh_in_god_mode():
    from types import SimpleNamespace
    from app.claude_cli import ChatThreads
    guarded = ChatThreads.GUARDED_TOOLS
    assert "Bash(gh *)" not in guarded and "Bash(devtolictl *)" in guarded and "Bash(devhubctl *)" in guarded
    # what its instructions tell it to do is there: read, label (approve), comment, merge after the checks
    for needed in ("Bash(gh issue view *)", "Bash(gh issue edit *)", "Bash(gh issue comment *)", "Bash(gh pr checks *)", "Bash(gh pr merge *)", "Bash(gh run view *)"):
        assert needed in guarded, needed
    # and nothing that runs a program, writes a file of the caller's choosing or hands out a token
    for word in ("clone", "download", "gist", "api", "auth", "extension", "alias", "secret", "codespace", "browse", "workflow run", "repo create", "repo delete"):
        assert not [g for g in guarded if f"gh {word} " in g or f" {word} *" in g], word
    assert all(g.endswith(" *)") and g.count("*") == 1 for g in guarded)
    for mode, expected in (("guarded", guarded), (None, guarded), ("god", ChatThreads.TOOLS)):
        chat = SimpleNamespace(runner=SimpleNamespace(permissions=mode), TOOLS=ChatThreads.TOOLS, GUARDED_TOOLS=guarded)
        assert ChatThreads.tools(chat) == expected and ChatThreads.tools(chat) is not expected


def test_parse_line_json_and_raw():
    assert Runner.parse_line('{"type":"system","subtype":"init","session_id":"s"}')[0] == "system"
    assert Runner.parse_line("WARNING: x") == ("raw", {"line": "WARNING: x"})
    t, p = Runner.parse_line(json.dumps(TRANSCRIPT[1]))
    assert t == "assistant" and p["blocks"] == [{"type": "text", "text": "Looking at the repo."}, {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"file_path": "README.md"}}]
    t, p = Runner.parse_line(json.dumps(TRANSCRIPT[2]))
    assert t == "user" and p["blocks"][0]["tool_use_id"] == "tu1" and p["blocks"][0]["content"] == "# App\n"


def test_status_from_result():
    assert Runner.status_from_result({"is_error": False, "structured_output": {"status": "ok"}}, 0) == "done"
    assert Runner.status_from_result({"is_error": False}, 0) == "done"
    assert Runner.status_from_result({"is_error": False, "structured_output": {"status": "blocked"}}, 0) == "blocked"
    assert Runner.status_from_result({"is_error": True}, 0) == "failed"
    assert Runner.status_from_result({}, 1) == "failed"


async def test_launch_streams_and_finishes(store, runner, fake_claude, tmp_path):
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt='say "hi"\n$HOME `x`', mode="local", cwd=str(tmp_path))
    q = runner.subscribe(run["id"])
    await runner.launch(run)
    await runner.wait(run["id"])
    items = drain(q)
    assert [i["type"] for i in items] == ["system", "assistant", "user", "raw", "result"]
    assert [i["seq"] for i in items] == [1, 2, 3, 4, 5]
    r = store.run(run["id"])
    assert r["status"] == "done" and r["session_id"] == "sess-9" and r["cost_usd"] == 0.0421 and r["turns"] == 3
    assert r["started_at"] and r["ended_at"] and r["result"]["result"] == "Done."
    args = json.loads((fake_claude.parent / "args.txt").read_text())
    assert args[args.index("-p") + 1] == 'say "hi"\n$HOME `x`'  # byte-for-byte prompt (Review Focus 1)
    assert store.events(run["id"])[3]["type"] == "raw"  # Review Focus 2


async def test_follow_up_resumes_in_same_cwd(store, runner, fake_claude, tmp_path):
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="worktree", cwd=str(tmp_path), worktree=str(tmp_path), branch="agent/t", model="m1", permission_mode="acceptEdits")
    await runner.launch(run)
    await runner.wait(run["id"])
    child = await runner.follow_up(run["id"], "and tests")
    await runner.wait(child["id"])
    assert child["parent_id"] == run["id"] and child["cwd"] == str(tmp_path) and child["branch"] == "agent/t" and child["model"] == "m1"
    assert child["prompt"] == "and tests" and child["resume_session"] == "sess-9"
    args = json.loads((fake_claude.parent / "args.txt").read_text())
    assert args[args.index("--resume") + 1] == "sess-9"
    assert store.run(child["id"])["status"] == "done"


async def test_follow_up_without_session_fails(store, runner):
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd="/tmp")
    with pytest.raises(ValueError):
        await runner.follow_up(run["id"], "x")


async def test_stop_marks_stopped(store, runner, fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "5")
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(run)
    await asyncio.sleep(0.3)
    assert store.run(run["id"])["status"] == "running"
    assert await runner.stop(run["id"]) is True
    await runner.wait(run["id"])
    assert store.run(run["id"])["status"] == "stopped" and store.run(run["id"])["ended_at"]
    assert await runner.stop(run["id"]) is False


async def test_missing_binary_fails_fast(store, tmp_path):
    runner = Runner(store, claude_bin=str(tmp_path / "nope"))
    assert runner.available() is False
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(run)
    await runner.wait(run["id"])
    r = store.run(run["id"])
    assert r["status"] == "failed" and "nope" in r["error"]


async def test_exception_in_stream_marks_failed_and_reaps_process(store, runner, fake_claude, tmp_path, monkeypatch):
    real = Runner.parse_line

    def boom(line):
        if line.startswith("WARNING"):
            raise RuntimeError("parser exploded")
        return real(line)

    monkeypatch.setattr(Runner, "parse_line", staticmethod(boom))
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "5")  # the child would otherwise outlive the loop
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(run)
    await runner.wait(run["id"])
    r = store.run(run["id"])
    assert r["status"] == "failed" and "parser exploded" in r["error"] and r["ended_at"]
    assert store.events(run["id"])[-1]["type"] == "error" and run["id"] not in runner._procs
    assert await runner.stop(run["id"]) is False


def test_child_env_puts_scripts_on_path(store, tmp_path):
    env = Runner(store, scripts_dir=tmp_path / "scripts")._child_env({"repo": "me/app"})
    assert env["PATH"].startswith(str(tmp_path / "scripts") + os.pathsep) and env["DEVTOLI_URL"].startswith("http://127.0.0.1:")


def test_child_env_strips_hub_secrets(store, monkeypatch):
    for k, v in {"GITHUB_TOKEN": "gh", "GH_TOKEN": "gh", "DEVTOLI_TOKEN": "d", "AGENT_GH_PAT": "p", "CLAUDE_CODE_OAUTH_TOKEN": "c", "PHOENIX_ENDPOINT": "http://p"}.items():
        monkeypatch.setenv(k, v)
    env = Runner(store)._child_env({"repo": "me/app"})
    assert not {"GITHUB_TOKEN", "GH_TOKEN", "DEVTOLI_TOKEN", "AGENT_GH_PAT"} & set(env)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "c" and env["PHOENIX_PROJECT"] == "me/app"
    monkeypatch.setenv("DEVTOLI_AGENT_KEEP_GH_TOKEN", "1")
    assert Runner(store)._child_env({"repo": "me/app"}).get("GH_TOKEN") == "gh"


async def test_follow_up_keeps_system_prompt(store, runner, fake_claude, tmp_path):
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path), system_prompt="You are cockpit")
    await runner.launch(run)
    await runner.wait(run["id"])
    child = await runner.follow_up(run["id"], "more")
    await runner.wait(child["id"])
    assert child["system_prompt"] == "You are cockpit"
    args = json.loads((fake_claude.parent / "args.txt").read_text())
    assert args[args.index("--append-system-prompt") + 1] == "You are cockpit" and "--resume" in args


async def test_launch_steps_logs_and_fails_on_exception(store, runner):
    async def ok():
        yield ("log", {"line": "cloning"})
        yield ("log", {"line": "done"})

    async def bad():
        yield ("log", {"line": "x"})
        raise RuntimeError("gh exploded")

    a = store.insert_run(repo="me/app", kind="onboard", title="onboard", prompt="", mode="local")
    q = runner.subscribe(a["id"])
    await runner.launch_steps(a, ok())
    await runner.wait(a["id"])
    assert store.run(a["id"])["status"] == "done" and [i["payload"]["line"] for i in drain(q)] == ["cloning", "done"]
    b = store.insert_run(repo="me/app", kind="onboard", title="onboard", prompt="", mode="local")
    await runner.launch_steps(b, bad())
    await runner.wait(b["id"])
    r = store.run(b["id"])
    assert r["status"] == "failed" and "gh exploded" in r["error"] and store.events(b["id"])[-1]["type"] == "error"


async def test_max_parallel_queues(store, fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "1")
    runner = Runner(store, claude_bin=str(fake_claude), max_parallel=1)
    a = store.insert_run(repo="me/app", kind="agent", title="a", prompt="p", mode="local", cwd=str(tmp_path))
    b = store.insert_run(repo="me/app", kind="agent", title="b", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(a)
    await runner.launch(b)
    await asyncio.sleep(0.4)
    assert {store.run(a["id"])["status"], store.run(b["id"])["status"]} == {"running", "queued"}
    await runner.wait(a["id"])
    await runner.wait(b["id"])
    assert store.run(b["id"])["status"] == "done"


async def test_chats_and_workers_have_their_own_pools(store, fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "1")
    runner = Runner(store, claude_bin=str(fake_claude), max_parallel=1, max_parallel_chats=1)
    agent = store.insert_run(repo="me/app", kind="agent", title="a", prompt="p", mode="local", cwd=str(tmp_path))
    chat = store.insert_run(repo="me/app", kind="chat", title="c", prompt="p", mode="local", cwd=str(tmp_path))
    worker = store.insert_run(repo="me/app", kind="worker", title="w", prompt="p", mode="local", cwd=str(tmp_path))
    chat2 = store.insert_run(repo="me/app", kind="chat", title="c2", prompt="p", mode="local", cwd=str(tmp_path))
    runs = (agent, chat, worker, chat2)
    for run in runs:
        await runner.launch(run)
    await asyncio.sleep(0.4)
    status = lambda r: store.run(r["id"])["status"]  # noqa: E731
    assert (status(agent), status(chat), status(worker)) == ("running", "running", "running")  # the agent pool is full, yet both start
    assert status(chat2) == "queued"  # chats cap on their own pool
    for run in runs:
        await runner.wait(run["id"])
    assert {status(r) for r in runs} == {"done"}


def test_pool_sizes_from_kwargs_and_env(store, monkeypatch):
    monkeypatch.delenv("DEVTOLI_MAX_PARALLEL_CHATS", raising=False)
    monkeypatch.delenv("DEVTOLI_MAX_PARALLEL_WORKERS", raising=False)
    r = Runner(store)
    assert (r.max_parallel, r.max_parallel_chats, r.max_parallel_workers) == (3, 6, 4)
    monkeypatch.setenv("DEVTOLI_MAX_PARALLEL_CHATS", "2")
    monkeypatch.setenv("DEVTOLI_MAX_PARALLEL_WORKERS", "0")
    r = Runner(store, max_parallel_chats=5)
    assert (r.max_parallel_chats, r.max_parallel_workers) == (5, 1)  # the kwarg beats the env; never below 1


async def test_a_run_that_outlives_its_limit_is_failed_and_its_process_killed(store, fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "5")
    runner = Runner(store, claude_bin=str(fake_claude), max_parallel=1)
    runner.timeouts["agent"] = 1
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(run)
    await asyncio.wait_for(runner.wait(run["id"]), timeout=10)
    r = store.run(run["id"])
    assert r["status"] == "failed" and "timed out after 1s" in r["error"] and r["ended_at"]
    assert any(e["type"] == "error" and "timed out" in e["payload"]["message"] for e in store.events(run["id"]))
    assert runner.active() == 0  # the slot is free again


async def test_on_finish_hooks_get_the_final_run(store, runner, tmp_path):
    seen = []

    async def hook(run):
        seen.append((run["id"], run["status"], run.get("cost_usd")))

    runner.on_finish(hook)
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(run)
    await runner.wait(run["id"])
    assert seen == [(run["id"], "done", 0.0421)]


async def test_subscribe_after_finish_gets_sentinel(store, runner, tmp_path):
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(run)
    await runner.wait(run["id"])
    q = runner.subscribe(run["id"])
    assert q.get_nowait() is None


async def test_a_failing_finish_hook_is_counted_not_dropped(store, runner, tmp_path):
    async def bad(run):
        raise ValueError("boom")

    runner.on_finish(bad)
    run = store.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local", cwd=str(tmp_path))
    await runner.launch(run)
    await runner.wait(run["id"])
    await asyncio.sleep(0.1)
    assert store.run(run["id"])["status"] == "done" and runner.hook_errors == 1


# ---------- nothing token-shaped is stored or streamed ----------
def test_redact_masks_known_secrets_and_token_shapes(monkeypatch):
    from app.private import redact
    monkeypatch.setenv("GITHUB_TOKEN", "my-very-own-hub-token-value")
    gh = "ghp_" + "a1B2" * 9
    ant = "sk-ant-oat01-" + "Zz9_" * 12
    out = redact({"blocks": [{"type": "tool_result", "content": f"export GH_TOKEN={gh}\nkey {ant}\nhub my-very-own-hub-token-value", "is_error": False}],
                  "n": 3, "short": "ok", "list": ["github_pat_" + "x" * 40, "AKIA" + "ABCDEFGHIJKLMNOP"]})
    text = out["blocks"][0]["content"]
    assert gh not in text and ant not in text and "my-very-own-hub-token-value" not in text
    assert "ghp_a1B2…[redacted]" in text and "sk-ant-oat01…[redacted]" in text and "hub [redacted]" in text
    assert out["n"] == 3 and out["short"] == "ok" and out["list"] == ["github_pat_xxxx…[redacted]", "AKIAABCD…[redacted]"]
    assert redact("a sha like 3f2c9d1e7a5b4c6d8e9f0a1b2c3d4e5f6a7b8c9d stays") == "a sha like 3f2c9d1e7a5b4c6d8e9f0a1b2c3d4e5f6a7b8c9d stays"
    # a token starts at a word boundary: ordinary hyphenated names that merely contain "sk-" are left alone
    for plain in ("branch agent/12-task-add-a-json-flag-to-the-export-command-and-document-it",
                  "see docs/risk-assessment-for-the-new-onboarding-flow-2026-q4-final-draft.md"):
        assert redact(plain) == plain
    assert redact("Authorization: Bearer sk-proj-AbCd1234efgh5678ijkl9012mnop3456qrst") == "Authorization: Bearer sk-proj-AbCd…[redacted]"
    monkeypatch.setenv("DEVHUB_TOKEN", "a-token-set-under-the-old-name")
    assert redact("?token=a-token-set-under-the-old-name") == "?token=[redacted]"


def test_redact_masks_stripe_keys():
    from app.private import redact
    live = "sk_live_" + "51HxQ2" * 8
    restricted = "rk_live_" + "Ab12Cd34" * 4
    test_key = "sk_test_" + "Zy98Xw76" * 4
    out = redact(f"STRIPE_KEY={live} and {restricted}, in CI {test_key}", known=[])
    assert live not in out and restricted not in out and test_key not in out
    assert "sk_live_51Hx…[redacted]" in out and "rk_live_Ab12…[redacted]" in out and "sk_test_Zy98…[redacted]" in out


def test_redact_masks_jwts():
    from app.private import redact
    jwt = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
           ".eyJyb2xlIjoic2VydmljZV9yb2xlIiwiaXNzIjoic3VwYWJhc2UifQ"
           ".dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
    out = redact(f"SUPABASE_SERVICE_ROLE_KEY={jwt}", known=[])
    assert jwt not in out and "dBjftJeZ4CVP" not in out
    assert out == "SUPABASE_SERVICE_ROLE_KEY=eyJhbGci…[redacted]"


def test_redact_masks_private_key_blocks():
    from app.private import redact
    body = "MIIEowIBAAKCAQEA" + "q8Zx" * 30
    block = f"-----BEGIN RSA PRIVATE KEY-----\n{body}\n{body}\n-----END RSA PRIVATE KEY-----"
    out = redact(f"cat id_rsa\n{block}\ndone", known=[])
    assert body not in out
    assert out == "cat id_rsa\n-----BEGIN RSA PRIVATE KEY-----…[redacted]\ndone"
    # a block cut off before its END line (a truncated tool result) is still masked to the end
    cut = redact(f"-----BEGIN OPENSSH PRIVATE KEY-----\n{body}", known=[])
    assert body not in cut and cut == "-----BEGIN OPENSSH PRIVATE KEY-----…[redacted]"


def test_redact_masks_only_the_password_of_a_connection_url():
    from app.private import redact
    out = redact("DATABASE_URL=postgres://app:s3cr3t-P4ss!word@db.internal:5432/prod", known=[])
    assert "s3cr3t" not in out
    assert out == "DATABASE_URL=postgres://app:[redacted]@db.internal:5432/prod"
    assert redact("redis://:hunter2hunter2@cache:6379/0", known=[]) == "redis://:[redacted]@cache:6379/0"
    # a password that is itself a known token keeps the token's readable prefix
    gh = "ghs_" + "Q7w8" * 9
    assert redact(f"https://x-access-token:{gh}@github.com/me/app", known=[]) == "https://x-access-token:ghs_Q7w8…[redacted]@github.com/me/app"


def test_redact_leaves_look_alikes_of_the_new_shapes_alone():
    from app.private import redact
    for plain in ("see https://example.com:8080/docs/page?q=1#top for details",
                  "clone ssh://git@github.com/alphacrack/devtoli.git or git@github.com:alphacrack/devtoli.git",
                  "a JWT header always starts with eyJ, that is base64 for a brace",
                  "use an sk_test key in tests, never an sk_live one",
                  "the -----BEGIN PUBLIC KEY----- block is fine to share"):
        assert redact(plain, known=[]) == plain


async def test_events_are_redacted_before_they_are_stored_or_streamed(store, runner):
    run = store.insert_run(repo="me/app", kind="agent", prompt="x")
    runner._tasks[run["id"]] = asyncio.get_running_loop().create_future()  # looks in flight, so the subscription is live
    q = runner.subscribe(run["id"])
    secret = "gho_" + "Q7w8" * 8
    runner._emit(run["id"], "user", {"blocks": [{"type": "tool_result", "content": f"token: {secret}"}]})
    stored = store.events(run["id"])[-1]["payload"]["blocks"][0]["content"]
    assert secret not in stored and "gho_Q7w8…[redacted]" in stored
    assert secret not in json.dumps((await q.get())["payload"])
    runner._tasks.pop(run["id"]).cancel()

