"""SQLite records for the cockpit: onboarded repos, agent/onboarding runs, the event stream of each run, the
assistant's feed and threads, and worker reports waiting for the front desk.

Plain sqlite3, WAL mode, one small synchronous API. JSON columns (health, result, payload) are decoded on read.
Several service processes open the same file (see app/supervisor.py), so everything the cockpit must remember across
a rollout lives here rather than in a process.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .private import private_dir, private_file, redact

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
  full_name TEXT PRIMARY KEY,
  path TEXT,
  default_branch TEXT,
  onboarded_at TEXT,
  health TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  repo TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT,
  prompt TEXT,
  mode TEXT,
  status TEXT NOT NULL,
  cwd TEXT,
  worktree TEXT,
  branch TEXT,
  session_id TEXT,
  resume_session TEXT,
  system_prompt TEXT,
  model TEXT,
  effort TEXT,
  permission_mode TEXT,
  max_turns INTEGER,
  budget_usd REAL,
  cost_usd REAL,
  turns INTEGER,
  created_at TEXT NOT NULL,
  started_at TEXT,
  ended_at TEXT,
  result TEXT,
  error TEXT,
  parent_id TEXT,
  pr_url TEXT,
  allowed_tools TEXT,
  agent_name TEXT,
  report_of TEXT,
  session_key TEXT,
  owner TEXT
);
CREATE INDEX IF NOT EXISTS runs_repo ON runs(repo, created_at);
CREATE INDEX IF NOT EXISTS runs_status ON runs(status);
CREATE TABLE IF NOT EXISTS workers (
  category TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  tasks INTEGER NOT NULL DEFAULT 0,
  last_run_id TEXT,
  last_session_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  ts TEXT NOT NULL,
  type TEXT NOT NULL,
  payload TEXT,
  PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS feed (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  type TEXT NOT NULL,
  payload TEXT
);
CREATE TABLE IF NOT EXISTS threads (
  session_key TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dismissed (
  key TEXT PRIMARY KEY,
  until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key TEXT NOT NULL,
  run_id TEXT NOT NULL,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL,
  delivered_at TEXT
);
"""

