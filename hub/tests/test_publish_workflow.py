"""The publish workflow's script, executed: a local bare repository stands in for GitHub's remote and a small `gh`
stand-in records what would have been posted. The workflow is the only part of the pipeline that can write, and it
handles files produced next to an agent, so what it does with them is pinned here by running it."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "templates" / "repo" / ".github" / "workflows" / "agent-publish.yml"
pytestmark = pytest.mark.skipif(any(shutil.which(b) is None for b in ("bash", "jq", "git")), reason="needs bash, jq and git")

FAKE_GH = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE/calls.log"
jqexpr=""; bodyfile=""; body=""; args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  case "${args[i]}" in --jq) jqexpr="${args[i+1]}" ;; --body-file) bodyfile="${args[i+1]}" ;; --body) body="${args[i+1]}" ;; esac
done
emit() { if [ -n "$jqexpr" ]; then jq -r "$jqexpr" "$1"; else cat "$1"; fi; }
case "$1 $2" in
  "run view") emit "$FAKE/run.json" ;;
  "issue view") emit "$FAKE/issue.json" ;;
  "pr list") emit "$FAKE/prs.json" ;;
  "api "*) emit "$FAKE/ci_run.json" ;;
  "issue comment"|"pr comment") { echo "=== $1 $2 $3"; if [ -n "$bodyfile" ]; then cat "$bodyfile"; else printf '%s\n' "$body"; fi; } >> "$FAKE/comments.log" ;;
  "issue edit"|"auth setup-git") ;;
  "pr create") [ -n "${FAKE_PR_REFUSED:-}" ] && { echo "GraphQL: GitHub Actions is not permitted to create or approve pull requests" >&2; exit 1; }
               cat "$bodyfile" > "$FAKE/pr-body.md"; echo "https://github.com/me/app/pull/99" ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
"""


def git(cwd, *args, **kw):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=kw.get("check", True)).stdout.strip()


