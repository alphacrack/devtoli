"""devtolictl: the cockpit's command line, used by the chat/voice assistant and by you. Stdlib only, so it also runs
outside the hub's virtualenv. `main(argv, call)` takes an injectable transport for tests."""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

Call = Callable[[str, str, Any], Any]

DECISIONS = ("approve", "reject", "spec", "retry")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="devtolictl", description="Operate the devtoli cockpit: repos, runs, tasks, approvals.")
    p.add_argument("--json", action="store_true", help="print the raw JSON reply")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print the raw JSON reply")

    class Sub(argparse._SubParsersAction):  # every subcommand also accepts --json after its name
        def add_parser(self, name, **kw):
            kw.setdefault("parents", [common])
            return super().add_parser(name, **kw)

    p.register("action", "parsers", Sub)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="hub health: mode, runner, repos in scope")
    sub.add_parser("repos", help="repos with onboarding health")
    sub.add_parser("inbox", help="what needs you: approvals, questions, failed runs/CI, PRs")
    r = sub.add_parser("runs", help="recent runs"); r.add_argument("--repo"); r.add_argument("--status"); r.add_argument("--limit", type=int, default=20)
    sub.add_parser("run", help="one run with its follow-ups").add_argument("id")
    t = sub.add_parser("tail", help="a run's live feed: last messages and tool calls"); t.add_argument("id"); t.add_argument("--lines", type=int, default=20)
    g = sub.add_parser("assign", help="hand a task to a named worker agent; prints the worker's name"); g.add_argument("task"); g.add_argument("--repo"); g.add_argument("--category")
    g.add_argument("--engine", choices=["claude", "openhands"], help="what runs the worker (default: the cockpit's DEVTOLI_ENGINE)")
    rm = sub.add_parser("remember", help="save a short durable note (scope: assistant, or a worker category)"); rm.add_argument("text"); rm.add_argument("--category"); rm.add_argument("--tag", action="append", default=[])
    rc = sub.add_parser("recall", help="find notes in memory"); rc.add_argument("query", nargs="?"); rc.add_argument("--category"); rc.add_argument("--limit", type=int, default=8)
    pm = sub.add_parser("promote", help="mark a worker's candidate note as trusted"); pm.add_argument("id"); pm.add_argument("--category", required=True)
    l = sub.add_parser("launch", help="start headless Claude Code on a repo")
    l.add_argument("repo"); l.add_argument("--prompt", required=True); l.add_argument("--title")
    l.add_argument("--mode", choices=["worktree", "local"], default="worktree"); l.add_argument("--model"); l.add_argument("--effort")
    l.add_argument("--permission-mode", dest="permission_mode"); l.add_argument("--max-turns", dest="max_turns", type=int); l.add_argument("--budget", type=float)
    l.add_argument("--engine", choices=["claude", "openhands"], help="what runs the agent (default: the cockpit's DEVTOLI_ENGINE)")
    m = sub.add_parser("message", help="follow up in a finished run's session"); m.add_argument("id"); m.add_argument("text")
    sub.add_parser("stop", help="stop a running run").add_argument("id")
    sub.add_parser("diff", help="diff of a worktree run").add_argument("id")
    pr = sub.add_parser("pr", help="push a worktree run and open its PR"); pr.add_argument("id"); pr.add_argument("--title"); pr.add_argument("--body")
    sub.add_parser("onboard", help="clone + wire a repo into the pipeline").add_argument("repo")
    sub.add_parser("health", help="recompute a repo's onboarding health").add_argument("repo")
    pr_ = sub.add_parser("prune", help="drop old events, feed lines, reports and runs now (the daily job does it too)"); pr_.add_argument("--keep-days", type=int, dest="keep_days")
    d = sub.add_parser("delegate", help="turn a story into a GitHub issue (pipeline) or a local run")
    d.add_argument("repo"); d.add_argument("--title", required=True); d.add_argument("--story", default="")
    d.add_argument("--criteria", action="append", default=[]); d.add_argument("--out-of-scope", dest="out_of_scope"); d.add_argument("--notes")
    d.add_argument("--route", choices=["github", "local"], default="github"); d.add_argument("--model"); d.add_argument("--budget", type=float)
    i = sub.add_parser("issue", help="an issue with its comments (spec, questions)"); i.add_argument("repo"); i.add_argument("n", type=int)
    for name, help_ in (("approve", "approve a spec: spec:ready -> agent:build"), ("reject", "reject a spec with a reason"),
                        ("spec", "ask for a spec: add agent:spec"), ("retry", "re-run the spec after answering: agent:blocked -> agent:spec")):
        x = sub.add_parser(name, help=help_); x.add_argument("repo"); x.add_argument("n", type=int); x.add_argument("--reason", default="")
    return p


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, [], "")}


