from app.demo import DemoGitHub, DemoRunner, DemoWorkspace
from app.store import Store
from app.tasks import cockpit_system_prompt, issue_body, local_prompt, short_title


def test_issue_body_sections():
    b = issue_body("As a user I want X", ["Given A when B then C", "Given D"], out_of_scope="", notes="see src/x")
    assert b.startswith("### Story\n\nAs a user I want X\n\n### Acceptance criteria\n\n- [ ] Given A when B then C\n- [ ] Given D\n")
    assert "### Out of scope" not in b and "### Notes for the agent\n\nsee src/x" in b
    assert issue_body("s", []).strip() == "### Story\n\ns"
    assert "### Out of scope\n\nno db" in issue_body("s", ["c"], out_of_scope="no db")


def test_local_prompt_mentions_title_and_criteria():
    p = local_prompt("Add flag", "story text", ["crit 1", "crit 2"], out_of_scope="no db", notes="n")
    assert "Add flag" in p and "story text" in p and "- crit 1" in p and "- crit 2" in p and "no db" in p and "\nn\n" in p
    assert "Do not push" in p and "test" in p.lower()
    assert "Out of scope" not in local_prompt("t", "s", [])


def test_cockpit_system_prompt_formats():
    s = cockpit_system_prompt("me/app", "agent/x", "worktree")
    assert "me/app" in s and "agent/x" in s and "never push" in s.lower()
    assert "agent/x" not in cockpit_system_prompt("me/app", None, "local")


async def test_demo_create_issue_appears_in_backlog():
    d = DemoGitHub()
    i = await d.create_issue("acme/bastion-web", "New thing", "### Story\n\nx", ["story"])
    assert i["number"] == 132 and i["isStory"] and i["stage"] is None and i["url"].endswith("/issues/132")
    assert any(x["number"] == 132 and x["isStory"] for x in await d.all_issues())
    j = await d.create_issue("acme/bastion-web", "Spec me", "b", ["story", "agent:spec"])
    assert j["stage"] == "spec"
    detail = await d.issue("acme/iac-scanner", 131)
    assert detail["body"] and detail["comments"] and "Spec ready" in detail["comments"][0]["body"]
    assert (await d.issue("acme/bastion-web", 132))["body"] == "### Story\n\nx"


async def test_demo_runner_replays_transcript(tmp_path):
    store = Store(tmp_path / "db")
    r = DemoRunner(store, delay=0)
    assert r.available() is True
    run = store.insert_run(repo="x/y", kind="agent", title="t", prompt="p", mode="local", cwd="/tmp")
    q = r.subscribe(run["id"])
    await r.launch(run)
    await r.wait(run["id"])
    got = store.run(run["id"])
    assert got["status"] == "done" and got["cost_usd"] > 0 and got["session_id"] and got["turns"]
    types = [e["type"] for e in store.events(run["id"])]
    assert types[0] == "system" and types[1] == "assistant" and types[-1] == "result" and "user" in types
    assert q.get_nowait()["seq"] == 1
    child = await r.follow_up(run["id"], "more")
    await r.wait(child["id"])
    assert store.run(child["id"])["status"] == "done" and child["resume_session"] == got["session_id"]


async def test_demo_workspace_bootstrap_and_health(tmp_path):
    ws = DemoWorkspace(root=tmp_path)
    lines = []

    async def log(s):
        lines.append(s)

    assert (await ws.health("acme/new"))["score"] == "grey"
    await ws.bootstrap("acme/new", log)
    assert len(lines) >= 6
    h = await ws.health("acme/new")
    assert h["score"] == "green" and h["claude_app"]["ok"] is None and h["cloned"]["ok"] is True
    assert (await ws.health("acme/iac-scanner"))["score"] in ("green", "amber")  # demo repos start onboarded
    p, b = await ws.worktree_add("acme/iac-scanner", "Fix thing", log)
    assert b == "agent/fix-thing" and str(p).startswith(str(tmp_path))
    d = await ws.diff(p, "main")
    assert d["files"] and d["patch"]
    assert await ws.commit_all(p, "m") is True
    assert (await ws.push_and_pr(p, "t", "b")).startswith("https://github.com/")
    await ws.worktree_remove(p)
    assert await ws.default_branch(p) == "main"


def test_short_title_never_cuts_a_word():
    task = "Add JSON output to the scan command behind a flag. Keep text as the default. Cover it with a test."
    assert short_title(task) == "Add JSON output to the scan command behind a flag."          # first sentence fits
    assert short_title("Fix it\nwith details on line two") == "Fix it"                          # first line only
    long = "Rename every helper in the workspace module so that the names say what they do instead of how"
    t = short_title(long, 40)
    assert t.endswith("…") and len(t) <= 40 and long.startswith(t[:-1]) and long[len(t) - 1] == " "
    assert short_title("x" * 100, 10) == "x" * 9 + "…"                                          # one long word: hard cut
    assert short_title("") == "" and short_title("  \n ") == ""