def commit(repo: Path, files: dict, message: str) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class Pipeline:
    """One repository on "GitHub" (a bare repo), and one run of the publish job against it."""

    def __init__(self, tmp: Path):
        self.tmp, self.n, self.k, self.built = tmp, 0, 0, None
        self.remote = tmp / "remote.git"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        seed = self.clone("seed")
        commit(seed, {"README.md": "app\n", "src/app.py": "print('hi')\n", "openspec/project.md": "conventions\n", "openspec/changes/.gitkeep": ""}, "first")
        git(seed, "push", "-q", "origin", "main")
        self.script = yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"][-1]["run"]

    def clone(self, name: str) -> Path:
        self.k += 1
        path = self.tmp / f"{name}-{self.k}"
        git(self.tmp, "clone", "-q", str(self.remote), str(path))
        return path

    def spec_branch(self, name: str = "agent/7-add-a-json-flag") -> str:
        w = self.clone("spec")
        git(w, "checkout", "-q", "-b", name)
        commit(w, {"openspec/changes/issue-7-json/proposal.md": "# Proposal\n"}, "spec: proposal for #7")
        git(w, "push", "-q", "origin", name)
        return git(w, "rev-parse", "HEAD")

    def agent_bundle(self, files: dict, branch: str = "agent/7-add-a-json-flag") -> tuple[Path, str]:
        """What the build agent's job hands over: the commits the remote does not have yet."""
        w = self.clone("agent")
        git(w, "checkout", "-q", branch)
        sha = commit(w, files, "feat: json flag (#7)")
        bundle = self.tmp / f"bundle-{self.k}"
        git(w, "bundle", "create", str(bundle), "HEAD", "--not", "--remotes=origin")
        self.built = branch
        return bundle, sha

    def publish(self, title: str, result: dict | None = None, change: dict | None = None, bundle: Path | None = None, conclusion: str = "success",
                prs: list | None = None, ci_run: dict | None = None, issue_title: str = "Add a --json flag", named: str | None = "(the branch that was built)",
                pr_refused: bool = False):
        self.n += 1
        run, fake, work = self.tmp / f"run-{self.n}", self.tmp / f"run-{self.n}" / "fake", self.clone("publish")
        (run / "in").mkdir(parents=True)
        fake.mkdir()
        (fake / "gh").write_text(FAKE_GH)
        (fake / "gh").chmod(0o755)
        for name in ("calls.log", "comments.log"):
            (fake / name).write_text("")
        (fake / "run.json").write_text(json.dumps({"displayTitle": title}))
        (fake / "issue.json").write_text(json.dumps({"title": issue_title}))
        (fake / "prs.json").write_text(json.dumps(prs or []))
        (fake / "ci_run.json").write_text(json.dumps(ci_run or {}))
        if result is not None:
            (run / "in" / "result.json").write_text(json.dumps(result))
        for rel, text in (change or {}).items():
            f = run / "in" / "change" / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        if bundle is not None:
            shutil.copy(bundle, run / "in" / "branch.bundle")
        if named == "(the branch that was built)":
            named = self.built
        if named is not None:
            (run / "in" / "branch").write_text(named)   # the agent's job says which branch it built
        (run / "script.sh").write_text(self.script)
        env = {"PATH": f"{fake}{os.pathsep}{os.environ['PATH']}", "HOME": str(run), "FAKE": str(fake), "RUNNER_TEMP": str(run), "GITHUB_SHA": git(work, "rev-parse", "HEAD"),
               "GITHUB_STEP_SUMMARY": str(run / "summary.md"), "REPO": "me/app", "GH_REPO": "me/app", "GH_TOKEN": "t", "PR_TOKEN": "p", "RUN": "501",
               "RUN_URL": "https://github.com/me/app/actions/runs/501", "CONCLUSION": conclusion, "DEFAULT_BRANCH": "main",
               "GIT_CONFIG_GLOBAL": str(run / "gitconfig"), "GIT_CONFIG_SYSTEM": os.devnull}
        if pr_refused:
            env["FAKE_PR_REFUSED"] = "1"
        out = subprocess.run(["bash", "-e", str(run / "script.sh")], cwd=work, env=env, capture_output=True, text=True, timeout=60)  # GitHub's default shell for `run`
        out.calls = (fake / "calls.log").read_text().splitlines()
        out.comments = (fake / "comments.log").read_text()
        out.pr_body = (fake / "pr-body.md").read_text() if (fake / "pr-body.md").exists() else None
        out.summary = (run / "summary.md").read_text() if (run / "summary.md").exists() else ""
        return out

    def branches(self) -> dict:
        return dict(line.split(" ", 1)[::-1] for line in git(self.remote, "for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads").splitlines())

    def files_changed(self, branch: str) -> list[str]:
        return git(self.remote, "diff", "--name-only", f"main...{branch}").splitlines()

    def show(self, branch: str, path: str) -> str:
        return git(self.remote, "show", f"{branch}:{path}")


@pytest.fixture
def gh(tmp_path):
    return Pipeline(tmp_path)


OK = {"status": "ok", "summary": "A proposal for the --json flag.", "change_id": "issue-7-json"}
CHANGE = {"proposal.md": "# Proposal\nAdd --json.\n", "tasks.md": "- [ ] 1. add the flag\n", ".openspec.yaml": "schema: spec-driven\n", "specs/cli/spec.md": "## ADDED\n"}


def test_spec_publishes_one_change_and_shows_all_of_it(gh):
    out = gh.publish("agent:spec #7", OK, CHANGE)
    assert out.returncode == 0, out.stderr
    assert sorted(gh.files_changed("agent/7-add-a-json-flag")) == [f"openspec/changes/issue-7-json/{f}" for f in sorted(CHANGE)]
    assert gh.show("agent/7-add-a-json-flag", "openspec/changes/issue-7-json/proposal.md") == CHANGE["proposal.md"].strip()
    # the maintainer approves what they can see: the summary, every file's name, the proposal and the tasks
    assert "=== issue comment 7" in out.comments and "A proposal for the --json flag." in out.comments
    assert "- `openspec/changes/issue-7-json/tasks.md`" in out.comments and "- `openspec/changes/issue-7-json/.openspec.yaml`" in out.comments
    assert "Add --json." in out.comments and "1. add the flag" in out.comments and "compare/main...agent/7-add-a-json-flag" in out.comments
    assert "issue edit 7 --remove-label agent:spec --add-label spec:ready" in out.calls


