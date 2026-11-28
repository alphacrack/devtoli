"""In-memory stand-ins so the cockpit works before you add a token (DEVTOLI_DEMO=1 or no GITHUB_TOKEN):
a fake GitHub, a runner that replays a canned Claude Code transcript, and a workspace that pretends to clone."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .github import STAGES, TRANSITIONS
from .runner import Runner
from .store import now
from .workspace import Workspace
from .paths import setting_dir

TEMPLATES = Path(__file__).resolve().parents[2] / "templates" / "repo"


def _ago(h: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=h)).isoformat()


SPEC_COMMENT = """## Spec ready for review

Adds a `--format sarif` option that emits SARIF 2.1.0 with `helpUri` per rule. The text and JSON formats are unchanged. Riskiest decision: rule help URIs come from the rule registry, so rules without docs get the generic rules page.

Proposal: `openspec/changes/issue-131-sarif-help-uris/proposal.md` on branch `agent/131-emit-sarif-with-rule-help-uris`.

Approve by adding the label **agent:build** (devtoli button, or tell Hermes "approve 131")."""

BLOCKED_COMMENT = """## Agent needs input

The story says "step 2 of the wizard" but the current wizard has a single step.
- Should step 2 collect the billing contact, the technical contact, or both?
- Is the tenant slug editable after step 1?

