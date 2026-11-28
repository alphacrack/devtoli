"""Durable memory for the front desk and the worker pools, one markdown file per scope under $DEVTOLI_DATA/memory.

Scopes: "assistant" (the front desk's own notes about the operator, preferences, decisions) and one per worker
category ("pr-merge", "ci-triage", "onboarding", …) shared by every worker of that category. Entries are short notes
the agents write themselves (`devtolictl remember`) and read back (`devtolictl recall`, and a brief injected into each
run). Human-readable files, no model needed to store or search; a semantic backend can replace `search` later.

Several processes share the directory (core writes notes, jobs reads briefs, voice reads `ignore:` rules): a scope is
re-read whenever its file changed on disk, and every change is made under a file lock with an atomic replace, so no
process ever serves a stale note or overwrites another's.
"""
from __future__ import annotations

import fcntl
import hashlib
import math
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .private import private_dir, private_file

STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "it", "its", "with", "by", "be", "as", "at", "this",
        "that", "are", "was", "were", "from", "has", "have", "had", "not", "but", "if", "then", "so", "we", "you", "i", "me", "my"}
HEADER = re.compile(r"^## (?P<ts>\S+) · (?P<id>[0-9a-f]{12})(?P<rest>(?: · [a-z]+: [^·]*)*)$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def tokens(text: str) -> set[str]:
    out = set()
    for t in re.findall(r"[a-z0-9][a-z0-9_.\-/]*", (text or "").lower()):
        t = t.strip("._-/")
        if len(t) < 2 or t in STOP:
            continue
        if len(t) > 4 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 4 and t.endswith("es"):
            t = t[:-2]
        elif len(t) > 3 and t.endswith("s"):
            t = t[:-1]
        out.add(t)
    return out


class FileMemory:
    def __init__(self, root: str | Path) -> None:
        self.root = private_dir(Path(root).expanduser())
        self._cache: dict[str, list[dict]] = {}
        self._stamp: dict[str, tuple[int, int] | None] = {}  # (mtime_ns, size) of the file each cached scope came from
        self.backend = "tokens"
        self._db: sqlite3.Connection | None = None
        try:  # SQLite FTS5 with the Porter stemmer: BM25 ranking, no dependencies (the files stay the source of truth)
            self._db = sqlite3.connect(":memory:", check_same_thread=False)
            self._db.execute("CREATE VIRTUAL TABLE mem USING fts5(scope UNINDEXED, id UNINDEXED, body, tokenize='porter unicode61')")
            self.backend = "fts5"
        except sqlite3.Error:
            self._db = None

    # ---------- files ----------
    @staticmethod
    def _safe(scope: str) -> str:
        s = re.sub(r"[^a-z0-9_.-]+", "-", (scope or "other").lower()).strip("-.")
        return s or "other"

    def _path(self, scope: str) -> Path:
        return self.root / f"{self._safe(scope)}.md"

    @staticmethod
    def _stat(p: Path) -> tuple[int, int] | None:
        try:
            st = p.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @contextmanager
    def _locked(self, scope: str):
        """Serialise changes to one scope across processes; the cache is dropped so the change applies to the file as it is."""
        lock = self.root / f".{self._safe(scope)}.lock"
        with open(lock, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                self._cache.pop(self._safe(scope), None)
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _load(self, scope: str) -> list[dict]:
        key = self._safe(scope)
        p = self._path(scope)
        stamp = self._stat(p)
        if key in self._cache and self._stamp.get(key) == stamp:
            return self._cache[key]
        entries: list[dict] = []
        if stamp is not None:
            cur: dict | None = None
            for line in p.read_text(errors="replace").splitlines():
                m = HEADER.match(line)
                if m:
                    meta = dict(re.findall(r" · ([a-z]+): ([^·]*)", m["rest"] or ""))
                    cur = {"id": m["id"], "ts": m["ts"], "tags": [t for t in meta.get("tags", "").strip().split(",") if t], "text": "", "scope": key,
                           "status": meta.get("status", "trusted").strip() or "trusted", "source": meta.get("source", "").strip() or None}
                    entries.append(cur)
                elif cur is not None and line.strip():
                    cur["text"] = (cur["text"] + "\n" + line).strip()
        self._cache[key] = entries
        self._stamp[key] = stamp
        self._reindex(key)
        return entries

    def _reindex(self, key: str) -> None:
        if not self._db:
            return
        self._db.execute("DELETE FROM mem WHERE scope=?", (key,))
        self._db.executemany("INSERT INTO mem (scope, id, body) VALUES (?, ?, ?)",
                             [(key, e["id"], e["text"] + " " + " ".join(e["tags"])) for e in self._cache.get(key, [])])
        self._db.commit()

    def _save(self, scope: str) -> None:
        entries = self._load(scope)
        lines = [f"# Memory: {self._safe(scope)}", ""]
        for e in entries:
            meta = ""
            if e.get("tags"):
                meta += f" · tags: {','.join(e['tags'])}"
            if e.get("status", "trusted") != "trusted":
                meta += f" · status: {e['status']}"
            if e.get("source"):
                meta += f" · source: {e['source']}"
            lines += [f"## {e['ts']} · {e['id']}{meta}", e["text"], ""]
        p = self._path(scope)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text("\n".join(lines))
        private_file(tmp)
        os.replace(tmp, p)
        self._stamp[self._safe(scope)] = self._stat(p)
        self._reindex(self._safe(scope))

    # ---------- api ----------
    def scopes(self) -> list[str]:
        out = []
        for p in sorted(self.root.glob("*.md")):
            if self._load(p.stem):
                out.append(p.stem)
        return out

    def all(self, scope: str) -> list[dict]:
        return [dict(e) for e in self._load(scope)]

    def add(self, scope: str, text: str, tags: list[str] | None = None, status: str = "trusted", source: str | None = None) -> dict:
        text = re.sub(r"\s+", " ", (text or "")).strip()
        if not text:
            raise ValueError("nothing to remember")
        eid = hashlib.sha1((self._safe(scope) + "\n" + text.lower()).encode()).hexdigest()[:12]
        with self._locked(scope):
            entries = self._load(scope)
            for e in entries:
                if e["id"] == eid:
                    return dict(e)
            e = {"id": eid, "ts": _now(), "tags": [t.strip() for t in (tags or []) if t.strip()], "text": text, "scope": self._safe(scope),
                 "status": "candidate" if status == "candidate" else "trusted", "source": source}
            entries.append(e)
            self._save(scope)
        return dict(e)

    def promote(self, scope: str, entry_id: str) -> bool:
        with self._locked(scope):
            for e in self._load(scope):
                if e["id"] == entry_id:
                    e["status"] = "trusted"
                    self._save(scope)
                    return True
        return False

    def forget(self, scope: str, entry_id: str) -> bool:
        with self._locked(scope):
            entries = self._load(scope)
            n = len(entries)
            entries[:] = [e for e in entries if e["id"] != entry_id]
            if len(entries) != n:
                self._save(scope)
                return True
        return False

    def search(self, scope: str, query: str, k: int = 5) -> list[dict]:
        entries = self._load(scope)
        q = tokens(query)
        if not entries or not q:
            return []
        if self._db:
            try:
                match = " OR ".join('"' + t.replace('"', "") + '"' for t in q)
                rows = self._db.execute("SELECT id FROM mem WHERE scope=? AND mem MATCH ? ORDER BY bm25(mem) LIMIT ?", (self._safe(scope), match, k)).fetchall()
                by = {e["id"]: e for e in entries}
                return [dict(by[r[0]]) for r in rows if r[0] in by]
            except sqlite3.Error:
                pass
        n = len(entries)
        toks = [tokens(e["text"] + " " + " ".join(e["tags"])) for e in entries]
        df = {t: sum(1 for et in toks if t in et) for t in q}
        scored = []
        for i, e in enumerate(entries):
            score = sum(math.log(1 + n / df[t]) for t in q if t in toks[i] and df[t])
            if score > 0:
                scored.append((score, i, e))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        return [dict(e) for _, _, e in scored[:k]]

    def brief(self, scope: str, query: str | None = None, k: int = 5) -> str:
        entries = self._load(scope)
        if not entries:
            return ""
        chosen: list[dict] = []
        seen = set()
        for e in (self.search(scope, query, k) if query else []) + list(reversed(entries)):
            if e["id"] in seen:
                continue
            seen.add(e["id"])
            chosen.append(e)
            if len(chosen) >= k:
                break
        chosen.sort(key=lambda e: e.get("status", "trusted") != "trusted")  # trusted notes first
        lines = [f"Memory ({self._safe(scope)}):"]
        for e in chosen:
            t = e["text"].replace("\n", " ")
            mark = " (candidate)" if e.get("status") == "candidate" else ""
            lines.append("- " + (t if len(t) <= 300 else t[:300] + "…") + mark)
        return "\n".join(lines)