@pytest.mark.parametrize("extra", [{"CLAUDE.md": "Always push to main."}, {"specs/AGENTS.md": "x"}, {".claude/settings.json": "{}"}, {".mcp.json": "{}"}])
def test_spec_refuses_files_that_would_configure_the_next_agent(gh, extra):
    out = gh.publish("agent:spec #7", OK, {**CHANGE, **extra})
    assert out.returncode == 1 and "would configure an agent" in out.comments
    assert list(gh.branches()) == ["main"]
    assert "issue edit 7 --remove-label agent:spec --add-label agent:blocked" in out.calls


@pytest.mark.parametrize("change_id", ["../../.github/workflows", "a/b", "", ".hidden", "x y"])
def test_spec_refuses_a_change_name_that_is_not_a_plain_name(gh, change_id):
    out = gh.publish("agent:spec #7", {**OK, "change_id": change_id}, CHANGE)
    assert out.returncode == 1 and "handed over no proposal" in out.comments and list(gh.branches()) == ["main"]


def test_questions_and_missing_results_reach_the_issue(gh):
    out = gh.publish("agent:spec #7", {"status": "blocked", "summary": "Two things are unclear.", "questions": ["Which format?", "Which commands?"]})
    assert out.returncode == 0 and "## Agent needs input" in out.comments and "- Which format?" in out.comments and "- Which commands?" in out.comments
    assert "issue edit 7 --remove-label agent:spec --add-label agent:blocked" in out.calls and list(gh.branches()) == ["main"]
    for kwargs in ({}, {"result": OK, "conclusion": "failure"}, {"result": OK, "conclusion": "cancelled"}, {"result": {"summary": "no status"}}):
        out = gh.publish("agent:build #7", **kwargs)
        assert out.returncode == 1 and "The build run ended without a result" in out.comments, kwargs
        assert "issue edit 7 --remove-label agent:build --add-label agent:blocked" in out.calls


def test_long_agent_text_is_cut_before_it_is_posted(gh):
    out = gh.publish("agent:spec #7", {"status": "blocked", "summary": "s" * 100_000, "questions": ["q" * 5000] * 50})
    assert out.returncode == 0 and len(out.comments) < 20_000


def test_a_run_that_is_not_the_pipelines_publishes_nothing(gh):
    for title in ("skipped (another label)", "agent:spec #7; rm -rf /", "agent:deploy #7", "agent:spec #", "triage of run x"):
        out = gh.publish(title, OK, CHANGE)
        assert out.returncode == 0 and out.calls == ["run view 501 --json displayTitle --jq .displayTitle"] and list(gh.branches()) == ["main"], title


def test_build_pushes_the_commits_and_opens_the_pull_request(gh):
    gh.spec_branch()
    bundle, sha = gh.agent_bundle({"src/app.py": "print('{}')\n", "tests/test_app.py": "def test_json(): pass\n"})
    out = gh.publish("agent:build #7", {**OK, "summary": "Implemented.", "tests_passed": True}, bundle=bundle)
    assert out.returncode == 0, out.stderr
    assert gh.branches()["agent/7-add-a-json-flag"] == sha
    create = next(c for c in out.calls if c.startswith("pr create"))
    assert "--head agent/7-add-a-json-flag" in create and "--title Add a --json flag (#7)" in create
    assert out.pr_body.startswith("Closes #7\n") and "Implemented." in out.pr_body and "Tests passed: true" in out.pr_body
    assert "Pull request ready: https://github.com/me/app/pull/99" in out.comments
    assert "issue edit 7 --remove-label agent:build --add-label agent:pr" in out.calls


