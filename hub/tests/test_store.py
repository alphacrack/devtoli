from app.store import Store


def test_run_roundtrip(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    r = s.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="worktree", model="m")
    assert len(r["id"]) == 12 and r["status"] == "queued" and r["created_at"]
    s.update_run(r["id"], status="running", started_at="2026-10-20T10:00:00Z")
    assert s.run(r["id"])["status"] == "running"
    assert [x["id"] for x in s.runs(repo="me/app")] == [r["id"]]
    assert s.runs(status="done") == []
    assert s.run("nope") is None


def test_runs_newest_first_and_limit(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    ids = [s.insert_run(repo="me/app", kind="agent", title=str(i), prompt="p", mode="local")["id"] for i in range(3)]
    assert [r["id"] for r in s.runs(limit=2)] == [ids[2], ids[1]]


def test_events_sequence_and_replay(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    r = s.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local")
    assert s.append_event(r["id"], "system", {"subtype": "init"}) == 1
    assert s.append_event(r["id"], "assistant", {"text": "hi"}) == 2
    ev = s.events(r["id"], after=1)
    assert [e["seq"] for e in ev] == [2] and ev[0]["payload"] == {"text": "hi"} and ev[0]["ts"]
    assert [e["seq"] for e in s.events(r["id"])] == [1, 2]


def test_events_limit_returns_last_n_in_ascending_seq_order(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    r = s.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local")
    for i in range(1, 6):
        assert s.append_event(r["id"], "assistant", {"n": i}) == i
    assert [e["seq"] for e in s.events(r["id"], limit=10)] == [1, 2, 3, 4, 5]
    assert [e["seq"] for e in s.events(r["id"], limit=5)] == [1, 2, 3, 4, 5]
    tail = s.events(r["id"], limit=3)
    assert [e["seq"] for e in tail] == [3, 4, 5]
    assert [e["payload"]["n"] for e in tail] == [3, 4, 5]


def test_children_and_interrupted(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    a = s.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local")
    s.update_run(a["id"], status="running")
    b = s.insert_run(repo="me/app", kind="agent", title="t2", prompt="p2", mode="local", parent_id=a["id"])
    assert [c["id"] for c in s.children(a["id"])] == [b["id"]]
    assert s.mark_interrupted() == 2 and s.run(a["id"])["status"] == "interrupted"
    assert s.run(b["id"])["status"] == "interrupted"  # queued runs can never start after a restart


def test_result_json_roundtrip(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    r = s.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local")
    s.update_run(r["id"], result={"status": "ok", "files": ["a.py"]}, cost_usd=0.5, turns=3)
    got = s.run(r["id"])
    assert got["result"] == {"status": "ok", "files": ["a.py"]} and got["cost_usd"] == 0.5 and got["turns"] == 3


def test_repo_upsert_with_health(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    s.upsert_repo("me/app", path="/x", health={"labels": {"ok": True}})
    s.upsert_repo("me/app", onboarded_at="2026-10-20T10:00:00Z")
    r = s.repo("me/app")
    assert r["path"] == "/x" and r["health"]["labels"]["ok"] is True and r["onboarded_at"]
    assert [x["full_name"] for x in s.repos()] == ["me/app"]
    assert s.repo("me/none") is None


def test_reopen_persists(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    rid = s.insert_run(repo="me/app", kind="agent", title="t", prompt="p", mode="local")["id"]
    s.append_event(rid, "log", {"line": "x"})
    s.close()
    s2 = Store(tmp_path / "db.sqlite")
    assert s2.run(rid) and s2.events(rid)[0]["payload"] == {"line": "x"}


def test_allowed_tools_roundtrip_and_migration(tmp_path):
    import sqlite3
    db = tmp_path / "old.sqlite"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE runs (id TEXT PRIMARY KEY, repo TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);")
    con.execute("INSERT INTO runs VALUES ('old1','me/app','agent','done','2026-10-20T10:00:00Z')")
    con.commit(); con.close()
    s = Store(db)  # an older database gains the missing columns
    assert s.run("old1")["allowed_tools"] is None
    r = s.insert_run(repo="cockpit/assistant", kind="chat", title="t", prompt="p", mode="local", allowed_tools=["Bash(gh *)", "Bash(devtolictl *)"])
    assert s.run(r["id"])["allowed_tools"] == ["Bash(gh *)", "Bash(devtolictl *)"]


def test_worker_registry_per_category(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    assert s.worker("pr-merge") is None
    w = s.upsert_worker("pr-merge", name="Maya")
    assert w["name"] == "Maya" and w["tasks"] == 0
    s.upsert_worker("pr-merge", last_run_id="r1", last_session_id="sess-9", tasks=1)
    w = s.worker("pr-merge")
    assert w["last_session_id"] == "sess-9" and w["tasks"] == 1 and w["updated_at"]
    assert [x["category"] for x in s.workers()] == ["pr-merge"]


def test_prune_keeps_what_matters(tmp_path):
    s = Store(tmp_path / "db.sqlite")
    old = "2020-01-01T00:00:00Z"
    stale = s.insert_run(repo="me/app", kind="agent", title="old", prompt="p", mode="local", status="done", created_at=old, ended_at=old)
    live = s.insert_run(repo="me/app", kind="agent", title="live", prompt="p", mode="local", status="running", created_at=old)
    fresh = s.insert_run(repo="me/app", kind="chat", title="fresh", prompt="p", mode="local", status="done")
    thread = s.insert_run(repo="cockpit/assistant", kind="chat", title="t", prompt="p", mode="local", status="done", created_at=old, ended_at=old)
    s.set_thread("dashboard", thread["id"])
    for r in (stale, live, fresh):
        s.append_event(r["id"], "assistant", {"x": 1})
    s.db.execute("UPDATE events SET ts=? WHERE run_id IN (?, ?)", (old, stale["id"], live["id"]))
    s.publish("assistant_message", {"text": "old"}); s.db.execute("UPDATE feed SET ts=?", (old,)); s.publish("assistant_message", {"text": "new"})
    out = s.prune(keep_days=30)
    assert out["runs"] == 1 and s.run(stale["id"]) is None and s.events(stale["id"]) == []
    assert s.run(live["id"]) and s.events(live["id"])            # in flight: untouched, events too
    assert s.run(fresh["id"]) and s.run(thread["id"])             # recent, and the thread's latest run
    assert [e["text"] for e in s.feed(0)] == ["new"]
    many = [s.insert_run(repo="me/other", kind="agent", title=str(i), prompt="p", mode="local", status="done") for i in range(5)]
    assert s.prune(keep_days=30, keep_runs_per_repo=2)["runs"] == 3 and s.run(many[-1]["id"]) and s.run(many[0]["id"]) is None


def test_data_is_private_to_the_user(tmp_path):
    import stat as st
    from app.memory import FileMemory
    s = Store(tmp_path / "data" / "db.sqlite")
    s.insert_run(repo="me/app", kind="agent")
    assert st.S_IMODE((tmp_path / "data").stat().st_mode) == 0o700
    assert st.S_IMODE((tmp_path / "data" / "db.sqlite").stat().st_mode) == 0o600
    for extra in (tmp_path / "data").glob("db.sqlite-*"):  # WAL and shared-memory files take the database's mode
        assert st.S_IMODE(extra.stat().st_mode) == 0o600, extra
    m = FileMemory(tmp_path / "data" / "memory")
    m.add("assistant", "the operator prefers short answers")
    assert st.S_IMODE((tmp_path / "data" / "memory").stat().st_mode) == 0o700
    assert all(st.S_IMODE(f.stat().st_mode) == 0o600 for f in (tmp_path / "data" / "memory").glob("*.md"))


def test_whatever_an_agent_said_is_masked_wherever_it_is_kept(tmp_path, monkeypatch):
    """Events are masked on their way in; so are the fields written from a different place: a run's result and error
    (its stderr), the assistant's feed and the reports workers leave for it."""
    monkeypatch.setenv("AGENT_GH_PAT", "my-own-pat-value-0123456789")
    gh, ant = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", "sk-ant-" + "oat01-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"  # assembled: not for secret scanners
    s = Store(tmp_path / "db.sqlite")
    run = s.insert_run(repo="me/app", kind="worker", title="t", prompt="p", mode="local")
    s.update_run(run["id"], status="failed", result={"result": f"I ran `env` and saw GH_TOKEN={gh}", "num_turns": 2},
                 error=f"fatal: could not read from https://x-access-token:{gh}@github.com/me/app (my-own-pat-value-0123456789)")
    s.publish("assistant_message", {"text": f"the key is {ant}", "run_id": run["id"]})
    s.add_report("dashboard", run["id"], f"[Worker report] done. Token: {gh}")
    s.append_event(run["id"], "raw", {"text": f"export ANTHROPIC_API_KEY={ant}"})
    kept = s.run(run["id"])
    assert kept["result"]["num_turns"] == 2 and "ghp_a1B2…[redacted]" in kept["result"]["result"] and "ghp_a1B2…[redacted]" in kept["error"]
    everything = "".join(str(row) for table in ("runs", "feed", "reports", "events") for row in map(tuple, s.db.execute(f"SELECT * FROM {table}")))
    assert gh not in everything and ant not in everything and "my-own-pat-value-0123456789" not in everything
    assert everything.count("[redacted]") >= 6
    assert s.feed(0)[0]["text"] == "the key is sk-ant-oat01…[redacted]" and s.events(run["id"])[0]["payload"]["text"] == "export ANTHROPIC_API_KEY=sk-ant-oat01…[redacted]"
    assert s.pending_reports("dashboard")[0]["text"] == "[Worker report] done. Token: ghp_a1B2…[redacted]"