def request_for(a: argparse.Namespace) -> tuple[str, str, Any]:
    c = a.cmd
    if c == "status":
        return "GET", "/api/health", None
    if c == "repos":
        return "GET", "/api/repos", None
    if c == "inbox":
        return "GET", "/api/inbox", None
    if c == "runs":
        q = urllib.parse.urlencode(_clean({"repo": a.repo, "status": a.status, "limit": a.limit}))
        return "GET", f"/api/runs?{q}", None
    if c == "run":
        return "GET", f"/api/runs/{a.id}", None
    if c == "tail":
        return "GET", f"/api/runs/{a.id}/tail?n={a.lines}", None
    if c == "assign":
        import os
        return "POST", "/api/chat/assign", _clean({"task": a.task, "repo": a.repo, "caller": os.environ.get("DEVTOLI_RUN_ID"), "category": a.category, "engine": a.engine})
    if c == "remember":
        import os
        return "POST", "/api/memory", _clean({"scope": a.category or "assistant", "text": a.text, "tags": a.tag, "caller": os.environ.get("DEVTOLI_RUN_ID")})
    if c == "promote":
        return "POST", f"/api/memory/{a.category}/{a.id}/promote", {}
    if c == "recall":
        q = urllib.parse.urlencode(_clean({"scope": a.category or "assistant", "q": a.query, "k": a.limit}))
        return "GET", f"/api/memory?{q}", None
    if c == "launch":
        return "POST", "/api/runs", _clean({"repo": a.repo, "prompt": a.prompt, "title": a.title, "mode": a.mode, "model": a.model, "effort": a.effort,
                                             "permission_mode": a.permission_mode, "max_turns": a.max_turns, "budget_usd": a.budget, "engine": a.engine})
    if c == "message":
        return "POST", f"/api/runs/{a.id}/message", {"message": a.text}
    if c == "stop":
        return "POST", f"/api/runs/{a.id}/stop", {}
    if c == "diff":
        return "GET", f"/api/runs/{a.id}/diff", None
    if c == "pr":
        return "POST", f"/api/runs/{a.id}/pr", _clean({"title": a.title, "body": a.body})
    if c == "onboard":
        return "POST", f"/api/repos/{a.repo}/onboard", {}
    if c == "prune":
        return "POST", "/api/prune" + (f"?keep_days={a.keep_days}" if a.keep_days else ""), {}
    if c == "health":
        return "POST", f"/api/repos/{a.repo}/health", {}
    if c == "delegate":
        return "POST", "/api/tasks", _clean({"repo": a.repo, "title": a.title, "story": a.story, "acceptance": a.criteria, "out_of_scope": a.out_of_scope,
                                              "notes": a.notes, "route": a.route, "model": a.model, "budget_usd": a.budget})
    if c == "issue":
        return "GET", f"/api/issues/{a.repo}/{a.n}", None
    if c in DECISIONS:
        return "POST", f"/api/issues/{a.repo}/{a.n}/{c}", {"reason": a.reason}
    raise SystemExit(2)


# ---------- rendering: short lines a model (or a person) can read ----------
def _line(d: dict, keys: tuple[str, ...]) -> str:
    parts = []
    for k in keys:
        v = d.get(k)
        if v in (None, "", [], {}):
            continue
        if k == "cost_usd":
            v = f"${float(v):.2f}"
        parts.append(f"{k}={v}" if k not in ("title", "ref", "full_name", "id", "number") else str(v))
    return "  ".join(parts)