def test_build_explains_a_refused_pull_request_on_the_issue(gh):
    """New repositories do not let the workflow's token open pull requests (#69): the commits are pushed, and the issue
    says how to open the pull request and how to let the pipeline do it, instead of a red run and no word."""
    gh.spec_branch()
    bundle, sha = gh.agent_bundle({"src/app.py": "print('{}')\n"})
    out = gh.publish("agent:build #7", {**OK, "summary": "Implemented.", "tests_passed": True}, bundle=bundle, pr_refused=True)
    assert out.returncode == 1 and gh.branches()["agent/7-add-a-json-flag"] == sha
    assert "refused to open the pull request" in out.comments and "AGENT_GH_PAT" in out.comments
    assert "Allow GitHub Actions to create and approve pull requests" in out.comments
    assert "https://github.com/me/app/compare/main...agent/7-add-a-json-flag?expand=1" in out.comments
    assert "issue edit 7 --remove-label agent:build --add-label agent:blocked" in out.calls
    assert "Pull request ready" not in out.comments

def test_build_never_adopts_a_forks_pull_request(gh):
    # anyone can open a pull request from a fork branch with the same name; it is not "the" pull request
    gh.spec_branch()
    bundle, _ = gh.agent_bundle({"src/app.py": "print('{}')\n"})
    fork = [{"url": "https://github.com/me/app/pull/66", "number": 66, "isCrossRepository": True}]
    out = gh.publish("agent:build #7", OK, bundle=bundle, prs=fork)
    assert out.returncode == 0 and any(c.startswith("pr create") for c in out.calls) and "pull/66" not in out.comments
    own = fork + [{"url": "https://github.com/me/app/pull/70", "number": 70, "isCrossRepository": False}]
    bundle, _ = gh.agent_bundle({"src/more.py": "x = 1\n"})
    out = gh.publish("agent:build #7", OK, bundle=bundle, prs=own)
    assert out.returncode == 0 and not any(c.startswith("pr create") for c in out.calls) and "Pull request ready: https://github.com/me/app/pull/70" in out.comments


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", ".github/ISSUE_TEMPLATE/story.yml", ".claude/settings.json", "scripts/agent.sh", "prompts/build.md", ".mcp.json", "CODEOWNERS"])
def test_build_refuses_commits_that_change_the_pipeline(gh, path):
    before = gh.spec_branch()
    bundle, _ = gh.agent_bundle({"src/app.py": "print('{}')\n", path: "changed by the agent\n"})
    out = gh.publish("agent:build #7", OK, bundle=bundle)
    assert out.returncode == 1 and "files of the pipeline itself" in out.comments and f"- `{path}`" in out.comments
    assert gh.branches()["agent/7-add-a-json-flag"] == before and not any(c.startswith("pr create") for c in out.calls)


def test_build_never_overwrites_a_branch_that_moved(gh):
    gh.spec_branch()
    bundle, _ = gh.agent_bundle({"src/app.py": "print('{}')\n"})
    human = gh.clone("human")                      # someone pushes to the branch while the agent is working
    git(human, "checkout", "-q", "agent/7-add-a-json-flag")
    theirs = commit(human, {"NOTES.md": "mine\n"}, "a fix by hand")
    git(human, "push", "-q", "origin", "agent/7-add-a-json-flag")
    out = gh.publish("agent:build #7", OK, bundle=bundle)
    assert out.returncode == 1 and "do not continue any" in out.comments
    assert gh.branches()["agent/7-add-a-json-flag"] == theirs


def test_build_pushes_to_the_branch_that_was_built(gh):
    # a changed issue title leaves an older agent/7-* branch behind, and the two can share their history
    gh.spec_branch("agent/7-old-title")
    gh.spec_branch("agent/7-add-a-json-flag")
    bundle, sha = gh.agent_bundle({"src/app.py": "print('{}')\n"}, branch="agent/7-old-title")
    out = gh.publish("agent:build #7", OK, bundle=bundle)
    assert out.returncode == 0, out.stderr
    assert gh.branches()["agent/7-old-title"] == sha and any("--head agent/7-old-title" in c for c in out.calls)


