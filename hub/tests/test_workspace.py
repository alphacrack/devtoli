import os
import stat
import subprocess
from pathlib import Path

import pytest

from app.workspace import Workspace, WorkspaceError

TEMPLATES = Path(__file__).resolve().parents[2] / "templates" / "repo"

FAKE_GH = '''#!/usr/bin/env python3
import os, sys, subprocess, pathlib
d = pathlib.Path(os.environ["GH_FAKE_DIR"]); args = sys.argv[1:]
with open(d / "gh-calls.log", "a") as f: f.write(" ".join(args) + "\\n")
cmd = " ".join(args[:2])
if cmd == "repo clone":
    sys.exit(subprocess.call(["git", "clone", "-q", os.environ["ORIGIN_PATH"], args[3]]))
if cmd == "repo view":
    if (d / "gh-visibility-fails").exists(): sys.exit(1)
    print("PUBLIC" if (d / "gh-public").exists() else "PRIVATE")
if cmd == "label list":
    if (d / "gh-labels-ok").exists(): print("\\n".join(["story", "agent:spec", "spec:ready", "agent:build", "agent:pr", "agent:blocked"]))
elif cmd == "secret list":
    if (d / "gh-secrets-ok").exists(): print("CLAUDE_CODE_OAUTH_TOKEN\\tUpdated 2026-10-20")
    if (d / "gh-secrets-key").exists(): print("ANTHROPIC_API_KEY\\tUpdated 2026-11-28")
elif cmd == "secret set":
    (d / f"gh-secret-{args[2]}").write_text(sys.stdin.read())
elif cmd == "pr create":
    print("https://github.com/me/app/pull/5")
'''


async def log(_: str) -> None:
    pass


@pytest.fixture
def origin(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=src, check=True, env=env)
    (src / "README.md").write_text("# app\n")
    subprocess.run(["git", "add", "-A"], cwd=src, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=src, check=True, env=env)
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True, env=env)
    return bare


@pytest.fixture
def ws(tmp_path, origin, monkeypatch):
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "AGENT_GH_PAT", "PHOENIX_ENDPOINT", "PHOENIX_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    env = {"GH_FAKE_DIR": str(tmp_path), "ORIGIN_PATH": str(origin),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    return Workspace(root=tmp_path / "ws", templates=TEMPLATES, gh_bin=str(gh), env=env, openspec=False)


@pytest.fixture
def calls(tmp_path):
    def read() -> str:
        p = tmp_path / "gh-calls.log"
        return p.read_text() if p.exists() else ""
    return read


def test_validate_and_paths(ws):
    assert ws.path_for("me/app") == ws.root / "me" / "app"
    for bad in ("../x", "me/../app", "me", "me/app/extra", "me/app;rm", "", "me/.."):
        with pytest.raises(ValueError):
            ws.validate_repo(bad)
    assert ws.validate_repo("Me-1/app.js_2") == "Me-1/app.js_2"
    assert Workspace.slugify("Add --json flag to Scan!") == "add-json-flag-to-scan"
    assert len(Workspace.slugify("x" * 100)) == 40 and Workspace.slugify("!!!") == "run"


async def test_clone_is_idempotent(ws, calls):
    p = await ws.clone("me/app", log)
    assert (p / ".git").exists() and (p / "README.md").exists()
    await ws.clone("me/app", log)
    assert calls().count("repo clone") == 1
    assert await ws.default_branch(p) == "main"


