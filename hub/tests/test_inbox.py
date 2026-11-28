"""The inbox tells the truth: outages are items, CI failures dedupe and age out, items can be dismissed, a crash-looped
service shows up; one failing repo does not fail a GitHub listing; a failing finish hook is counted, not dropped."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.github import GitHub
from app.routes.core import inbox_items
from app.store import Store


class FakeGH:
    def __init__(self, issues=None, pulls=None, runs=None, fail=()):
        self.issues_, self.pulls_, self.runs_, self.fail = issues or [], pulls or [], runs or [], set(fail)

    async def all_issues(self):
        if "issues" in self.fail:
            raise RuntimeError("rate limited")
        return self.issues_

    async def all_pulls(self):
        return self.pulls_

    async def all_runs(self):
        return self.runs_


def ago(**kw):
    """A GitHub-style timestamp relative to now, so the CI age-out window never turns a test into a time bomb."""
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds").replace("+00:00", "Z")


def state(tmp_path, gh):
    return SimpleNamespace(gh=gh, store=Store(tmp_path / "db.sqlite"))


async def test_outage_is_an_item_and_ci_failures_dedupe_and_age_out(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVTOLI_RUN_DIR", str(tmp_path / "run"))
    runs = [
        {"repo": "me/app", "name": "ci", "branch": "main", "conclusion": "failure", "updated": ago(hours=1), "url": "u1"},
        {"repo": "me/app", "name": "ci", "branch": "main", "conclusion": "failure", "updated": ago(hours=2), "url": "u0"},
        {"repo": "me/app", "name": "nightly", "branch": "main", "conclusion": "failure", "updated": "2020-01-01T00:00:00Z", "url": "old"},
    ]
    items = await inbox_items(state(tmp_path, FakeGH(runs=runs, fail=["issues"])))
    kinds = [i["kind"] for i in items]
    assert kinds[0] == "github_error" and "rate limited" in items[0]["title"]  # not "nothing waiting on you"
    assert kinds.count("ci_failed") == 1 and [i for i in items if i["kind"] == "ci_failed"][0]["url"] == "u1"  # newest per workflow, old one aged out


async def test_dismiss_hides_an_item_for_a_while(tmp_path):
    gh = FakeGH(pulls=[{"repo": "me/app", "number": 7, "title": "agent PR", "agent": True, "isDraft": False, "url": "p", "updated": "2026-10-23T10:00:00Z"}])
    st = state(tmp_path, gh)
    items = await inbox_items(st)
    assert [i["kind"] for i in items] == ["pr_review"] and items[0]["key"] == "pr_review:me/app!7"
    st.store.dismiss(items[0]["key"], hours=1)
    assert await inbox_items(st) == []
    st.store.dismiss(items[0]["key"], hours=-1)  # expired
    assert [i["kind"] for i in await inbox_items(st)] == ["pr_review"]


async def test_a_crash_looped_service_is_an_inbox_item(tmp_path, monkeypatch):
    run = tmp_path / "run"; run.mkdir()
    (run / "state.json").write_text(json.dumps({"services": {"voice": {"active": None, "error": "crashed 6 times in two minutes; not restarted"}, "core": {"active": "http://x"}}}))
    monkeypatch.setenv("DEVTOLI_RUN_DIR", str(run))
    items = await inbox_items(state(tmp_path, FakeGH()))
    assert [i["kind"] for i in items] == ["service_down"] and items[0]["ref"] == "voice" and "rollout voice" in items[0]["detail"]


async def test_one_failing_repo_does_not_fail_the_listing():
    gh = GitHub(token="x", owner="me")

    async def repos(refresh=False):
        return ["me/good", "me/bad"]

    async def fn(repo):
        if repo == "me/bad":
            raise RuntimeError("403 forbidden")
        return [{"repo": repo}]

    gh.repos = repos  # type: ignore[method-assign]
    assert await gh._per_repo(fn) == [{"repo": "me/good"}] and "403" in gh.repo_errors["me/bad"]

    async def all_bad(repo):
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await gh._per_repo(all_bad)
    await gh.aclose()


async def test_transition_adds_the_new_stage_before_removing_the_old(monkeypatch):
    gh = GitHub(token="x", owner="me")
    calls = []

    async def add(repo, number, labels):
        calls.append(("add", labels))

    async def remove(repo, number, label):
        calls.append(("remove", label))
        raise __import__("app.github", fromlist=["GitHubError"]).GitHubError("flaky")

    monkeypatch.setattr(gh, "add_labels", add)
    monkeypatch.setattr(gh, "remove_label", remove)
    out = await gh.transition("me/app", 7, "approve")
    assert calls[0] == ("add", ["agent:build"]) and calls[1][0] == "remove" and out["added"] == ["agent:build"]  # the issue keeps a stage
    await gh.aclose()


async def test_an_out_of_date_cockpit_is_an_inbox_item(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVTOLI_RUN_DIR", str(tmp_path / "run"))
    st = state(tmp_path, FakeGH())
    st.update_ahead = 3
    items = await inbox_items(st)
    assert [i["kind"] for i in items] == ["cockpit_update"] and "3 commit" in items[0]["title"] and "devtoli update" in items[0]["detail"]