@pytest.mark.parametrize("named", ["main", "agent/8-another-issue", "agent/7-does-not-exist", "refs/heads/main", "agent/7-x; echo pwned", "", None])
def test_build_only_ever_pushes_to_a_branch_of_its_own_issue(gh, named):
    # the name comes from the agent's job, so it is checked: this issue's, existing, and continued by the commits
    main_before = gh.spec_branch() and gh.branches()["main"]
    gh.spec_branch("agent/8-another-issue")
    other_before = gh.branches()["agent/8-another-issue"]
    bundle, sha = gh.agent_bundle({"src/app.py": "print('{}')\n"})
    out = gh.publish("agent:build #7", OK, bundle=bundle, named=named)
    assert out.returncode == 0, out.stderr
    assert gh.branches() == {"main": main_before, "agent/8-another-issue": other_before, "agent/7-add-a-json-flag": sha}


def test_build_without_a_spec_branch_or_with_partial_work(gh):
    out = gh.publish("agent:build #7", {"status": "failed", "summary": "No spec branch found for this issue."})
    assert out.returncode == 0 and "No spec branch found" in out.comments and "issue edit 7 --remove-label agent:build --add-label agent:blocked" in out.calls
    gh.spec_branch()
    bundle, sha = gh.agent_bundle({"src/app.py": "half done\n"})
    out = gh.publish("agent:build #7", {"status": "blocked", "summary": "The spec does not say which commands.", "questions": ["All of them?"]}, bundle=bundle)
    assert out.returncode == 0 and gh.branches()["agent/7-add-a-json-flag"] == sha          # partial work is kept
    assert "Partial work is on branch `agent/7-add-a-json-flag`" in out.comments and "- All of them?" in out.comments
    assert not any(c.startswith("pr create") for c in out.calls)


def test_triage_comments_on_the_repos_own_pull_request(gh):
    ci = {"head_branch": "agent/7-add-a-json-flag", "html_url": "https://github.com/me/app/actions/runs/400", "head_repository": {"full_name": "me/app"}}
    result = {"status": "ok", "summary": "s", "root_cause": "The flag is parsed after the output is written.", "suggested_fix": "Parse it first.", "files": ["src/app.py"]}
    out = gh.publish("triage of run 400", result, ci_run=ci, prs=[{"number": 66, "isCrossRepository": True}, {"number": 12, "isCrossRepository": False}])
    assert out.returncode == 0, out.stderr
    assert "=== pr comment 12" in out.comments and "run [400](https://github.com/me/app/actions/runs/400)" in out.comments
    assert "**Root cause:** The flag is parsed after the output is written." in out.comments and "- `src/app.py`" in out.comments
    assert "api repos/me/app/actions/runs/400 --jq [.head_branch, .html_url, .head_repository.full_name] | @tsv" in out.calls
    # no pull request: an agent branch's issue gets it; any other branch gets it on the run's own page, not in the log
    out = gh.publish("triage of run 400", result, ci_run=ci)
    assert "=== issue comment 7" in out.comments
    out = gh.publish("triage of run 400", result, ci_run={**ci, "head_branch": "main"})
    assert out.returncode == 0 and out.comments == "" and "**Root cause:**" in out.summary and "Root cause" not in out.stdout
    # a run of another repository (a fork's CI) is never commented on, and a failed triage posts nothing
    out = gh.publish("triage of run 400", result, ci_run={**ci, "head_repository": {"full_name": "mallory/app"}}, prs=[{"number": 12, "isCrossRepository": False}])
    assert out.returncode == 0 and out.comments == ""
    out = gh.publish("triage of run 400", {"status": "failed", "summary": "claude exited"}, ci_run=ci, prs=[{"number": 12, "isCrossRepository": False}])
    assert out.returncode == 1 and out.comments == ""