Answer in a comment, then re-add the label **agent:spec**."""


class DemoGitHub:
    def __init__(self) -> None:
        self._repos = ["acme/iac-scanner", "acme/bastion-web", "acme/cdk-nag-extension"]
        self._issues = [
            dict(repo="acme/iac-scanner", number=131, title="Emit SARIF with rule help URIs", labels=["story", "spec:ready"], hours=1,
                 body="### Story\n\nAs a security engineer, I want SARIF output with help URIs, so that GitHub code scanning links each finding to its rule docs.\n\n### Acceptance criteria\n\n- [ ] Given `--format sarif`, when a scan finds issues, then the output validates against SARIF 2.1.0\n- [ ] Given a rule with docs, when it fires, then `helpUri` points at the rule page",
                 comments=[dict(author="github-actions[bot]", body=SPEC_COMMENT, hours=1)]),
            dict(repo="acme/iac-scanner", number=128, title="MCP server mode: stream findings", labels=["story", "agent:build"], hours=0.5),
            dict(repo="acme/iac-scanner", number=124, title="Support CDK v2 assets in scanner", labels=["story", "agent:pr"], hours=5),
            dict(repo="acme/bastion-web", number=57, title="Tenant onboarding wizard step 2", labels=["story", "agent:blocked"], hours=20,
                 comments=[dict(author="github-actions[bot]", body=BLOCKED_COMMENT, hours=20)]),
            dict(repo="acme/bastion-web", number=59, title="Tag-coverage report below 80% warning", labels=["story"], hours=30),
            dict(repo="acme/bastion-web", number=60, title="Rotate bootstrap roles for prod accounts", labels=["story", "agent:spec"], hours=0.2),
            dict(repo="acme/bastion-web", number=48, title="Dark mode flicker on first paint", labels=["bug"], hours=70),
        ]
        self._pulls = [
            dict(repo="acme/iac-scanner", number=132, title="Support CDK v2 assets in scanner (#124)", author="devtoli-agent", head="agent/124-support-cdk-v2-assets", base="main", isDraft=False, hours=5),
            dict(repo="acme/bastion-web", number=61, title="Bump aws-cdk-lib to 2.240", author="renovate[bot]", head="renovate/aws-cdk", base="main", isDraft=False, hours=50),
        ]
        self._runs = [
            dict(repo="acme/iac-scanner", id=9821, name="CI", status="completed", conclusion="success", branch="agent/124-support-cdk-v2-assets", event="pull_request", hours=4.5),
            dict(repo="acme/iac-scanner", id=9830, name="Agent · build", status="in_progress", conclusion=None, branch="agent/128-mcp-server-mode", event="issues", hours=0),
            dict(repo="acme/bastion-web", id=4410, name="CI", status="completed", conclusion="failure", branch="renovate/aws-cdk", event="pull_request", hours=49),
            dict(repo="acme/bastion-web", id=4415, name="Agent · spec", status="in_progress", conclusion=None, branch="agent/60-rotate-bootstrap-roles", event="issues", hours=0),
        ]

    async def repos(self):
        return self._repos

    def _issue(self, i):
        stage = next((STAGES[l] for l in i["labels"] if l in STAGES), None)
        return {"repo": i["repo"], "number": i["number"], "title": i["title"], "labels": list(i["labels"]), "stage": stage,
                "assignee": None, "updated": _ago(i["hours"]), "url": f"https://github.com/{i['repo']}/issues/{i['number']}", "isStory": "story" in i["labels"]}

    async def all_issues(self):
        return [self._issue(i) for i in self._issues]

    async def issues(self, repo, state="open"):
        return [self._issue(i) for i in self._issues if i["repo"] == repo]

    async def create_issue(self, repo, title, body, labels):
        number = max(i["number"] for i in self._issues) + 1
        i = dict(repo=repo, number=number, title=title, labels=list(labels), hours=0, body=body, comments=[])
        self._issues.insert(0, i)
        if repo not in self._repos:
            self._repos.append(repo)
        return {**self._issue(i), "body": body}

    async def issue(self, repo, number):
        for i in self._issues:
            if i["repo"] == repo and i["number"] == number:
                out = self._issue(i)
                out["body"] = i.get("body", "")
                out["comments"] = [{"author": c["author"], "body": c["body"], "created": _ago(c["hours"]), "url": out["url"] + "#issuecomment-1"} for c in i.get("comments", [])]
                return out
        raise RuntimeError(f"{repo}#{number} not found")

    async def transition(self, repo, number, decision, reason=""):
        remove, add = TRANSITIONS[decision]
        for i in self._issues:
            if i["repo"] == repo and i["number"] == number:
                i["labels"] = [l for l in i["labels"] if l not in remove] + [l for l in add if l not in i["labels"]]
                i["hours"] = 0
                return {"repo": repo, "number": number, "decision": decision, "removed": remove, "added": add}
        raise RuntimeError(f"{repo}#{number} not found")

    async def all_pulls(self):
        return [{**p, "agent": p["head"].startswith("agent/"), "updated": _ago(p["hours"]), "url": f"https://github.com/{p['repo']}/pull/{p['number']}"} for p in self._pulls]

    async def all_runs(self):
        return [{**r, "updated": _ago(r["hours"]), "url": f"https://github.com/{r['repo']}/actions/runs/{r['id']}"} for r in self._runs]

    async def aclose(self):
        pass


# ---------- runner ----------
DEMO_REPLIES = (   # (a pattern for the question, the answer); the answers describe the demo data above
    (r"\bwait|\bneeds? me\b|\binbox\b",
     "Three things are waiting on you. The spec for iac-scanner 131, SARIF output with rule help links, is ready for you to approve. "
     "The agent on bastion-web 57 stopped with a question about step two of the tenant wizard. And pull request 132 on iac-scanner, "
     "CDK v2 assets, is open for review. CI also failed on bastion-web's renovate branch; that one can wait."),
    (r"\bci\b|\bfail|\bbuild broke|\bred\b",
     "The last failure is CI on bastion-web pull request 61, the renovate update of aws-cdk-lib to 2.240. It is a dependency update, "
     "not your code. I can hand it to a worker to find what the new version broke, or you can close it and wait for the next release."),
    (r"\bprs?\b|\bpull requests?\b",
     "Two pull requests are open. On iac-scanner, 132 adds CDK v2 assets to the scanner; the pipeline opened it for issue 124, "
     "its checks are green and it waits for your review. On bastion-web, 61 is renovate's update of aws-cdk-lib, and its CI failed."),
)
DEMO_FALLBACK = ("This is demo mode, so I answer from a script and nothing leaves your machine. Try one of the three questions above, "
                 "or launch an agent to watch a scripted run. With your own Claude login I answer from your real repos and hand larger jobs to a named worker.")


def demo_reply(question: str) -> str:
    for pattern, answer in DEMO_REPLIES:
        if re.search(pattern, question, re.I):
            return answer
    return DEMO_FALLBACK


def demo_transcript(run: dict, sid: str) -> list[tuple[str, dict]]:
    init = ("system", {"subtype": "init", "session_id": sid, "model": run.get("model") or "claude-sonnet-5-5", "cwd": run.get("cwd"),
                       "permissionMode": run.get("permission_mode") or "acceptEdits", "tools": 14})
    if run.get("kind") == "chat":   # the front desk talks; it does not play the coding agent's transcript, follow-ups included
        text = demo_reply(run.get("title") or "")
        return [init, ("assistant", {"blocks": [{"type": "text", "text": text}]}),
                ("result", {"subtype": "success", "is_error": False, "result": text, "session_id": sid, "total_cost_usd": 0.012, "num_turns": 1, "duration_ms": 3000})]
    if run.get("resume_session"):
        return [
            init,
            ("assistant", {"blocks": [{"type": "text", "text": f"Continuing in the same session: {run.get('prompt', '')[:120]}"},
                                      {"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": "pytest -q"}}]}),
            ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "r1", "content": "............\n12 passed in 1.01s", "is_error": False}]}),
            ("assistant", {"blocks": [{"type": "text", "text": "Done. The suite is green and the follow-up change is committed on the same branch."}]}),
            ("result", {"subtype": "success", "is_error": False, "result": "Done. The suite is green and the follow-up change is committed on the same branch.",
                        "session_id": sid, "total_cost_usd": 0.041, "num_turns": 2, "duration_ms": 9000}),
        ]
    task = (run.get("prompt") or "the task")[:100]
    return [
        init,
        ("assistant", {"blocks": [{"type": "text", "text": "Reading CLAUDE.md and the code the task touches."},
                                  {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "CLAUDE.md"}}]}),
        ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "t1", "content": "# CLAUDE.md\n\n## Stack and commands\n- Test: `pytest`\n", "is_error": False}]}),
        ("assistant", {"blocks": [{"type": "tool_use", "id": "t2", "name": "Grep", "input": {"pattern": "def scan", "path": "src"}}]}),
        ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "t2", "content": 'src/scan.py:41:def scan(path, fmt="text"):', "is_error": False}]}),
        ("assistant", {"blocks": [{"type": "text", "text": f"Plan for \"{task}\": add a failing test first, then the smallest change in src/scan.py."},
                                  {"type": "tool_use", "id": "t3", "name": "Write", "input": {"file_path": "tests/test_scan_json.py", "content": "def test_json_output():\n    ..."}}]}),
        ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "t3", "content": "File created successfully at tests/test_scan_json.py", "is_error": False}]}),
        ("assistant", {"blocks": [{"type": "tool_use", "id": "t4", "name": "Bash", "input": {"command": "pytest -q tests/test_scan_json.py"}}]}),
        ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "t4", "content": "F\n1 failed in 0.21s", "is_error": True}]}),
        ("assistant", {"blocks": [{"type": "tool_use", "id": "t5", "name": "Edit", "input": {"file_path": "src/scan.py", "old_string": 'fmt="text"', "new_string": 'fmt="text", json_out=False'}}]}),
        ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "t5", "content": "The file src/scan.py has been updated.", "is_error": False}]}),
        ("assistant", {"blocks": [{"type": "tool_use", "id": "t6", "name": "Bash", "input": {"command": "pytest -q"}}]}),
        ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "t6", "content": "............\n12 passed in 1.02s", "is_error": False}]}),
        ("assistant", {"blocks": [{"type": "tool_use", "id": "t7", "name": "Bash", "input": {"command": 'git add -A && git commit -m "feat: json output for scan"'}}]}),
        ("user", {"blocks": [{"type": "tool_result", "tool_use_id": "t7", "content": "[agent/demo 3f2a1c9] feat: json output for scan\n 2 files changed, 32 insertions(+), 3 deletions(-)", "is_error": False}]}),
        ("assistant", {"blocks": [{"type": "text", "text": "Done. Added the change behind a flag with a test. Full suite: 12 passed. Committed on the worktree branch; nothing pushed.\n\nReviewer: check the default stays `text` for existing callers."}]}),
        ("result", {"subtype": "success", "is_error": False, "result": "Done. Added the change behind a flag with a test. Full suite: 12 passed. Committed on the worktree branch; nothing pushed.",
                    "session_id": sid, "total_cost_usd": 0.183, "num_turns": 8, "duration_ms": 42000}),
    ]


class DemoRunner(Runner):
    def __init__(self, store, delay: float = 0.35) -> None:
        super().__init__(store, claude_bin="claude-demo")
        self.delay = delay

    def available(self) -> bool:
        return True

    async def _run_agent(self, run: dict) -> None:
        rid = run["id"]
        hooks = True
        try:
            sid = run.get("resume_session") or f"demo-{rid}"
            self.store.update_run(rid, status="running", started_at=now(), session_id=sid)
            for etype, payload in demo_transcript(run, sid):
                if rid in self._stopping:
                    raise asyncio.CancelledError
                self._emit(rid, etype, payload)
                if etype == "result":
                    self.store.update_run(rid, status=self.status_from_result(payload, 0), result=payload,
                                          cost_usd=payload["total_cost_usd"], turns=payload["num_turns"], ended_at=now())
                elif self.delay:
                    await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.store.update_run(rid, status="stopped", ended_at=now())
            hooks = rid in self._stopping
        finally:
            self._finish(rid, hooks=hooks)


# ---------- workspace ----------
DEMO_DIFF = {
    "base": "origin/main",
    "stat": " src/scan.py          | 12 ++++++++----\n tests/test_scan_json.py | 20 ++++++++++++++++++++\n 2 files changed, 28 insertions(+), 4 deletions(-)",
    "files": ["src/scan.py", "tests/test_scan_json.py"],
    "patch": 'diff --git a/src/scan.py b/src/scan.py\n--- a/src/scan.py\n+++ b/src/scan.py\n@@ -41,7 +41,11 @@\n-def scan(path, fmt="text"):\n+def scan(path, fmt="text", json_out=False):\n+    """Scan `path`; when json_out is set, return findings as a JSON string."""\n     findings = _collect(path)\n+    if json_out:\n+        return json.dumps([f.as_dict() for f in findings], indent=2)\n     return _render(findings, fmt)\ndiff --git a/tests/test_scan_json.py b/tests/test_scan_json.py\nnew file mode 100644\n--- /dev/null\n+++ b/tests/test_scan_json.py\n@@ -0,0 +1,20 @@\n+import json\n+from scan import scan\n+\n+def test_json_output(tmp_path):\n+    out = scan(tmp_path, json_out=True)\n+    assert json.loads(out) == []\n',
    "uncommitted": False,
}

DEMO_ONBOARD_LOG = [
    "clone  {repo} → {path}",
    "labels on {repo}",
    "label  story", "label  agent:spec", "label  spec:ready", "label  agent:build", "label  agent:pr", "label  agent:blocked",
    "templates (existing files are kept)",
    "add    .github/workflows/agent-spec.yml", "add    .github/workflows/agent-build.yml", "add    .github/workflows/agent-ci-triage.yml", "add    .github/workflows/agent-publish.yml",
    "add    .github/workflows/claude.yml", "add    .github/workflows/claude-review.yml", "add    .claude/settings.json",
    "add    scripts/agent.sh", "add    prompts/spec.md", "add    prompts/build.md", "add    prompts/triage.md", "add    schemas/result.json",
    "add    CLAUDE.md", "add    AGENTS.md", "keep   README.md",
    "stack  install=pip install -e ., test=pytest, lint=ruff check ., ci_workflow=CI",
    "fill   CLAUDE.md stack and commands",
    "secrets (from the hub environment)",
    "secret CLAUDE_CODE_OAUTH_TOKEN set", "secret AGENT_GH_PAT set", "secret PHOENIX_ENDPOINT not in env: skipped", "secret PHOENIX_API_KEY not in env: skipped",
    "openspec init", "openspec initialised",
    "commit on branch devtoli/onboard (review, then push and merge it)",
]


def _check(ok, detail):
    return {"ok": ok, "detail": detail}


class DemoWorkspace(Workspace):
    def __init__(self, root: str | Path | None = None, delay: float = 0.08) -> None:
        super().__init__(root or setting_dir("WORKSPACE", "repos"), templates=TEMPLATES, openspec=False)
        self.delay = delay
        self.onboarded: set[str] = {"acme/iac-scanner", "acme/bastion-web"}
        self._slugs: dict[str, int] = {}
        self._pr = 70

    def is_cloned(self, full_name: str) -> bool:
        return self.validate_repo(full_name) in self.onboarded

    async def clone(self, full_name, log=None):
        path = self.path_for(full_name)
        if log:
            await log(f"clone  {full_name} → {path}")
        return path

    async def default_branch(self, path):
        return "main"

    async def fetch(self, path):
        return None

    async def worktree_add(self, full_name, title, log=None):
        slug = self.slugify(title)
        n = self._slugs.get(slug, 0) + 1
        self._slugs[slug] = n
        name = slug if n == 1 else f"{slug}-{n}"
        path = self.worktree_root(full_name) / name
        if log:
            await log(f"worktree {path} on agent/{name} from origin/main")
        return path, f"agent/{name}"

    async def worktree_remove(self, path, branch=None):
        return None

    async def diff(self, cwd, base):
        return dict(DEMO_DIFF)

    async def commit_all(self, cwd, message):
        return True

    async def push_and_pr(self, cwd, title, body):
        self._pr += 1
        parts = Path(cwd).parts
        try:
            i = parts.index(".worktrees")
            repo = f"{parts[i + 1]}/{parts[i + 2]}"
        except (ValueError, IndexError):
            repo = "acme/iac-scanner"
        return f"https://github.com/{repo}/pull/{self._pr}"

    async def bootstrap(self, full_name, log=None):
        full_name = self.validate_repo(full_name)
        for line in DEMO_ONBOARD_LOG:
            if log:
                await log(line.format(repo=full_name, path=self.path_for(full_name)))
            if self.delay:
                await asyncio.sleep(self.delay)
        self.onboarded.add(full_name)

    async def health(self, full_name):
        full_name = self.validate_repo(full_name)
        if full_name not in self.onboarded:
            return {"cloned": _check(False, "not cloned; onboard it"), "score": "grey"}
        amber = full_name == "acme/bastion-web"
        h = {
            "cloned": _check(True, str(self.path_for(full_name))),
            "labels": _check(True, "all 6 pipeline labels"),
            "workflows": _check(True, "6 workflows present"),
            "agent_sh": _check(True, "scripts/agent.sh executable"),
            "claude_md": _check(True, "CLAUDE.md filled in"),
            "settings": _check(True, ".claude/settings.json present"),
            "secrets": _check(True, "CLAUDE_CODE_OAUTH_TOKEN set"),
            "claude_app": _check(None, "cannot verify with a PAT; install https://github.com/apps/claude on the repo"),
            "ci_name": _check(not amber, "triage watches workflow 'CI'" if not amber else "agent-ci-triage.yml watches 'CI', which is not a workflow here; set it to your test workflow's name"),
            "pushed": _check(True, "pipeline files are on origin/main"),
        }
        h["score"] = "amber" if amber else "green"
        return h
