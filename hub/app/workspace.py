"""Local workspace: clones, git worktrees, diffs, push + PR, repo onboarding (bootstrap) and health checks.

Everything shells out to `git` and `gh` with argv lists (never a shell string). The onboarding steps mirror
scripts/bootstrap-repo.sh so the shell script and the cockpit button do the same thing.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Awaitable, Callable

Log = Callable[[str], Awaitable[None]]

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
LABELS = ["story", "agent:spec", "spec:ready", "agent:build", "agent:pr", "agent:blocked"]
WORKFLOWS = ["agent-spec.yml", "agent-build.yml", "agent-ci-triage.yml", "agent-publish.yml", "claude.yml", "claude-review.yml"]
# The Claude credential is either the subscription token or an API key; the workflows accept both.
CLAUDE_SECRETS = ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"]
SECRET_NAMES = [*CLAUDE_SECRETS, "AGENT_GH_PAT", "PHOENIX_ENDPOINT", "PHOENIX_API_KEY"]
PATCH_LIMIT = 200_000


class WorkspaceError(RuntimeError):
    pass


async def _silent(_: str) -> None:
    pass


class Workspace:
    def __init__(self, root: str | Path, templates: str | Path, gh_bin: str = "gh", git_bin: str = "git",
                 env: dict | None = None, openspec: bool = True, set_secrets: bool = True, npx_bin: str = "npx",
                 secrets_to_public: bool = False) -> None:
        self.root = Path(root).expanduser()
        self.npx_bin = npx_bin
        self.templates = Path(templates)
        self.gh_bin = gh_bin
        self.git_bin = git_bin
        self.env = env or {}
        self.openspec = openspec
        self.set_secrets = set_secrets  # False: never `gh secret set` (secrets managed elsewhere, e.g. org level)
        self.secrets_to_public = secrets_to_public  # True: also on public repos (DEVTOLI_ONBOARD_SECRETS=public)

    # ---------- pure helpers ----------
    @staticmethod
    def validate_repo(full_name: str) -> str:
        if not full_name or not REPO_RE.match(full_name) or ".." in full_name.split("/"):
            raise ValueError(f"not an owner/repo name: {full_name!r}")
        return full_name

    def path_for(self, full_name: str) -> Path:
        owner, repo = self.validate_repo(full_name).split("/")
        return self.root / owner / repo

    def is_cloned(self, full_name: str) -> bool:
        return (self.path_for(full_name) / ".git").exists()

    @staticmethod
    def slugify(title: str) -> str:
        s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:40].strip("-")
        return s or "run"

    # ---------- subprocess ----------
    async def _run(self, args: list[str], cwd: str | Path | None = None, check: bool = True,
                   input: str | None = None, timeout: float | None = 60) -> tuple[int, str, str]:  # local git ops: a minute is plenty
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, cwd=str(cwd) if cwd else None, env={**os.environ, **self.env},
                stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise WorkspaceError(f"could not start {args[0]}: {e}") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(input.encode() if input is not None else None), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise WorkspaceError(f"{' '.join(args[:2])} timed out after {timeout}s")
        o, e = out.decode(errors="replace"), err.decode(errors="replace")
        if check and proc.returncode != 0:
            raise WorkspaceError(f"{' '.join(args[:2])} failed ({proc.returncode}): {(e or o).strip()[:500]}")
        return proc.returncode or 0, o, e

    def _git(self, *args: str) -> list[str]:
        return [self.git_bin, *args]

    def _gh(self, *args: str) -> list[str]:
        return [self.gh_bin, *args]

    # ---------- clone / branches ----------
    async def clone(self, full_name: str, log: Log = _silent) -> Path:
        path = self.path_for(full_name)
        if (path / ".git").exists():
            await log(f"clone  {full_name} already at {path}")
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        await log(f"clone  {full_name} → {path}")
        await self._run(self._gh("repo", "clone", full_name, str(path)), timeout=600)
        return path

    async def default_branch(self, path: Path) -> str:
        code, out, _ = await self._run(self._git("symbolic-ref", "--short", "refs/remotes/origin/HEAD"), cwd=path, check=False)
        if code == 0 and out.strip():
            return out.strip().split("/", 1)[-1]
        code, out, _ = await self._run(self._git("branch", "--show-current"), cwd=path, check=False)
        return out.strip() or "main"

    async def fetch(self, path: Path) -> None:
        await self._run(self._git("fetch", "-q", "origin"), cwd=path, check=False, timeout=300)

    # ---------- worktrees ----------
    def worktree_root(self, full_name: str) -> Path:
        owner, repo = self.validate_repo(full_name).split("/")
        return self.root / ".worktrees" / owner / repo

    async def worktree_add(self, full_name: str, title: str, log: Log = _silent) -> tuple[Path, str]:
        repo_path = self.path_for(full_name)
        if not (repo_path / ".git").exists():
            raise WorkspaceError(f"{full_name} is not cloned; onboard it first")
        await self.fetch(repo_path)
        base = await self.default_branch(repo_path)
        start = f"origin/{base}"
        code, _, _ = await self._run(self._git("rev-parse", "--verify", "-q", start), cwd=repo_path, check=False)
        if code != 0:
            start = base
        root = self.worktree_root(full_name)
        root.mkdir(parents=True, exist_ok=True)
        slug = self.slugify(title)
        n = 1
        while True:
            name = slug if n == 1 else f"{slug}-{n}"
            path, branch = root / name, f"agent/{name}"
            exists, _, _ = await self._run(self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}"), cwd=repo_path, check=False)
            if not path.exists() and exists != 0:
                break
            n += 1
        await log(f"worktree {path} on {branch} from {start}")
        await self._run(self._git("worktree", "add", "-q", "-b", branch, str(path), start), cwd=repo_path)
        return path, branch

    async def worktree_remove(self, path: Path, branch: str | None = None) -> None:
        """Remove a worktree; with `branch`, also delete the branch when it has nothing beyond its base (`git branch -d`)."""
        path = Path(path)
        if not path.exists():
            return
        inside = path.resolve().is_relative_to((self.root / ".worktrees").resolve())
        if not inside:
            raise WorkspaceError(f"refusing to remove {path}: not under {self.root / '.worktrees'}")
        _, common, _ = await self._run(self._git("rev-parse", "--git-common-dir"), cwd=path)
        main_repo = Path(common.strip()).resolve().parent
        await self._run(self._git("worktree", "remove", "--force", str(path)), cwd=main_repo, check=False)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
            await self._run(self._git("worktree", "prune"), cwd=main_repo, check=False)
        if branch:
            base = await self.default_branch(main_repo)
            code, _, _ = await self._run(self._git("rev-parse", "--verify", "-q", f"origin/{base}"), cwd=main_repo, check=False)
            ref = f"origin/{base}" if code == 0 else base
            _, ahead, _ = await self._run(self._git("rev-list", "--count", f"{ref}..{branch}"), cwd=main_repo, check=False)
            if ahead.strip() == "0":
                await self._run(self._git("branch", "-D", branch), cwd=main_repo, check=False)

    # ---------- diff / commit / PR ----------
    async def diff(self, cwd: Path, base: str) -> dict:
        code, _, _ = await self._run(self._git("rev-parse", "--verify", "-q", f"origin/{base}"), cwd=cwd, check=False)
        ref = f"origin/{base}" if code == 0 else base
        # Read only: looking at the work must never change it. Nothing here writes the index or the working tree, and
        # --no-optional-locks stops git from refreshing the index's stat cache on the way.
        def git(*args: str) -> list[str]:
            return self._git("--no-optional-locks", *args)

        _, stat, _ = await self._run(git("diff", "--stat", f"{ref}...HEAD"), cwd=cwd, check=False)
        _, committed, _ = await self._run(git("diff", f"{ref}...HEAD"), cwd=cwd, check=False)
        _, names, _ = await self._run(git("diff", "--name-only", f"{ref}...HEAD"), cwd=cwd, check=False)
        # against HEAD, so what the agent staged shows as well as what it did not
        _, uncommitted, _ = await self._run(git("diff", "HEAD"), cwd=cwd, check=False)
        _, unames, _ = await self._run(git("diff", "--name-only", "HEAD"), cwd=cwd, check=False)
        _, ustat, _ = await self._run(git("diff", "--stat", "HEAD"), cwd=cwd, check=False)
        _, untracked, _ = await self._run(git("ls-files", "-z", "--others", "--exclude-standard"), cwd=cwd, check=False)
        new_files = [f for f in untracked.split("\0") if f]
        for f in new_files:  # exit code 1 means "there are differences", which is the point
            if len(committed) + len(uncommitted) > PATCH_LIMIT:
                break  # the patch is cut there anyway; the rest are still listed in files
            _, one, _ = await self._run(git("diff", "--no-index", "--", "/dev/null", f), cwd=cwd, check=False)
            _, one_stat, _ = await self._run(git("diff", "--no-index", "--stat", "--", "/dev/null", f), cwd=cwd, check=False)
            uncommitted += one
            ustat += one_stat
        files = sorted({f for f in (names + unames).splitlines() if f.strip()} | set(new_files))
        patch = committed + ("\n# --- uncommitted ---\n" + uncommitted if uncommitted.strip() else "")
        if len(patch) > PATCH_LIMIT:
            patch = patch[:PATCH_LIMIT] + f"\n… truncated ({len(patch) - PATCH_LIMIT} more chars)"
        stat_text = stat + ("\n# uncommitted:\n" + ustat if ustat.strip() else "")
        return {"base": ref, "stat": stat_text.strip(), "files": files, "patch": patch, "uncommitted": bool(uncommitted.strip())}

    async def commit_all(self, cwd: Path, message: str) -> bool:
        _, status, _ = await self._run(self._git("status", "--porcelain"), cwd=cwd)
        if not status.strip():
            return False
        await self._run(self._git("add", "-A"), cwd=cwd)
        await self._run(self._git("commit", "-q", "-m", message), cwd=cwd)
        return True

    async def push_and_pr(self, cwd: Path, title: str, body: str) -> str:
        await self._run(self._git("push", "-q", "-u", "origin", "HEAD"), cwd=cwd, timeout=300)
        _, out, _ = await self._run(self._gh("pr", "create", "--title", title, "--body", body), cwd=cwd, timeout=120)
        urls = re.findall(r"https://\S+/pull/\d+", out)
        return urls[-1] if urls else out.strip()

    # ---------- stack detection ----------
    @staticmethod
    def detect_stack(path: Path) -> dict:
        path = Path(path)
        s: dict = {"install": None, "test": None, "lint": None, "build": None, "ci_workflow": None}
        pkg = path / "package.json"
        if pkg.exists():
            try:
                scripts = (json.loads(pkg.read_text()).get("scripts") or {})
            except ValueError:
                scripts = {}
            pm = "pnpm" if (path / "pnpm-lock.yaml").exists() else "yarn" if (path / "yarn.lock").exists() else "npm"
            s["install"] = {"pnpm": "pnpm install --frozen-lockfile", "yarn": "yarn install --frozen-lockfile", "npm": "npm ci"}[pm]
            run = {"pnpm": "pnpm", "yarn": "yarn", "npm": "npm run"}[pm]
            s["test"] = f"{pm} test" if "test" in scripts else None
            s["lint"] = f"{run} lint" if "lint" in scripts else None
            s["build"] = f"{run} build" if "build" in scripts else None
        elif (path / "pyproject.toml").exists() or (path / "setup.py").exists() or (path / "requirements.txt").exists():
            py = (path / "pyproject.toml").read_text() if (path / "pyproject.toml").exists() else ""
            uv = (path / "uv.lock").exists()
            if uv:
                s["install"] = "uv sync"
            elif (path / "pyproject.toml").exists() or (path / "setup.py").exists():
                s["install"] = "pip install -e ."
            else:
                s["install"] = "pip install -r requirements.txt"
            has_tests = any((path / f).exists() for f in ("pytest.ini", "tox.ini", "tests", "test")) or "pytest" in py
            if has_tests:
                s["test"] = "uv run pytest" if uv else "pytest"
            if "ruff" in py or (path / "ruff.toml").exists():
                s["lint"] = "uv run ruff check ." if uv else "ruff check ."
        elif (path / "go.mod").exists():
            s.update(install="go mod download", test="go test ./...", lint="go vet ./...", build="go build ./...")
        elif (path / "Cargo.toml").exists():
            s.update(install="cargo fetch", test="cargo test", lint="cargo clippy", build="cargo build")
        mk = path / "Makefile"
        if mk.exists():
            targets = set(re.findall(r"^([A-Za-z0-9_-]+):", mk.read_text(), re.M))
            for key in ("test", "lint", "build"):
                if s[key] is None and key in targets:
                    s[key] = f"make {key}"
        s["ci_workflow"] = Workspace._ci_workflow_name(path)
        return s

    @staticmethod
    def _workflow_meta(path: Path) -> list[tuple[str, str, bool]]:
        """(file, name, has_pull_request_trigger) for every non-agent workflow."""
        out = []
        for f in sorted((path / ".github" / "workflows").glob("*.y*ml")) if (path / ".github" / "workflows").exists() else []:
            if f.name.startswith(("agent-", "claude")):
                continue
            text = f.read_text(errors="replace")
            m = re.search(r"^name:\s*(.+?)\s*$", text, re.M)
            name = m.group(1).strip().strip("'\"") if m else f.stem
            on = re.search(r"^on:\s*(.*)$", text, re.M)
            block = text[on.start():] if on else ""
            block = block.split("\njobs:", 1)[0]
            out.append((f.name, name, "pull_request" in block))
        return out

    @staticmethod
    def _ci_workflow_name(path: Path) -> str | None:
        metas = Workspace._workflow_meta(path)
        for _, name, _ in metas:
            if name.lower() == "ci":
                return name
        for _, name, pr in metas:
            if pr:
                return name
        return metas[0][1] if metas else None

    @staticmethod
    def fill_claude_md(path: Path, stack: dict) -> bool:
        f = Path(path) / "CLAUDE.md"
        if not f.exists():
            return False
        text = f.read_text()
        labels = {"Install": "install", "Test": "test", "Lint": "lint", "Build": "build"}
        pad = {"Install": " ", "Test": "    ", "Lint": "    ", "Build": "   "}

        def repl(m: re.Match) -> str:
            key = m.group(1)
            cmd = stack.get(labels[key])
            return f"- {key}:{pad[key]}" + (f"`{cmd}`" if cmd else "(not detected; fill in)")

        new = re.sub(r"^- (Install|Test|Lint|Build):.*$", repl, text, flags=re.M)
        if new != text:
            f.write_text(new)
            return True
        return False

    @staticmethod
    def set_ci_workflow_name(path: Path, name: str) -> bool:
        f = Path(path) / ".github" / "workflows" / "agent-ci-triage.yml"
        if not f.exists() or not name:
            return False
        text = f.read_text()
        new = re.sub(r'^(\s*workflows:\s*)\[.*\]\s*$', lambda m: m.group(1) + f"[{json.dumps(name)}]", text, count=1, flags=re.M)
        if new != text:
            f.write_text(new)
            return True
        return False

    # ---------- onboarding ----------
    async def visibility(self, full_name: str) -> str:
        """private | internal | public, or "" when GitHub would not say (treated as not private)."""
        code, out, _ = await self._run(self._gh("repo", "view", full_name, "--json", "visibility", "--jq", ".visibility"), check=False, timeout=30)
        return out.strip().lower() if code == 0 else ""

    def _labels(self) -> list[tuple[str, str, str]]:
        text = (self.templates / ".github" / "labels.yml").read_text()
        return re.findall(r'- name: (\S+)\n\s+color: "([0-9a-fA-F]+)"\n\s+description: (.+)', text)

    async def _ensure_onboard_branch(self, path: Path, log: Log) -> None:
        """Onboarding works on branch devtoli/onboard: check it out if it exists, else create it from HEAD.
        The operator's uncommitted work carries over untouched; a conflicting change aborts with git's message."""
        _, branch, _ = await self._run(self._git("branch", "--show-current"), cwd=path)
        branch = branch.strip()
        if branch == "devtoli/onboard":
            return
        exists, _, _ = await self._run(self._git("rev-parse", "--verify", "-q", "refs/heads/devtoli/onboard"), cwd=path, check=False)
        args = self._git("checkout", "-q", "devtoli/onboard") if exists == 0 else self._git("checkout", "-q", "-b", "devtoli/onboard")
        code, _, err = await self._run(args, cwd=path, check=False)
        if code != 0:
            raise WorkspaceError(f"could not switch {path} from {branch or 'detached HEAD'} to devtoli/onboard: {err.strip()[:300]}. Commit or stash first.")
        await log(f"branch devtoli/onboard ({'existing' if exists == 0 else 'new, from ' + (branch or 'HEAD')})")

    async def bootstrap(self, full_name: str, log: Log = _silent) -> None:
        full_name = self.validate_repo(full_name)
        path = await self.clone(full_name, log)
        await self._ensure_onboard_branch(path, log)

        await log(f"labels on {full_name}")
        for name, color, desc in self._labels():
            await self._run(self._gh("label", "create", name, "--repo", full_name, "--color", color, "--description", desc.strip(), "--force"), timeout=60)
            await log(f"label  {name}")

        await log("templates (existing files are kept)")
        added: list[str] = []
        for src in sorted(p for p in self.templates.rglob("*") if p.is_file()):
            rel = src.relative_to(self.templates)
            dest = path / rel
            if dest.exists():
                await log(f"keep   {rel}")
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                added.append(str(rel))
                await log(f"add    {rel}")
        agent_sh = path / "scripts" / "agent.sh"
        if agent_sh.exists():
            agent_sh.chmod(agent_sh.stat().st_mode | 0o111)

        stack = self.detect_stack(path)
        await log("stack  " + ", ".join(f"{k}={v}" for k, v in stack.items() if v) or "stack  nothing detected")
        written = list(added)  # only what this run wrote gets committed; the operator's own changes stay untouched
        if "CLAUDE.md" in added and self.fill_claude_md(path, stack):
            await log("fill   CLAUDE.md stack and commands")
        if str(Path(".github/workflows/agent-ci-triage.yml")) in added and stack["ci_workflow"]:
            if self.set_ci_workflow_name(path, stack["ci_workflow"]):
                await log(f"fill   agent-ci-triage.yml → workflows: [{stack['ci_workflow']!r}]")

        visibility = await self.visibility(full_name) if self.set_secrets else ""
        if self.set_secrets and visibility not in ("private", "internal") and not self.secrets_to_public:
            # On a public repo anyone can open issues, comments and pull requests that reach the workflows. The shipped
            # workflows only act for maintainers, but the credential is yours: copying it there is your decision.
            await log(f"secrets skipped: {full_name} is {visibility or 'of unknown visibility'}, so your credentials are not copied to it. "
                      f"To use the pipeline there, set them yourself (gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo {full_name}; "
                      "an ANTHROPIC_API_KEY is the better fit for shared repos) or start the hub with DEVTOLI_ONBOARD_SECRETS=public.")
        elif self.set_secrets:
            await log("secrets (from the hub environment)")
            env = {**os.environ, **self.env}
            for name in SECRET_NAMES:
                value = env.get(name, "")
                if value:
                    await self._run(self._gh("secret", "set", name, "--repo", full_name), input=value, timeout=60)
                    await log(f"secret {name} set")
                else:
                    await log(f"secret {name} not in env: skipped")
        else:
            await log("secrets skipped (DEVTOLI_ONBOARD_SECRETS=0): set CLAUDE_CODE_OAUTH_TOKEN (or ANTHROPIC_API_KEY) on the repo yourself, e.g. gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo " + full_name)

        if self.openspec and not (path / "openspec").exists():
            if shutil.which(self.npx_bin):
                await log("openspec init")
                before = await self._untracked(path)
                code, _, err = await self._run([self.npx_bin, "-y", "@fission-ai/openspec@latest", "init", "--tools", "claude"], cwd=path, check=False, timeout=180)
                if code == 0:
                    new = sorted(await self._untracked(path) - before)  # everything openspec generated (openspec/, .claude/commands, …)
                    written += new
                    await log(f"openspec initialised ({len(new)} files)")
                else:
                    await log(f"openspec init skipped: {err.strip()[:200] or 'non-zero exit'}")
            else:
                await log("openspec init skipped: npx not found")

        if not written:
            await log("nothing new to commit")
            return
        await self._run(self._git("add", "--", *written), cwd=path, check=False)
        staged, _, _ = await self._run(self._git("diff", "--cached", "--quiet"), cwd=path, check=False)
        if staged == 0:
            await log("nothing new to commit")
            return
        await self._run(self._git("commit", "-q", "-m", "chore: devtoli agent pipeline"), cwd=path)
        await log("commit on branch devtoli/onboard (review, then push and merge it)")

    async def _untracked(self, path: Path) -> set[str]:
        _, out, _ = await self._run(self._git("ls-files", "--others", "--exclude-standard"), cwd=path, check=False)
        return {l.strip() for l in out.splitlines() if l.strip()}

    # ---------- health ----------
    async def health(self, full_name: str) -> dict:
        full_name = self.validate_repo(full_name)
        path = self.path_for(full_name)
        h: dict = {}
        cloned = (path / ".git").exists()
        h["cloned"] = {"ok": cloned, "detail": str(path) if cloned else "not cloned; onboard it"}
        if not cloned:
            h["score"] = "grey"
            return h

        code, out, _ = await self._run(self._gh("label", "list", "--repo", full_name, "--limit", "500", "--json", "name", "-q", ".[].name"), check=False, timeout=60)
        have = set(out.split()) if code == 0 else set()
        missing = [l for l in LABELS if l not in have]
        h["labels"] = {"ok": not missing, "detail": "all 6 pipeline labels" if not missing else "missing: " + ", ".join(missing)}

        wf_missing = [w for w in WORKFLOWS if not (path / ".github" / "workflows" / w).exists()]
        h["workflows"] = {"ok": not wf_missing, "detail": f"{len(WORKFLOWS)} workflows present" if not wf_missing else "missing: " + ", ".join(wf_missing)}

        a = path / "scripts" / "agent.sh"
        h["agent_sh"] = {"ok": a.exists() and os.access(a, os.X_OK), "detail": "scripts/agent.sh executable" if a.exists() else "scripts/agent.sh missing"}

        md = path / "CLAUDE.md"
        if md.exists():
            lines = md.read_text(errors="replace").splitlines()
            placeholders = [l for l in lines[1:] if l.strip().startswith("<!--") or "(not detected; fill in)" in l]
            h["claude_md"] = {"ok": not placeholders, "detail": "CLAUDE.md filled in" if not placeholders else f"{len(placeholders)} placeholder lines left in CLAUDE.md"}
        else:
            h["claude_md"] = {"ok": False, "detail": "CLAUDE.md missing"}

        st = path / ".claude" / "settings.json"
        try:
            json.loads(st.read_text())
            h["settings"] = {"ok": True, "detail": ".claude/settings.json present"}
        except (OSError, ValueError) as e:
            h["settings"] = {"ok": False, "detail": f".claude/settings.json: {e.__class__.__name__}"}

        code, out, _ = await self._run(self._gh("secret", "list", "--repo", full_name), check=False, timeout=60)
        names = {l.split()[0] for l in out.splitlines() if l.strip()} if code == 0 else set()
        claude = [n for n in CLAUDE_SECRETS if n in names]
        detail = (" and ".join(claude) + " set") if claude else (
            "no Claude credential: CLAUDE_CODE_OAUTH_TOKEN (claude setup-token) or ANTHROPIC_API_KEY, "
            "then onboard again with it in the hub env, or run scripts/set-agent-secrets.sh")
        if "AGENT_GH_PAT" not in names:
            detail += "; AGENT_GH_PAT missing: agent PRs will not trigger CI"
        h["secrets"] = {"ok": bool(claude), "detail": detail}

        h["claude_app"] = {"ok": None, "detail": "cannot verify with a PAT; install https://github.com/apps/claude on the repo"}

        tri = path / ".github" / "workflows" / "agent-ci-triage.yml"
        want = None
        if tri.exists():
            m = re.search(r'workflows:\s*\[\s*"([^"]+)"', tri.read_text(errors="replace"))
            want = m.group(1) if m else None
        names_here = {n for _, n, _ in self._workflow_meta(path)}
        if want and want in names_here:
            h["ci_name"] = {"ok": True, "detail": f"triage watches workflow {want!r}"}
        else:
            h["ci_name"] = {"ok": False, "detail": f"agent-ci-triage.yml watches {want!r}, which is not a workflow here; set it to your test workflow's name"}

        base = await self.default_branch(path)
        await self.fetch(path)  # origin/<base> is only as fresh as the last fetch
        code, _, _ = await self._run(self._git("cat-file", "-e", f"origin/{base}:scripts/agent.sh"), cwd=path, check=False)
        h["pushed"] = {"ok": code == 0, "detail": f"pipeline files are on origin/{base}" if code == 0 else f"push branch devtoli/onboard and merge it into {base}"}

        checks = [v for k, v in h.items() if k != "score"]
        h["score"] = "green" if all(c["ok"] in (True, None) for c in checks) else "amber"
        return h
