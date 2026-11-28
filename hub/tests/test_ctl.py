import json


from app.ctl import main


class Fake:
    def __init__(self, reply=None):
        self.calls = []
        self.reply = reply if reply is not None else {}

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        return self.reply(method, path, body) if callable(self.reply) else self.reply


def test_launch_passes_prompt_verbatim_and_options(capsys):
    f = Fake({"id": "abc123def456", "status": "queued", "repo": "me/app", "title": "t", "branch": "agent/t", "mode": "worktree"})
    assert main(["launch", "me/app", "--prompt", 'say "hi"\n$HOME `x`', "--budget", "2", "--model", "claude-opus-5-5", "--mode", "local"], call=f) == 0
    assert f.calls == [("POST", "/api/runs", {"repo": "me/app", "prompt": 'say "hi"\n$HOME `x`', "mode": "local", "budget_usd": 2.0, "model": "claude-opus-5-5"})]
    out = capsys.readouterr().out
    assert "abc123def456" in out and "queued" in out


def test_engine_option_passes_through(capsys):
    f = Fake({"id": "abc123def456", "status": "queued", "repo": "me/app", "title": "t", "mode": "local"})
    assert main(["launch", "me/app", "--prompt", "p", "--mode", "local", "--engine", "openhands"], call=f) == 0
    assert f.calls[-1][2]["engine"] == "openhands"
    g = Fake({"worker": "Maya", "run_id": "r1"})
    assert main(["assign", "triage CI", "--engine", "claude", "--category", "ci"], call=g) == 0
    assert g.calls[-1] == ("POST", "/api/chat/assign", {"task": "triage CI", "category": "ci", "engine": "claude"})


def test_reads_and_lists(capsys):
    f = Fake(lambda m, p, b: [{"kind": "approve", "ref": "me/app#7", "title": "Story A"}] if p.startswith("/api/inbox") else
             [{"id": "r1", "status": "done", "repo": "me/app", "title": "T", "cost_usd": 0.18, "mode": "worktree"}] if p.startswith("/api/runs") else {"ok": True, "repos": ["me/app"]})
    assert main(["inbox"], call=f) == 0 and "approve" in capsys.readouterr().out
    assert main(["runs", "--repo", "me/app", "--limit", "5"], call=f) == 0
    assert f.calls[-1] == ("GET", "/api/runs?repo=me%2Fapp&limit=5", None)
    assert "r1" in capsys.readouterr().out
    assert main(["status"], call=f) == 0 and f.calls[-1] == ("GET", "/api/health", None)
    assert "ok=True" in capsys.readouterr().out
    assert main(["repos", "--json"], call=f) == 0 and json.loads(capsys.readouterr().out)["ok"] is True


def test_decisions_delegate_onboard_and_run_actions():
    f = Fake({"ok": True})
    main(["approve", "me/app", "7"], call=f)
    main(["reject", "me/app", "7", "--reason", "split it"], call=f)
    main(["delegate", "me/app", "--title", "Add flag", "--story", "As a user", "--criteria", "c1", "--criteria", "c2", "--route", "local"], call=f)
    main(["onboard", "me/app"], call=f)
    main(["message", "r1", "and tests"], call=f)
    main(["stop", "r1"], call=f)
    main(["issue", "me/app", "7"], call=f)
    main(["pr", "r1", "--title", "Fix"], call=f)
    assert f.calls == [
        ("POST", "/api/issues/me/app/7/approve", {"reason": ""}),
        ("POST", "/api/issues/me/app/7/reject", {"reason": "split it"}),
        ("POST", "/api/tasks", {"repo": "me/app", "title": "Add flag", "story": "As a user", "acceptance": ["c1", "c2"], "route": "local"}),
        ("POST", "/api/repos/me/app/onboard", {}),
        ("POST", "/api/runs/r1/message", {"message": "and tests"}),
        ("POST", "/api/runs/r1/stop", {}),
        ("GET", "/api/issues/me/app/7", None),
        ("POST", "/api/runs/r1/pr", {"title": "Fix"}),
    ]


def test_tail_renders_live_feed(capsys):
    f = Fake({"run": {"id": "r1", "status": "running", "title": "Merge PRs"}, "events": [
        {"seq": 1, "type": "assistant", "payload": {"blocks": [{"type": "text", "text": "Merging 264 now."}, {"type": "tool_use", "name": "Bash", "input": {"command": "gh pr merge 264 --squash"}}]}},
        {"seq": 2, "type": "user", "payload": {"blocks": [{"type": "tool_result", "tool_use_id": "x", "content": "✓ Merged", "is_error": False}]}}]})
    assert main(["tail", "r1", "--lines", "5"], call=f) == 0 and f.calls == [("GET", "/api/runs/r1/tail?n=5", None)]
    out = capsys.readouterr().out
    assert "running" in out and "Merging 264 now." in out and "gh pr merge 264" in out and "✓ Merged" in out


def test_assign_subcommand(capsys, monkeypatch):
    monkeypatch.setenv("DEVTOLI_RUN_ID", "front1")
    f = Fake({"worker": "Maya", "run_id": "w1"})
    assert main(["assign", "merge the approved PRs on readme2demo", "--repo", "me/app"], call=f) == 0
    assert f.calls == [("POST", "/api/chat/assign", {"task": "merge the approved PRs on readme2demo", "repo": "me/app", "caller": "front1"})]
    assert "Maya" in capsys.readouterr().out


def test_memory_subcommands(capsys):
    f = Fake(lambda m, p, b: {"id": "m1", "scope": "pr-merge"} if m == "POST" else [{"text": "fork PRs conflict", "ts": "2026-10-22T10:00:00Z", "tags": []}])
    assert main(["remember", "fork PRs conflict", "--category", "pr-merge"], call=f) == 0
    assert main(["recall", "conflict", "--category", "pr-merge"], call=f) == 0
    assert f.calls[0] == ("POST", "/api/memory", {"scope": "pr-merge", "text": "fork PRs conflict"})
    assert f.calls[1] == ("GET", "/api/memory?scope=pr-merge&q=conflict&k=8", None)
    assert "fork PRs conflict" in capsys.readouterr().out
    f3 = Fake({"ok": True})
    assert main(["promote", "abc123", "--category", "pr-merge"], call=f3) == 0 and f3.calls == [("POST", "/api/memory/pr-merge/abc123/promote", {})]
    f2 = Fake({"worker": "Maya", "run_id": "w1"})
    main(["assign", "merge PR 7", "--category", "pr-merge"], call=f2)
    assert f2.calls[0][2]["category"] == "pr-merge"


def test_errors(capsys):
    assert main(["bogus"], call=Fake()) == 2
    assert main(["launch", "me/app"], call=Fake()) == 2  # --prompt is required

    def boom(m, p, b):
        raise RuntimeError("HTTP 404: no run r9")

    assert main(["run", "r9"], call=Fake(boom)) == 1
    assert "no run r9" in capsys.readouterr().err


def test_prune_posts_and_prints(capsys):
    f = Fake({"runs": 3, "events": 40, "feed": 0, "reports": 1})
    assert main(["prune", "--keep-days", "7"], call=f) == 0 and f.calls[-1] == ("POST", "/api/prune?keep_days=7", {})
    assert "runs=3" in capsys.readouterr().out
