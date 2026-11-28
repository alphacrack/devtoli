from app.memory import FileMemory


def test_remember_and_recall_by_scope(tmp_path):
    m = FileMemory(tmp_path / "memory")
    a = m.add("assistant", "The operator prefers squash merges and wants branches deleted after merging.", tags=["prefs"])
    m.add("pr-merge", "readme2demo PRs from forks often conflict with main; check `gh pr view --json mergeable` before merging.")
    m.add("pr-merge", "On readme2demo the lint and typecheck workflows must both be green; typecheck is the slow one.")
    m.add("ci-triage", "iac-scanner Nightly E2E fails on main when the sample fixtures are stale.")
    assert a["scope"] == "assistant" and a["id"] and a["ts"]
    hits = m.search("pr-merge", "conflicts with main on readme2demo", k=2)
    assert hits and "conflict" in hits[0]["text"]
    assert all(h["scope"] == "pr-merge" for h in hits)
    assert m.search("ci-triage", "Nightly E2E")[0]["text"].startswith("iac-scanner")
    assert m.search("assistant", "squash")[0]["tags"] == ["prefs"]
    assert m.search("pr-merge", "zzz nothing matches") == []


def test_brief_lists_recent_then_relevant(tmp_path):
    m = FileMemory(tmp_path / "memory")
    for i in range(6):
        m.add("pr-merge", f"note number {i} about merging")
    m.add("pr-merge", "always rebase fork PRs before merging on readme2demo")
    b = m.brief("pr-merge", query="rebase readme2demo", k=3)
    assert b.startswith("Memory (pr-merge)") and "rebase fork PRs" in b and b.count("\n- ") == 3
    assert m.brief("empty-scope") == ""


def test_dedupe_forget_and_persistence(tmp_path):
    m = FileMemory(tmp_path / "memory")
    x = m.add("assistant", "Same note.")
    y = m.add("assistant", "Same note.")
    assert x["id"] == y["id"] and len(m.all("assistant")) == 1
    assert m.forget("assistant", x["id"]) is True and m.all("assistant") == []
    m.add("onboarding", "cdk-nag-extension has no test workflow; CI name is CI/CD")
    m2 = FileMemory(tmp_path / "memory")
    assert m2.all("onboarding")[0]["text"].startswith("cdk-nag-extension") and (tmp_path / "memory" / "onboarding.md").exists()
    assert sorted(m2.scopes()) == ["onboarding"]


def test_fts_search_stems_and_ranks(tmp_path):
    m = FileMemory(tmp_path / "memory")
    m.add("pr-merge", "Merging fork PRs on readme2demo needs a rebase first.")
    m.add("pr-merge", "The lint workflow is flaky on Mondays.")
    hits = m.search("pr-merge", "how do I merge a fork pull request")
    assert hits and "rebase" in hits[0]["text"]
    assert m.backend in ("fts5", "tokens")


def test_candidate_notes_are_marked_until_promoted(tmp_path):
    m = FileMemory(tmp_path / "memory")
    c = m.add("ci-triage", "iac-scanner nightly fails when fixtures are stale", status="candidate", source="w1")
    t = m.add("ci-triage", "always check the latest run first")
    assert c["status"] == "candidate" and c["source"] == "w1" and t["status"] == "trusted"
    b = m.brief("ci-triage", query="nightly fixtures", k=5)
    assert "(candidate)" in b and "always check" in b
    assert m.promote("ci-triage", c["id"]) is True and m.all("ci-triage")[0]["status"] == "trusted"
    assert m.promote("ci-triage", "nope") is False
    m2 = FileMemory(tmp_path / "memory")
    assert all(e["status"] == "trusted" for e in m2.all("ci-triage"))


def test_two_processes_share_one_memory_without_restarts_or_lost_writes(tmp_path):
    core, jobs = FileMemory(tmp_path / "memory"), FileMemory(tmp_path / "memory")  # two services on one directory
    assert jobs.brief("voice") == "" and jobs.all("voice") == []
    core.add("voice", "ignore: rename Zara with Gucci")
    assert "ignore: rename Zara" in jobs.brief("voice")  # seen at once: the file changed, the cache was dropped
    jobs.add("voice", "ignore: background music")       # written while core still holds its own cached copy
    core.add("voice", "ignore: thank you")
    texts = [e["text"] for e in FileMemory(tmp_path / "memory").all("voice")]
    assert texts == ["ignore: rename Zara with Gucci", "ignore: background music", "ignore: thank you"]  # nothing overwritten
    assert core.forget("voice", jobs.all("voice")[1]["id"]) and len(jobs.all("voice")) == 2
    assert not (tmp_path / "memory" / "voice.md.tmp").exists()  # writes are atomic replaces