RUN_JSON = ("result", "allowed_tools")
RUN_COLUMNS = {  # added over time; Store() adds any that an older database lacks
    "title": "TEXT", "prompt": "TEXT", "mode": "TEXT", "cwd": "TEXT", "worktree": "TEXT", "branch": "TEXT", "session_id": "TEXT",
    "resume_session": "TEXT", "system_prompt": "TEXT", "model": "TEXT", "effort": "TEXT", "permission_mode": "TEXT", "max_turns": "INTEGER",
    "budget_usd": "REAL", "cost_usd": "REAL", "turns": "INTEGER", "started_at": "TEXT", "ended_at": "TEXT", "result": "TEXT", "error": "TEXT",
    "parent_id": "TEXT", "pr_url": "TEXT", "allowed_tools": "TEXT", "agent_name": "TEXT", "report_of": "TEXT", "pid": "INTEGER", "message": "TEXT",
    "session_key": "TEXT", "owner": "TEXT", "engine": "TEXT",
}
REPO_JSON = ("health",)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        private_dir(self.path.parent)          # transcripts and GitHub data: owner-only
        private_file(self.path, create=True)   # sqlite gives -wal and -shm the database's mode
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()
        self._migrate()
        self.db.execute("CREATE INDEX IF NOT EXISTS runs_parent ON runs(parent_id)")  # after the migration: old files lack the column

    def _migrate(self) -> None:
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}
        for col, typ in RUN_COLUMNS.items():
            if col not in have:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {col} {typ}")

    def close(self) -> None:
        self.db.close()

    def dismiss(self, key: str, hours: float = 24) -> str:
        until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self.lock:
            self.db.execute("INSERT INTO dismissed (key, until) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET until=excluded.until", (key, until))
        return until

    def dismissed(self) -> set[str]:
        with self.lock:
            self.db.execute("DELETE FROM dismissed WHERE until < ?", (now(),))
        return {r["key"] for r in self.db.execute("SELECT key FROM dismissed")}

    def prune(self, keep_days: int = 30, keep_runs_per_repo: int = 200) -> dict:
        """Forget what nobody will look at again: events, feed lines and reports older than keep_days, and finished
        runs beyond the newest keep_runs_per_repo of each repo (their events go with them). Runs still in flight, and the
        latest run of every thread, are never touched."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, keep_days))).isoformat(timespec="seconds").replace("+00:00", "Z")
        out = {}
        with self.lock:
            keep_threads = [r["run_id"] for r in self.db.execute("SELECT run_id FROM threads")]
            old = [r["id"] for r in self.db.execute(
                "SELECT id FROM runs WHERE status NOT IN ('running','queued') AND COALESCE(ended_at, created_at) < ?", (cutoff,)) if r["id"] not in keep_threads]
            extra = []
            for repo, in self.db.execute("SELECT DISTINCT repo FROM runs"):
                rows = self.db.execute("SELECT id FROM runs WHERE repo=? AND status NOT IN ('running','queued') ORDER BY created_at DESC, rowid DESC", (repo,)).fetchall()
                extra += [r["id"] for r in rows[max(1, keep_runs_per_repo):] if r["id"] not in keep_threads]
            gone = sorted(set(old) | set(extra))
            for i in range(0, len(gone), 500):
                chunk = gone[i:i + 500]
                marks = ",".join("?" * len(chunk))
                self.db.execute(f"DELETE FROM events WHERE run_id IN ({marks})", chunk)
                self.db.execute(f"DELETE FROM reports WHERE run_id IN ({marks})", chunk)
                self.db.execute(f"DELETE FROM runs WHERE id IN ({marks})", chunk)
            out["runs"] = len(gone)
            out["events"] = self.db.execute("DELETE FROM events WHERE ts < ? AND run_id NOT IN (SELECT id FROM runs WHERE status IN ('running','queued'))", (cutoff,)).rowcount
            out["feed"] = self.db.execute("DELETE FROM feed WHERE ts < ?", (cutoff,)).rowcount
            out["reports"] = self.db.execute("DELETE FROM reports WHERE delivered_at IS NOT NULL AND created_at < ?", (cutoff,)).rowcount
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return out

    # ---------- helpers ----------
    @staticmethod
    def _row(row: sqlite3.Row | None, json_cols: tuple[str, ...]) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        for c in json_cols:
            if d.get(c) is not None:
                try:
                    d[c] = json.loads(d[c])
                except (TypeError, ValueError):
                    pass
        return d

    @staticmethod
    def _enc(fields: dict, json_cols: tuple[str, ...]) -> dict:
        out = dict(fields)
        for c in json_cols:
            if c in out and out[c] is not None and not isinstance(out[c], str):
                out[c] = json.dumps(out[c])
        return out

    # ---------- repos ----------
    def upsert_repo(self, full_name: str, **fields: Any) -> dict:
        f = self._enc(fields, REPO_JSON)
        f["updated_at"] = now()
        cols = ", ".join(["full_name"] + list(f))
        marks = ", ".join(["?"] * (len(f) + 1))
        updates = ", ".join(f"{k}=excluded.{k}" for k in f)
        with self.lock:
            self.db.execute(
                f"INSERT INTO repos ({cols}) VALUES ({marks}) ON CONFLICT(full_name) DO UPDATE SET {updates}",
                [full_name, *f.values()],
            )
        return self.repo(full_name)  # type: ignore[return-value]

    def repo(self, full_name: str) -> dict | None:
        return self._row(self.db.execute("SELECT * FROM repos WHERE full_name=?", (full_name,)).fetchone(), REPO_JSON)

    def repos(self) -> list[dict]:
        return [self._row(r, REPO_JSON) for r in self.db.execute("SELECT * FROM repos ORDER BY full_name")]  # type: ignore[misc]

    # ---------- runs ----------
    def insert_run(self, **fields: Any) -> dict:
        f = self._enc(fields, RUN_JSON)
        f.setdefault("id", new_id())
        f.setdefault("status", "queued")
        f.setdefault("created_at", now())
        cols = ", ".join(f)
        marks = ", ".join(["?"] * len(f))
        with self.lock:
            self.db.execute(f"INSERT INTO runs ({cols}) VALUES ({marks})", list(f.values()))
        return self.run(f["id"])  # type: ignore[return-value]

    def update_run(self, run_id: str, **fields: Any) -> dict:
        for key in ("result", "error"):  # what an agent or its stderr said: a credential it printed is masked before it is kept
            if fields.get(key):
                fields[key] = redact(fields[key])
        f = self._enc(fields, RUN_JSON)
        if f:
            sets = ", ".join(f"{k}=?" for k in f)
            with self.lock:
                self.db.execute(f"UPDATE runs SET {sets} WHERE id=?", [*f.values(), run_id])
        return self.run(run_id)  # type: ignore[return-value]

    def run(self, run_id: str) -> dict | None:
        return self._row(self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone(), RUN_JSON)

    def runs(self, repo: str | None = None, status: str | list[str] | None = None, limit: int = 50) -> list[dict]:
        where, args = [], []
        if repo:
            where.append("repo=?")
            args.append(repo)
        if status:
            statuses = [status] if isinstance(status, str) else list(status)
            where.append(f"status IN ({', '.join(['?'] * len(statuses))})")
            args += statuses
        sql = "SELECT * FROM runs" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        return [self._row(r, RUN_JSON) for r in self.db.execute(sql, [*args, limit])]  # type: ignore[misc]

    def children(self, parent_id: str) -> list[dict]:
        return [self._row(r, RUN_JSON) for r in self.db.execute("SELECT * FROM runs WHERE parent_id=? ORDER BY created_at, rowid", (parent_id,))]  # type: ignore[misc]

    def mark_interrupted(self, owner: str | None = None, include_unowned: bool = True) -> int:
        """Runs that were in flight in a process that is gone. With an owner (an instance URL) only that instance's runs
        are marked, plus runs nobody claimed when include_unowned is set; without one, every in-flight run (the single
        process case: nothing else could be running them)."""
        with self.lock:
            if owner is None:
                cur = self.db.execute("UPDATE runs SET status='interrupted', ended_at=? WHERE status IN ('running','queued')", (now(),))
            elif include_unowned:
                cur = self.db.execute("UPDATE runs SET status='interrupted', ended_at=? WHERE status IN ('running','queued') AND (owner=? OR owner IS NULL)", (now(), owner))
            else:
                cur = self.db.execute("UPDATE runs SET status='interrupted', ended_at=? WHERE status IN ('running','queued') AND owner=?", (now(), owner))
        return cur.rowcount

    def active_runs(self, owner: str | None = None) -> list[dict]:
        rows = self.db.execute("SELECT * FROM runs WHERE status IN ('running','queued')" + (" AND owner=?" if owner else "") + " ORDER BY created_at",
                               (owner,) if owner else ())
        return [self._row(r, RUN_JSON) for r in rows]  # type: ignore[misc]

    # ---------- the front desk's threads and reports (shared by every jobs instance) ----------
    def thread(self, session_key: str) -> str | None:
        row = self.db.execute("SELECT run_id FROM threads WHERE session_key=?", (session_key,)).fetchone()
        return row["run_id"] if row else None

    def threads(self) -> dict[str, str]:
        return {r["session_key"]: r["run_id"] for r in self.db.execute("SELECT session_key, run_id FROM threads")}

    def set_thread(self, session_key: str, run_id: str) -> None:
        with self.lock:
            self.db.execute("INSERT INTO threads (session_key, run_id, updated_at) VALUES (?, ?, ?) ON CONFLICT(session_key) DO UPDATE SET run_id=excluded.run_id, updated_at=excluded.updated_at",
                            (session_key, run_id, now()))

    def clear_thread(self, session_key: str) -> bool:
        with self.lock:
            cur = self.db.execute("DELETE FROM threads WHERE session_key=?", (session_key,))
            self.db.execute("UPDATE reports SET delivered_at=? WHERE session_key=? AND delivered_at IS NULL", (now(), session_key))
        return cur.rowcount > 0

    def add_report(self, session_key: str, run_id: str, text: str) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO reports (session_key, run_id, text, created_at) VALUES (?, ?, ?, ?)", (session_key, run_id, redact(text), now()))
        return int(cur.lastrowid)

    def pending_reports(self, session_key: str | None = None) -> list[dict]:
        q = "SELECT * FROM reports WHERE delivered_at IS NULL" + (" AND session_key=?" if session_key else "") + " ORDER BY id"
        return [dict(r) for r in self.db.execute(q, (session_key,) if session_key else ())]

    def requeue_report(self, report_id: int) -> None:
        """The relay of a taken report failed before it was launched: hand it back to the queue."""
        with self.lock:
            self.db.execute("UPDATE reports SET delivered_at=NULL WHERE id=?", (report_id,))

    def unreported_interrupted_workers(self, limit: int = 20) -> list[dict]:
        """Worker runs a dead process left behind (marked interrupted without their finish hooks running) that have not
        produced a report yet; the active instance reports them so no job ends in silence."""
        rows = self.db.execute("SELECT * FROM runs WHERE kind='worker' AND status='interrupted' AND id NOT IN (SELECT run_id FROM reports) "
                               "ORDER BY created_at DESC LIMIT ?", (limit,))
        return [self._row(r, RUN_JSON) for r in rows]  # type: ignore[misc]

    def take_report(self, session_key: str) -> dict | None:
        """The oldest undelivered report for a session, marked delivered (the caller relays it now)."""
        with self.lock:
            row = self.db.execute("SELECT * FROM reports WHERE session_key=? AND delivered_at IS NULL ORDER BY id LIMIT 1", (session_key,)).fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE reports SET delivered_at=? WHERE id=?", (now(), row["id"]))
            return dict(row)

    # ---------- the assistant's feed ----------
    def publish(self, type: str, payload: dict | None) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO feed (ts, type, payload) VALUES (?, ?, ?)", (now(), type, json.dumps(redact(payload or {}))))
        return int(cur.lastrowid)

    def feed(self, after: int = 0, limit: int = 200) -> list[dict]:
        rows = self.db.execute("SELECT seq, ts, type, payload FROM feed WHERE seq>? ORDER BY seq LIMIT ?", (after, max(1, limit)))
        return [{"seq": r["seq"], "ts": r["ts"], "type": r["type"], **json.loads(r["payload"] or "{}")} for r in rows]

    def feed_last(self) -> int:
        return int(self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM feed").fetchone()[0])

    def chat_history(self, session_key: str, limit: int = 30) -> list[dict]:
        """The last exchanges of a conversation, oldest first: every chat run of the session (what you said, what the
        assistant answered) merged with the delegations and worker completions of the same span."""
        rows = self.db.execute("SELECT * FROM runs WHERE kind='chat' AND session_key=? ORDER BY created_at DESC, rowid DESC LIMIT ?", (session_key, limit)).fetchall()
        runs = [self._row(r, RUN_JSON) for r in reversed(rows)]
        out = []
        for r in runs:  # type: ignore[union-attr]
            text = (r.get("result") or {}).get("result") if isinstance(r.get("result"), dict) else ""
            you = r.get("message") or (r.get("prompt") or "").split("\n\n")[-1]
            out.append({"kind": "exchange", "ts": r["created_at"], "run_id": r["id"], "you": you, "reply": (text or "").strip(), "status": r["status"],
                        "error": r.get("error"), "report_of": r.get("report_of"), "parallel": bool(r.get("parent_id"))})
        if runs:
            since = runs[0]["created_at"]  # type: ignore[index]
            for ev in self.db.execute("SELECT seq, ts, type, payload FROM feed WHERE ts>=? AND type IN ('delegated','worker_done') ORDER BY seq", (since,)):
                out.append({"kind": ev["type"], "ts": ev["ts"], "seq": ev["seq"], **json.loads(ev["payload"] or "{}")})
        out.sort(key=lambda x: (x["ts"], x.get("seq") or 0))
        return out

    def feed_tail(self, n: int) -> list[dict]:
        rows = self.db.execute("SELECT seq, ts, type, payload FROM feed ORDER BY seq DESC LIMIT ?", (max(0, n),))
        return [{"seq": r["seq"], "ts": r["ts"], "type": r["type"], **json.loads(r["payload"] or "{}")} for r in reversed(list(rows))]

    # ---------- workers (one reusable worker per task category) ----------
    def worker(self, category: str) -> dict | None:
        return self._row(self.db.execute("SELECT * FROM workers WHERE category=?", (category,)).fetchone(), ())

    def workers(self) -> list[dict]:
        return [self._row(r, ()) for r in self.db.execute("SELECT * FROM workers ORDER BY category")]  # type: ignore[misc]

    def upsert_worker(self, category: str, **fields: Any) -> dict:
        f = dict(fields)
        f["updated_at"] = now()
        with self.lock:
            if self.worker(category) is None:
                f.setdefault("name", "Worker")
                f.setdefault("tasks", 0)
                cols = ", ".join(["category", "created_at"] + list(f))
                marks = ", ".join(["?"] * (len(f) + 2))
                self.db.execute(f"INSERT INTO workers ({cols}) VALUES ({marks})", [category, now(), *f.values()])
            else:
                sets = ", ".join(f"{k}=?" for k in f)
                self.db.execute(f"UPDATE workers SET {sets} WHERE category=?", [*f.values(), category])
        return self.worker(category)  # type: ignore[return-value]

    # ---------- events ----------
    def append_event(self, run_id: str, type: str, payload: dict | None) -> int:
        with self.lock:
            seq = self.db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
            self.db.execute("INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)", (run_id, seq, now(), type, json.dumps(redact(payload or {}))))
        return seq

    def events(self, run_id: str, after: int = 0, limit: int | None = None) -> list[dict]:
        if limit is None:
            rows = self.db.execute("SELECT seq, ts, type, payload FROM events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, after))
        else:
            rows = self.db.execute(
                "SELECT seq, ts, type, payload FROM (SELECT seq, ts, type, payload FROM events WHERE run_id=? AND seq>? ORDER BY seq DESC LIMIT ?) ORDER BY seq",
                (run_id, after, limit),
            )
        return [{"seq": r["seq"], "ts": r["ts"], "type": r["type"], "payload": json.loads(r["payload"] or "{}")} for r in rows]
