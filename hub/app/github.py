"""Thin async client for the GitHub REST API: issues, pull requests, Actions runs, labels.

Auth: fine-grained PAT (GITHUB_TOKEN) with Issues + Pull requests read/write, Contents + Actions read.
Scope: GITHUB_REPOS="owner/a,owner/b", or every non-archived repo the token can see (optionally
filtered with GITHUB_OWNER).
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Awaitable, Callable

import httpx

API = "https://api.github.com"

# Label state machine shared with the workflows, Hermes and the dashboard.
STAGES = {
    "agent:spec": "spec",
    "spec:ready": "ready",
    "agent:build": "build",
    "agent:pr": "pr",
    "agent:blocked": "blocked",
}
STAGE_ORDER = ["spec", "ready", "build", "pr", "blocked"]
TRANSITIONS = {
    # decision: (labels to remove, labels to add)
    "spec": (["agent:blocked"], ["agent:spec"]),
    "approve": (["spec:ready"], ["agent:build"]),
    "reject": (["spec:ready"], ["agent:blocked"]),
    "retry": (["agent:blocked"], ["agent:spec"]),
}


class GitHubError(RuntimeError):
    pass


class GitHub:
    def __init__(
        self,
        token: str | None = None,
        repos: list[str] | None = None,
        owner: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_ttl: float | None = None,
    ) -> None:
        # The cockpit asks for the same listings several times per page load (overview, repos, inbox); a short
        # cache keeps that at one round of requests per repo. Writes drop the issues cache.
        self.cache_ttl = float(os.environ.get("DEVTOLI_GH_CACHE_SECONDS", "20")) if cache_ttl is None else cache_ttl
        self._cache: dict[str, tuple[float, list]] = {}
        self._inflight: dict[str, asyncio.Future] = {}
        self._etags: dict[str, tuple[str, Any]] = {}  # GET url -> (etag, body): 304 replies do not count against the rate limit
        self._gate = asyncio.Semaphore(int(os.environ.get("DEVTOLI_GH_CONCURRENCY", "8")))  # parallel per-repo requests
        token = token or os.environ.get("GITHUB_TOKEN", "")
        if not token:
            raise GitHubError("GITHUB_TOKEN must be set")
        env_repos = os.environ.get("GITHUB_REPOS", "")
        self._repos = repos or [r.strip() for r in env_repos.split(",") if r.strip()]
        self._repos_at = 0.0
        self.repo_errors: dict[str, str] = {}  # per-repo listing failures (shown on /api/health and in the inbox)
        self.owner = owner or os.environ.get("GITHUB_OWNER") or None
        self.http = httpx.AsyncClient(
            base_url=API,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "devtoli",
            },
            timeout=30,
            transport=transport,
        )

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        key = None
        if method == "GET":
            key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted((kw.get("params") or {}).items()))
            cached = self._etags.get(key)
            if cached:
                kw = {**kw, "headers": {**kw.get("headers", {}), "If-None-Match": cached[0]}}
        r = await self.http.request(method, path, **kw)
        if r.status_code == 304 and key and key in self._etags:
            return self._etags[key][1]
        if r.status_code == 401:
            raise GitHubError("GitHub rejected the token (401). Check GITHUB_TOKEN.")
        if r.status_code == 403 and "rate limit" in r.text.lower():
            raise GitHubError("GitHub API rate limit hit; try again later.")
        if r.status_code >= 400:
            raise GitHubError(f"GitHub {r.status_code} on {path}: {r.text[:200]}")
        body = r.json() if r.content else {}
        if key and r.headers.get("ETag"):
            if len(self._etags) > 2000:
                self._etags.clear()
            self._etags[key] = (r.headers["ETag"], body)
        return body

    async def _cached(self, key: str, fetch: Callable[[], Awaitable[list]]) -> list:
        hit = self._cache.get(key)
        if hit and self.cache_ttl > 0 and time.monotonic() - hit[0] < self.cache_ttl:
            return hit[1]
        if key in self._inflight:  # another caller is already fetching this listing: share its result
            return await self._inflight[key]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            value = await fetch()
            self._cache[key] = (time.monotonic(), value)
            fut.set_result(value)
            return value
        except BaseException as e:
            fut.set_exception(e)
            raise
        finally:
            self._inflight.pop(key, None)

    async def _per_repo(self, fn: Callable[[str], Awaitable[list]]) -> list:
        """One repo failing (rate limit on a fork, a deleted repo, a flaky call) no longer fails the whole listing: its
        error is kept in `repo_errors` and the others are returned; only when every repo failed is the error raised."""
        async def one(repo: str) -> list:
            async with self._gate:
                return await fn(repo)
        repos = await self.repos()
        parts = await asyncio.gather(*(one(r) for r in repos), return_exceptions=True)
        out, failed = [], []
        for repo, part in zip(repos, parts):
            if isinstance(part, BaseException):
                self.repo_errors[repo] = f"{type(part).__name__}: {part}"[:300]
                failed.append(part)
            else:
                self.repo_errors.pop(repo, None)
                out.extend(part)
        if failed and len(failed) == len(repos):
            raise failed[0]
        return out

    def _invalidate(self, key: str) -> None:
        self._cache.pop(key, None)

    # ---------- repos ----------
    REPOS_TTL = 600.0  # a new repo shows up within ten minutes, no restart

    async def repos(self, refresh: bool = False) -> list[str]:
        if self._repos and not refresh and time.monotonic() - self._repos_at < self.REPOS_TTL:
            return self._repos
        try:
            names: list[str] = []
            for page in (1, 2):
                data = await self._req("GET", "/user/repos", params={"sort": "pushed", "per_page": 100, "page": page, "affiliation": "owner,organization_member"})
                names += [r["full_name"] for r in data if not r.get("archived")]
                if len(data) < 100:
                    break
        except Exception:
            if self._repos:  # keep the list we have rather than an empty cockpit; the next refresh tries again
                self._repos_at = time.monotonic() - self.REPOS_TTL + 60
                return self._repos
            raise
        if self.owner:
            names = [n for n in names if n.lower().startswith(self.owner.lower() + "/")]
        self._repos, self._repos_at = names[:100], time.monotonic()
        return self._repos

    # ---------- issues ----------
    @staticmethod
    def _issue(repo: str, i: dict) -> dict:
        labels = [l["name"] for l in i.get("labels", [])]
        stage = next((STAGES[l] for l in labels if l in STAGES), None)
        return {
            "repo": repo,
            "number": i["number"],
            "title": i.get("title"),
            "labels": labels,
            "stage": stage,
            "assignee": (i.get("assignee") or {}).get("login"),
            "updated": i.get("updated_at"),
            "url": i.get("html_url"),
            "isStory": "story" in labels,
        }

    async def issues(self, repo: str, state: str = "open") -> list[dict]:
        data = await self._req("GET", f"/repos/{repo}/issues", params={"state": state, "per_page": 100, "sort": "updated"})
        return [self._issue(repo, i) for i in data if "pull_request" not in i]

    async def all_issues(self) -> list[dict]:
        return await self._cached("issues", lambda: self._per_repo(self.issues))

    async def create_issue(self, repo: str, title: str, body: str, labels: list[str]) -> dict:
        self._invalidate("issues")
        data = await self._req("POST", f"/repos/{repo}/issues", json={"title": title, "body": body, "labels": labels})
        out = self._issue(repo, data)
        out["body"] = data.get("body") or body
        return out

    async def issue(self, repo: str, number: int) -> dict:
        data = await self._req("GET", f"/repos/{repo}/issues/{number}")
        comments = await self._req("GET", f"/repos/{repo}/issues/{number}/comments", params={"per_page": 100})
        out = self._issue(repo, data)
        out["body"] = data.get("body") or ""
        out["comments"] = [
            {"author": (c.get("user") or {}).get("login"), "body": c.get("body") or "", "created": c.get("created_at"), "url": c.get("html_url")}
            for c in (comments or [])[-20:]
        ]
        return out

    async def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        self._invalidate("issues")
        await self._req("POST", f"/repos/{repo}/issues/{number}/labels", json={"labels": labels})

    async def remove_label(self, repo: str, number: int, label: str) -> None:
        self._invalidate("issues")
        r = await self.http.delete(f"/repos/{repo}/issues/{number}/labels/{label}")
        if r.status_code not in (200, 404):
            raise GitHubError(f"GitHub {r.status_code} removing label {label}: {r.text[:200]}")

    async def comment(self, repo: str, number: int, body: str) -> str:
        data = await self._req("POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body})
        return data.get("html_url", "")

    async def transition(self, repo: str, number: int, decision: str, reason: str = "") -> dict:
        if decision not in TRANSITIONS:
            raise GitHubError(f"unknown decision {decision}")
        remove, add = TRANSITIONS[decision]
        await self.add_labels(repo, number, add)  # the new stage first: a failure in the middle never leaves the issue without one
        for label in remove:
            try:
                await self.remove_label(repo, number, label)
            except GitHubError as e:  # both labels for a moment is harmless; the next listing shows the newer stage
                print(f"transition {decision} on {repo}#{number}: could not remove {label}: {e}", flush=True)
        if reason:
            await self.comment(repo, number, f"**{decision}** via devtoli: {reason}")
        return {"repo": repo, "number": number, "decision": decision, "removed": remove, "added": add}

    # ---------- pull requests ----------
    async def pulls(self, repo: str) -> list[dict]:
        data = await self._req("GET", f"/repos/{repo}/pulls", params={"state": "open", "per_page": 50, "sort": "updated", "direction": "desc"})
        return [
            {
                "repo": repo,
                "number": p["number"],
                "title": p.get("title"),
                "author": (p.get("user") or {}).get("login"),
                "head": (p.get("head") or {}).get("ref"),
                "base": (p.get("base") or {}).get("ref"),
                "isDraft": p.get("draft", False),
                "agent": ((p.get("head") or {}).get("ref") or "").startswith("agent/"),
                "updated": p.get("updated_at"),
                "url": p.get("html_url"),
            }
            for p in data
        ]

    async def all_pulls(self) -> list[dict]:
        return await self._cached("pulls", lambda: self._per_repo(self.pulls))

    # ---------- actions ----------
    async def runs(self, repo: str, per_page: int = 8) -> list[dict]:
        data = await self._req("GET", f"/repos/{repo}/actions/runs", params={"per_page": per_page})
        return [
            {
                "repo": repo,
                "id": r["id"],
                "name": r.get("name"),
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
                "branch": r.get("head_branch"),
                "event": r.get("event"),
                "updated": r.get("updated_at"),
                "url": r.get("html_url"),
            }
            for r in data.get("workflow_runs", [])
        ]

    async def all_runs(self) -> list[dict]:
        async def fetch() -> list[dict]:
            out = await self._per_repo(self.runs)
            out.sort(key=lambda r: r.get("updated") or "", reverse=True)
            return out[:25]
        return await self._cached("runs", fetch)

    async def aclose(self) -> None:
        await self.http.aclose()