def render(cmd: str, out: Any) -> str:
    if isinstance(out, list):
        if cmd == "recall":
            return "\n".join(f"- [{e.get('ts', '')[:10]}] {e.get('text')}" + (f"  (tags: {','.join(e['tags'])})" if e.get("tags") else "") + (f"  (candidate {e.get('id')})" if e.get("status") == "candidate" else "") for e in out) or "Nothing remembered yet."
        if cmd == "inbox":
            return "\n".join(f"[{i.get('kind')}] {_line(i, ('ref', 'title', 'run_id', 'url'))}" for i in out) or "Nothing waiting on you."
        if cmd == "runs":
            return "\n".join(_line(r, ("id", "status", "repo", "title", "mode", "cost_usd", "pr_url")) for r in out) or "No runs."
        if cmd == "repos":
            return "\n".join(f"{r.get('full_name')}  {r.get('score')}  {'onboarded' if r.get('onboarded') else 'not onboarded'}  running={r.get('running', 0)} waiting={r.get('waiting', 0)}" for r in out)
        return "\n".join(json.dumps(x) for x in out)
    if isinstance(out, dict):
        if cmd == "issue":
            lines = [f"{out.get('repo')}#{out.get('number')} {out.get('title')}  labels={','.join(out.get('labels', []))}  {out.get('url')}", "", (out.get("body") or "").strip()]
            for c in out.get("comments", [])[-3:]:
                lines += ["", f"--- {c.get('author')} ({c.get('created')}):", (c.get("body") or "").strip()]
            return "\n".join(lines)
        if cmd in ("launch", "run", "message"):
            head = _line(out, ("id", "status", "repo", "title", "mode", "branch", "model", "cost_usd", "turns", "pr_url", "error"))
            res = out.get("result") or {}
            tail = ("\n" + str(res.get("result")).strip()) if isinstance(res, dict) and res.get("result") else ""
            kids = out.get("children") or []
            return head + (f"\nfollow-ups: {', '.join(k['id'] + ':' + k['status'] for k in kids)}" if kids else "") + tail
        if cmd == "delegate":
            if out.get("issue"):
                i = out["issue"]
                return f"issue created: {i.get('repo')}#{i.get('number')} {i.get('title')}  labels={','.join(i.get('labels', []))}  {i.get('url')}"
            if out.get("run"):
                return "run launched: " + _line(out["run"], ("id", "status", "repo", "title", "branch"))
        if cmd == "tail":
            r = out.get("run") or {}
            lines = [_line(r, ("id", "status", "repo", "title", "cost_usd", "error"))]
            for e in out.get("events") or []:
                t, p = e.get("type"), e.get("payload") or {}
                if t == "assistant":
                    for b in p.get("blocks", []):
                        if b.get("type") == "text" and b.get("text", "").strip():
                            lines.append(b["text"].strip())
                        elif b.get("type") == "tool_use":
                            i = b.get("input") or {}
                            lines.append(f"> {b.get('name')} {i.get('command') or i.get('file_path') or i.get('pattern') or json.dumps(i)[:80]}")
                elif t == "user":
                    for b in p.get("blocks", []):
                        if b.get("type") == "tool_result":
                            c_ = (b.get("content") or "").strip().splitlines()
                            lines.append(("  ! " if b.get("is_error") else "  = ") + (c_[0][:120] if c_ else "(empty)") + (f" … (+{len(c_) - 1} lines)" if len(c_) > 1 else ""))
                elif t in ("log", "raw"):
                    lines.append(p.get("line", ""))
                elif t == "error":
                    lines.append("error: " + str(p.get("message")))
                elif t == "result":
                    lines.append(f"result: {p.get('subtype')} cost=${float(p.get('total_cost_usd') or 0):.2f} turns={p.get('num_turns')}")
            return "\n".join(lines)
        if cmd == "health":
            bad = {k: v.get("detail") for k, v in out.items() if k != "score" and isinstance(v, dict) and v.get("ok") is False}
            return f"score={out.get('score')}" + ("".join(f"\n  {k}: {v}" for k, v in bad.items()) or "  (all checks pass)")
        if cmd == "onboard":
            return f"onboarding started: run {out.get('run_id')}"
        if cmd == "prune":
            return "pruned: " + ", ".join(f"{k}={v}" for k, v in out.items())
        if cmd == "assign":
            return f"assigned to {out.get('worker')} (run {out.get('run_id')}). Tell the user {out.get('worker')} is on it and that you will report back."
        if cmd == "remember":
            return f"remembered in {out.get('scope')} ({out.get('id')})"
        if cmd == "diff":
            return (out.get("stat") or "(no changes)") + "\n" + (out.get("patch") or "")[:6000]
        return "\n".join(f"{k}={json.dumps(v) if isinstance(v, (dict, list)) else v}" for k, v in out.items())
    return str(out)


def http_call(base: str, token: str | None) -> Call:
    base = base.rstrip("/")

    def call(method: str, path: str, body: Any = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json", **({"X-Devtoli-Token": token} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            try:
                detail = json.loads(detail).get("detail", detail)
            except ValueError:
                pass
            raise RuntimeError(f"HTTP {e.code}: {detail}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"cannot reach the hub at {base}: {e.reason}") from None
        return json.loads(raw) if raw else {}

    return call


def main(argv: list[str], call: Call | None = None) -> int:
    parser = build_parser()
    try:
        a = parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0) if e.code != 0 else 0
    if call is None:
        import os
        call = http_call(os.environ.get("DEVTOLI_URL", "http://127.0.0.1:8080"), os.environ.get("DEVTOLI_TOKEN"))
    method, path, body = request_for(a)
    try:
        out = call(method, path, body)
    except Exception as e:  # noqa: BLE001 - one line for the caller, exit 1
        print(str(e), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1) if a.json else render(a.cmd, out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