async def test_worktree_unique_and_diff_and_pr(ws):
    await ws.clone("me/app", log)
    p1, b1 = await ws.worktree_add("me/app", "Fix thing", log)
    p2, b2 = await ws.worktree_add("me/app", "Fix thing", log)
    assert p1 != p2 and b1 == "agent/fix-thing" and b2 == "agent/fix-thing-2"  # Review Focus 5
    assert p1 == ws.root / ".worktrees" / "me" / "app" / "fix-thing" and p2.name == "fix-thing-2"
    assert (await ws.diff(p1, "main"))["files"] == []
    (p1 / "new.txt").write_text("x\n")
    d = await ws.diff(p1, "main")
    assert d["files"] == ["new.txt"] and "+x" in d["patch"]  # uncommitted changes count
    assert await ws.commit_all(p1, "add new (#1)") is True
    assert await ws.commit_all(p1, "nothing") is False
    d = await ws.diff(p1, "main")
    assert d["files"] == ["new.txt"] and "+x" in d["patch"] and "new.txt" in d["stat"]
    url = await ws.push_and_pr(p1, "Fix thing", "Closes #1")
    assert url == "https://github.com/me/app/pull/5"
    await ws.worktree_remove(p1, branch=b1)
    assert not p1.exists()
    repo = ws.path_for("me/app")
    assert (await ws._run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{b1}"], cwd=repo, check=False))[0] == 0  # kept: it has commits
    await ws.worktree_remove(p2, branch=b2)
    assert (await ws._run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{b2}"], cwd=repo, check=False))[0] != 0  # deleted: nothing on it


async def test_diff_leaves_the_index_as_the_agent_left_it(ws):
    await ws.clone("me/app", log)
    p, _ = await ws.worktree_add("me/app", "Stage things", log)
    (p / "staged.txt").write_text("s\n")
    await ws._run(["git", "add", "staged.txt"], cwd=p)
    dotgit = p / ".git"  # a worktree's .git is a file naming its own git dir
    gitdir = Path(dotgit.read_text().split(":", 1)[1].strip())
    before = (gitdir / "index").read_bytes()
    d = await ws.diff(p, "main")
    assert (gitdir / "index").read_bytes() == before  # not even a stat refresh
    _, staged, _ = await ws._run(["git", "diff", "--cached", "--name-only"], cwd=p)
    assert staged.split() == ["staged.txt"]  # still staged afterwards
    assert d["files"] == ["staged.txt"] and "+s" in d["patch"] and d["uncommitted"] is True


async def test_diff_shows_untracked_files_without_adding_them(ws):
    await ws.clone("me/app", log)
    p, _ = await ws.worktree_add("me/app", "Untracked", log)
    (p / "sub").mkdir()
    (p / "sub" / "new file.txt").write_text("hello\n")
    (p / ".gitignore").write_text("ignored.log\n")
    (p / "ignored.log").write_text("noise\n")
    d = await ws.diff(p, "main")
    assert d["files"] == [".gitignore", "sub/new file.txt"]
    assert "+hello" in d["patch"] and "noise" not in d["patch"] and "sub/new file.txt" in d["stat"]
    _, status, _ = await ws._run(["git", "status", "--porcelain"], cwd=p)
    assert "?? sub/" in status and "A " not in status  # still untracked, no intent-to-add left behind


async def test_detect_stack_node_python_go(tmp_path):
    (tmp_path / "package.json").write_text('{"scripts":{"test":"vitest run","lint":"eslint .","build":"tsc"}}')
    s = Workspace.detect_stack(tmp_path)
    assert s["install"] == "npm ci" and s["test"] == "npm test" and s["lint"] == "npm run lint" and s["build"] == "npm run build"
    py = tmp_path / "py"
    py.mkdir()
    (py / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    assert Workspace.detect_stack(py)["test"] == "pytest" and Workspace.detect_stack(py)["install"] == "pip install -e ."
    go = tmp_path / "go"
    go.mkdir()
    (go / "go.mod").write_text("module x\n")
    assert Workspace.detect_stack(go)["test"] == "go test ./..."
    empty = tmp_path / "empty"
    empty.mkdir()
    assert Workspace.detect_stack(empty) == {"install": None, "test": None, "lint": None, "build": None, "ci_workflow": None}
    wf = tmp_path / ".github/workflows"
    wf.mkdir(parents=True)
    (wf / "release.yml").write_text("name: Release\non:\n  push:\n    tags: ['v*']\n")
    (wf / "ci.yml").write_text("name: Tests\non:\n  pull_request:\n")
    (wf / "agent-spec.yml").write_text("name: Agent · spec\non:\n  issues:\n")
    assert Workspace.detect_stack(tmp_path)["ci_workflow"] == "Tests"
    (wf / "main.yml").write_text('name: "CI"\non: [push, pull_request]\n')
    assert Workspace.detect_stack(tmp_path)["ci_workflow"] == "CI"


async def test_bootstrap_then_health_amber_and_idempotent(ws, calls, tmp_path):
    lines = []

    async def collect(s: str) -> None:
        lines.append(s)

    await ws.bootstrap("me/app", collect)
    p = ws.path_for("me/app")
    assert (p / "scripts/agent.sh").exists() and os.access(p / "scripts/agent.sh", os.X_OK)
    assert (p / ".github/workflows/agent-spec.yml").exists() and (p / ".claude/settings.json").exists()
    assert calls().count("label create") == 6 and "secret set" not in calls()
    assert "- Test:    (not detected" in (p / "CLAUDE.md").read_text()
    assert (await ws._run(["git", "branch", "--show-current"], cwd=p))[1].strip() == "devtoli/onboard"
    assert (await ws._run(["git", "status", "--porcelain"], cwd=p))[1].strip() == ""
    (p / "CLAUDE.md").write_text("# mine\n")
    await ws.bootstrap("me/app", collect)  # Review Focus 4: idempotent
    assert (p / "CLAUDE.md").read_text() == "# mine\n" and any(l.startswith("keep") for l in lines)
    assert (await ws._run(["git", "log", "--oneline"], cwd=p))[1].count("\n") == 2  # init + onboard; the operator's CLAUDE.md edit stays uncommitted
    (tmp_path / "gh-labels-ok").touch()
    (tmp_path / "gh-secrets-ok").touch()
    h = await ws.health("me/app")
    for k in ("cloned", "labels", "workflows", "agent_sh", "settings", "secrets", "claude_md"):
        assert h[k]["ok"] is True, (k, h[k])
    assert "label list --repo me/app --limit 500" in calls()  # gh caps at 30 labels by default
    assert h["claude_app"]["ok"] is None and h["ci_name"]["ok"] is False and h["pushed"]["ok"] is False
    assert "AGENT_GH_PAT" in h["secrets"]["detail"]
    assert h["score"] == "amber"


async def test_rebootstrap_keeps_user_work_and_branch(ws):
    await ws.bootstrap("me/app", log)
    p = ws.path_for("me/app")
    _, tip, _ = await ws._run(["git", "rev-parse", "devtoli/onboard"], cwd=p)
    await ws._run(["git", "checkout", "-q", "main"], cwd=p)
    (p / "wip.py").write_text("x = 1\n")  # what a stopped local run leaves behind
    (p / "README.md").write_text("# app, edited\n")
    await ws.bootstrap("me/app", log)  # switches back to devtoli/onboard; nothing new to write, the operator's files carry over
    assert (await ws._run(["git", "branch", "--show-current"], cwd=p))[1].strip() == "devtoli/onboard"
    assert (await ws._run(["git", "rev-parse", "devtoli/onboard"], cwd=p))[1] == tip  # not reset, nothing new committed
    status = (await ws._run(["git", "status", "--porcelain"], cwd=p))[1]
    assert "?? wip.py" in status and " M README.md" in status
    await ws._run(["git", "rm", "-q", "scripts/agent.sh"], cwd=p)
    await ws._run(["git", "commit", "-q", "-m", "drop agent.sh"], cwd=p)
    await ws.bootstrap("me/app", log)  # a re-added template file is committed; the operator's files are not
    assert (await ws._run(["git", "branch", "--show-current"], cwd=p))[1].strip() == "devtoli/onboard"
    assert (await ws._run(["git", "rev-parse", "devtoli/onboard"], cwd=p))[1] != tip
    _, shown, _ = await ws._run(["git", "show", "--stat", "--format=", "HEAD"], cwd=p)
    assert "scripts/agent.sh" in shown and "wip.py" not in shown and "README.md" not in shown
    status = (await ws._run(["git", "status", "--porcelain"], cwd=p))[1]
    assert "?? wip.py" in status and " M README.md" in status


async def test_bootstrap_aborts_when_switching_branch_would_clobber(ws):
    await ws.bootstrap("me/app", log)
    p = ws.path_for("me/app")
    await ws._run(["git", "checkout", "-q", "main"], cwd=p)
    (p / "CLAUDE.md").write_text("# untracked on main, tracked on devtoli/onboard\n")
    with pytest.raises(WorkspaceError, match="Commit or stash"):
        await ws.bootstrap("me/app", log)
    assert (await ws._run(["git", "branch", "--show-current"], cwd=p))[1].strip() == "main"
    assert (p / "CLAUDE.md").read_text().startswith("# untracked on main")


async def test_worktree_remove_refuses_paths_outside_worktrees(ws):
    p = await ws.clone("me/app", log)
    with pytest.raises(WorkspaceError, match="refusing"):
        await ws.worktree_remove(p)
    assert (p / ".git").exists() and (p / "README.md").exists()


async def test_health_pushed_sees_remote_after_merge(ws):
    await ws.bootstrap("me/app", log)
    p = ws.path_for("me/app")
    assert (await ws.health("me/app"))["pushed"]["ok"] is False
    _, sha, _ = await ws._run(["git", "rev-parse", "devtoli/onboard"], cwd=p)
    await ws._run(["git", "push", "-q", "origin", "devtoli/onboard"], cwd=p)  # the branch is on the remote; origin/main unchanged
    # Merge "on GitHub": move main on the bare origin without this clone knowing
    await ws._run(["git", "--git-dir", ws.env["ORIGIN_PATH"], "update-ref", "refs/heads/main", sha.strip()])
    assert (await ws.health("me/app"))["pushed"]["ok"] is True  # health fetches before looking at origin/main


async def test_health_grey_when_not_cloned(ws):
    h = await ws.health("me/other")
    assert h["cloned"]["ok"] is False and h["score"] == "grey"


async def test_health_claude_md_placeholders_and_missing_labels(ws):
    await ws.bootstrap("me/app", log)
    h = await ws.health("me/app")
    assert h["labels"]["ok"] is False and h["secrets"]["ok"] is False
    assert "CLAUDE_CODE_OAUTH_TOKEN" in h["secrets"]["detail"] and "ANTHROPIC_API_KEY" in h["secrets"]["detail"]
    assert h["claude_md"]["ok"] is False and "placeholder" in h["claude_md"]["detail"]


async def test_health_accepts_an_api_key_as_the_claude_credential(ws, tmp_path):
    await ws.bootstrap("me/app", log)
    (tmp_path / "gh-secrets-key").touch()
    h = await ws.health("me/app")
    assert h["secrets"]["ok"] is True and h["secrets"]["detail"].startswith("ANTHROPIC_API_KEY set")


async def test_bootstrap_copies_an_api_key_like_the_token(ws, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-not-real")
    ws.secrets_to_public = True  # whatever visibility the fake gh reports
    await ws.bootstrap("me/app", log)
    assert (tmp_path / "gh-secret-ANTHROPIC_API_KEY").read_text() == "sk-ant-api03-not-real"
    assert not (tmp_path / "gh-secret-CLAUDE_CODE_OAUTH_TOKEN").exists()


async def test_bootstrap_fills_claude_md_and_ci_name(ws):
    p = await ws.clone("me/app", log)
    (p / "package.json").write_text('{"scripts":{"test":"jest"}}')
    wf = p / ".github/workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text("name: Node CI\non: [pull_request]\n")
    await ws.bootstrap("me/app", log)
    md = (p / "CLAUDE.md").read_text()
    assert "- Install: `npm ci`" in md and "- Test:    `npm test`" in md and "<!-- or pip" not in md
    assert 'workflows: ["Node CI"]' in (p / ".github/workflows/agent-ci-triage.yml").read_text()
    h = await ws.health("me/app")
    assert h["ci_name"]["ok"] is True


async def test_bootstrap_sets_secrets_from_env_via_stdin(ws, calls, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-1")
    await ws.bootstrap("me/app", log)
    assert "secret set CLAUDE_CODE_OAUTH_TOKEN --repo me/app" in calls() and "tok-1" not in calls()
    assert (tmp_path / "gh-secret-CLAUDE_CODE_OAUTH_TOKEN").read_text() == "tok-1"


async def test_bootstrap_can_skip_secret_writes(ws, calls, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-1")
    ws.set_secrets = False
    lines = []

    async def collect(s):
        lines.append(s)

    await ws.bootstrap("me/app", collect)
    assert "secret set" not in calls() and any("secrets skipped" in l for l in lines)
    assert calls().count("label create") == 6  # everything else still happens


async def test_bootstrap_commits_files_generated_by_openspec(ws, tmp_path):
    npx = tmp_path / "npx"
    npx.write_text("#!/usr/bin/env python3\nimport pathlib\npathlib.Path('openspec').mkdir(exist_ok=True)\npathlib.Path('openspec/README.md').write_text('spec')\npathlib.Path('.claude/commands').mkdir(parents=True, exist_ok=True)\npathlib.Path('.claude/commands/opsx.md').write_text('cmd')\n")
    npx.chmod(npx.stat().st_mode | stat.S_IEXEC)
    ws.openspec = True
    ws.npx_bin = str(npx)
    await ws.bootstrap("me/app", log)
    p = ws.path_for("me/app")
    _, shown, _ = await ws._run(["git", "show", "--stat", "--format=", "HEAD"], cwd=p)
    assert "openspec/README.md" in shown and ".claude/commands/opsx.md" in shown
    assert (await ws._run(["git", "status", "--porcelain"], cwd=p))[1].strip() == ""


async def test_run_raises_workspace_error(ws, tmp_path):
    with pytest.raises(WorkspaceError, match="git"):
        await ws._run(["git", "rev-parse", "--verify", "nope"], cwd=tmp_path)


def test_template_permissions_are_guarded():
    """What every onboarded repo (and this repo) gets: agents may test, commit locally and read GitHub; they may not push,
    merge, close, touch secrets or CI, or fetch arbitrary URLs. Never a blanket allow and never a bypass default."""
    import json
    for path in (TEMPLATES / ".claude" / "settings.json", TEMPLATES.parents[1] / ".claude" / "settings.json"):
        perms = json.loads(path.read_text())["permissions"]
        allow, deny = set(perms["allow"]), set(perms["deny"])
        assert "defaultMode" not in perms, path
        for a in ("Bash(git add *)", "Bash(git commit *)", "Bash(git diff *)", "Bash(gh pr list *)", "Bash(gh pr view *)", "Bash(gh pr diff *)",
                  "Bash(gh pr checks *)", "Bash(gh issue view *)", "Bash(gh run view *)", "Bash(pytest *)"):
            assert a in allow, a
        for d in ("Bash(git push *)", "Bash(gh pr merge *)", "Bash(gh pr close *)", "Bash(gh repo delete *)", "Bash(gh secret *)", "Bash(gh api *)",
                  "Bash(curl *)", "Edit(./.github/**)", "Read(./.env)",
                  # what would let an agent publish text, reach another host, read a credential or loosen its own rules
                  "Bash(gh pr comment *)", "Bash(gh issue comment *)", "Bash(gh pr review *)", "Bash(git fetch *)", "Bash(git config *)", "Bash(git -c *)",
                  "Bash(git diff --no-index *)", "Bash(git * --output=*)", "Read(//proc/**)", "Read(~/.ssh/**)", "Read(~/.config/gh/**)",
                  "Edit(./.claude/**)", "Write(./.claude/**)", "Edit(./.git/**)"):
            assert d in deny, d
        assert not {"Bash", "Bash(gh *)", "Bash(git *)", "Bash(*)", "WebFetch"} & allow, path  # never blanket access
        # no entry that runs or reads anything it is pointed at: these make a deny list decoration (find -exec, cat ~/.ssh/…)
        assert not {"Bash(find *)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(grep *)", "Bash(rg *)", "Bash(xargs *)", "Bash(sh *)",
                    "Bash(bash *)", "Bash(env *)", "Bash(python *)", "Bash(node *)"} & allow, path
        assert not allow & deny, allow & deny


async def test_bootstrap_never_copies_credentials_to_a_public_repo(ws, calls, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-1")
    (tmp_path / "gh-public").touch()
    lines: list[str] = []

    async def keep(line: str) -> None:
        lines.append(line)

    await ws.bootstrap("me/app", keep)
    assert "secret set" not in calls() and not (tmp_path / "gh-secret-CLAUDE_CODE_OAUTH_TOKEN").exists()
    skipped = next(l for l in lines if l.startswith("secrets skipped"))
    assert "me/app is public" in skipped and "gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo me/app" in skipped
    # GitHub would not say what the repo is: treated like a public one
    (tmp_path / "gh-public").unlink()
    (tmp_path / "gh-visibility-fails").touch()
    assert await ws.visibility("me/app") == ""
    await ws.bootstrap("me/app", keep)
    assert "secret set" not in calls()


async def test_bootstrap_copies_credentials_to_a_public_repo_only_when_told_to(ws, calls, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-1")
    (tmp_path / "gh-public").touch()
    ws.secrets_to_public = True  # DEVTOLI_ONBOARD_SECRETS=public
    await ws.bootstrap("me/app", log)
    assert (tmp_path / "gh-secret-CLAUDE_CODE_OAUTH_TOKEN").read_text() == "tok-1"

