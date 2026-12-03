"""Runs headless Claude Code (`claude -p --output-format stream-json`) or a sequence of steps, records every event
in the store and fans events out to live subscribers (the SSE route).

Claude Code is driven only through flags and its JSON event stream (never a TTY); every flag used lives in build_argv.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import signal
import uuid
from typing import Any, AsyncIterator

from .private import redact
from .store import Store, now
from .paths import scripts_dir as shipped_scripts_dir, setting_dir

TERMINAL = {"done", "blocked", "failed", "stopped", "interrupted"}
STREAM_LIMIT = 16 * 1024 * 1024  # a single tool result line can be large
HUB_ONLY_ENV = ("GITHUB_TOKEN", "GH_TOKEN", "DEVTOLI_TOKEN", "AGENT_GH_PAT")  # never handed to the agent
SECRET_ENV = ("LLM_API_KEY",)  # the OpenHands engine's model key: never in any child's environment (it goes to the bridge over stdin)
CLAUDE_ONLY_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")  # Claude Code's login: never handed to an OpenHands run
SCRIPTS_DIR = shipped_scripts_dir()  # oh_bridge.py: the checkout's scripts/, or the copy inside the package
ENGINES = ("claude", "openhands")


def openhands_python() -> Path:
    return Path(os.environ.get("DEVTOLI_OPENHANDS_PYTHON") or setting_dir("OPENHANDS_DIR", "openhands") / ".venv" / "bin" / "python").expanduser()


def openhands_available() -> bool:
    """The OpenHands engine can run: its venv exists (scripts/setup-openhands.sh) and a model key is set."""
    return openhands_python().exists() and bool(os.environ.get("LLM_API_KEY"))


def openhands_state_dir(repo: str | None) -> Path:
    """Each repo keeps its own OpenHands conversations (the front desk's live under cockpit/assistant)."""
    base = setting_dir("OPENHANDS_DIR", "openhands") / "state"
    parts = [p for p in (repo or "cockpit/assistant").split("/") if p and p not in (".", "..")] or ["cockpit", "assistant"]
    return base.joinpath(*parts)
RESULT_KEEP = ("subtype", "is_error", "result", "session_id", "total_cost_usd", "num_turns", "duration_ms",
               "duration_api_ms", "structured_output", "permission_denials", "stop_reason", "usage")


def _scalars(d: dict) -> dict:
    return {k: v for k, v in d.items() if isinstance(v, (str, int, float, bool)) or v is None}


def _limit(value: int | None, env: str, default: int) -> int:
    return max(1, int(value if value is not None else os.environ.get(env) or default))


def _text_of(content: Any, limit: int = 4000) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    else:
        text = "" if content is None else json.dumps(content)
    return text if len(text) <= limit else text[:limit] + f"\n… ({len(text) - limit} more chars)"


def kill_stray(runs: list[dict]) -> int:
    """End the process groups of runs whose owning process is gone (their rows are being marked interrupted)."""
    n = 0
    for r in runs:
        pid = r.get("pid")
        if not pid:
            continue
        try:
            os.killpg(int(pid), signal.SIGTERM)
            n += 1
        except (ProcessLookupError, PermissionError, OSError):
            continue
    return n


class RunTimeout(Exception):
    def __init__(self, limit: float) -> None:
        super().__init__(f"timed out after {limit:.0f}s")
        self.limit = limit


GOD_MODES = ("god", "all", "admin", "bypass", "bypasspermissions")
# Guarded mode: the assistant and its workers are allowed a named list of gh commands (ChatThreads.GUARDED_TOOLS). This
# deny layer sits on top of it and wins over any allow rule: nothing that hands out credentials, changes the account,
# deletes things or reaches the raw API, no reading a local file into a public comment (--body-file), no merge past
# branch protection (--admin). A limit on what is asked for, not a sandbox.
ASSISTANT_DENY = ["Bash(gh * --body-file*)", "Bash(gh * -F *)", "Bash(gh * --admin*)", "Bash(gh * --web*)",
                  "Bash(gh repo clone *)", "Bash(gh release download *)", "Bash(gh run download *)", "Bash(gh gist *)", "Bash(gh workflow run *)",
                  "Bash(gh auth *)", "Bash(gh secret *)", "Bash(gh variable *)", "Bash(gh ssh-key *)", "Bash(gh gpg-key *)", "Bash(gh config *)",
                  "Bash(gh alias *)", "Bash(gh extension *)", "Bash(gh codespace *)", "Bash(gh api *)", "Bash(gh repo delete *)", "Bash(gh repo edit *)",
                  "Bash(gh repo archive *)", "Bash(gh repo rename *)", "Bash(gh repo deploy-key *)", "Bash(gh release delete *)",
                  "Bash(gh workflow disable *)"]


def is_god(permissions: str | None) -> bool:
    return (permissions or "").strip().lower() in GOD_MODES


class RunnerDraining(RuntimeError):
    """This instance is being rolled out; it finishes what it has and takes nothing new (the gateway already sends new
    work to the replacement)."""


class Runner:
    def __init__(self, store: Store, claude_bin: str = "claude", max_parallel: int = 3, env: dict | None = None,
                 settings_file: str | None = None, scripts_dir: str | os.PathLike | None = None, instance_url: str | None = None,
                 permissions: str | None = None, max_parallel_chats: int | None = None, max_parallel_workers: int | None = None) -> None:
        self.store = store
        self.claude_bin = claude_bin
        self.env = env or {}
        self.settings_file = settings_file  # extra --settings layer (the template deny list) for every *agent* run (guarded mode only)
        # "guarded" (default): each run keeps its own permission mode and coding agents get the template's allow/deny lists
        # (no push, no merge, no secrets, no .github edits). "god" is an explicit opt-in: every run gets bypassPermissions
        # and ignores the repo's own .claude/settings.json, so no tool call is ever blocked.
        self.permissions = (permissions or os.environ.get("DEVTOLI_AGENT_PERMISSIONS") or "guarded").strip().lower()
        self.scripts_dir = str(scripts_dir) if scripts_dir else None  # devtolictl for chat runs
        self.max_parallel = max(1, int(max_parallel))
        # chats and workers get pools of their own: the front desk must never sit "queued" behind coding agents (and
        # ChatThreads.busy() would then turn every following message into a queued side agent)
        self.max_parallel_chats = _limit(max_parallel_chats, "DEVTOLI_MAX_PARALLEL_CHATS", 6)
        self.max_parallel_workers = _limit(max_parallel_workers, "DEVTOLI_MAX_PARALLEL_WORKERS", 4)
        # wall-clock limits: a hung claude must not hold a pool slot forever (seconds; 0 = no limit)
        self.timeouts = {"agent": _limit(None, "DEVTOLI_RUN_TIMEOUT", 7200), "chat": _limit(None, "DEVTOLI_RUN_TIMEOUT_CHAT", 900),
                         "worker": _limit(None, "DEVTOLI_RUN_TIMEOUT_WORKER", 3600)}
        # Which process owns a run: the instance URL the supervisor gave this service (None when running as one process).
        self.instance_url = instance_url if instance_url is not None else (os.environ.get("DEVTOLI_INSTANCE_URL") or None)
        self.draining = False
        self.hook_errors = 0  # finish hooks that raised (logged, counted on /api/health)
        self._sems: dict[str, asyncio.Semaphore] = {}  # one pool per kind, each created inside the running loop
        self._tasks: dict[str, asyncio.Task] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._subs: dict[str, set[asyncio.Queue]] = {}
        self._stopping: set[str] = set()
        self._spawning: set[str] = set()  # runs whose claude is being started right now: never cancel those (see stop)
        self._hooks: list = []  # async callables(run) invoked after a run reaches a terminal state

    # ---------- ownership and rollouts ----------
    def has(self, run_id: str) -> bool:
        """True while this process is executing the run (its events are fanned out here; stop works here)."""
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    def active(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())

    def drain(self) -> int:
        self.draining = True
        return self.active()

    def _claim(self, run: dict) -> None:
        if self.draining:
            raise RunnerDraining("this instance is draining; retry through the gateway")
        if self.instance_url:
            self.store.update_run(run["id"], owner=self.instance_url)

    # ---------- pure helpers ----------
    def available(self, engine: str | None = None) -> bool:
        if engine == "openhands":
            return openhands_available()
        return shutil.which(self.claude_bin) is not None

    def engines(self) -> dict[str, bool]:
        return {"claude": self.available(), "openhands": openhands_available()}  # subclasses (the demo runner) override available()

    @staticmethod
    def build_openhands_argv(run: dict) -> list[str]:
        """The OpenHands engine: scripts/oh_bridge.py under the OpenHands venv, speaking stream-json like `claude -p`."""
        argv = [str(openhands_python()), str(SCRIPTS_DIR / "oh_bridge.py"), "--workspace", run.get("cwd") or os.getcwd(),
                "--prompt", run.get("prompt") or "", "--state-dir", str(openhands_state_dir(run.get("repo"))),
                "--max-iterations", str(min(500, max(10, int(run.get("max_turns") or 40) * 3)))]
        if run.get("system_prompt"):
            argv += ["--system-prompt", run["system_prompt"]]
        if run.get("resume_session"):
            argv += ["--resume", run["resume_session"]]
        if run.get("model"):
            argv += ["--model", run["model"]]
        if run.get("budget_usd") is not None:
            argv += ["--max-budget-usd", str(run["budget_usd"])]
        if run.get("agent_name"):
            argv += ["--agent-name", run["agent_name"]]
        argv.append("--secrets-stdin")
        return argv

    def _secrets_for(self, run: dict) -> dict:
        """What the OpenHands bridge reads from stdin: the model key, which never appears in a process environment."""
        env = {**os.environ, **self.env}
        return {"LLM_API_KEY": env.get("LLM_API_KEY", "")}

    @staticmethod
    def build_argv(run: dict, claude_bin: str = "claude", settings_file: str | None = None, permissions: str = "guarded") -> list[str]:
        if run.get("engine") == "openhands":
            return Runner.build_openhands_argv(run)
        god = is_god(permissions)
        mode = run.get("permission_mode") or "acceptEdits"
        if mode == "bypassPermissions" and not god:  # the API refuses this; a row from elsewhere still never bypasses in guarded mode
            mode = "acceptEdits"
        argv = [claude_bin, "-p", run.get("prompt") or "",
                "--output-format", "stream-json", "--verbose",
                "--permission-mode", "bypassPermissions" if god else mode,
                "--max-turns", str(run.get("max_turns") or 40)]
        if run.get("model"):
            argv += ["--model", run["model"]]
        if run.get("effort"):
            argv += ["--effort", run["effort"]]
        if run.get("budget_usd") is not None:
            argv += ["--max-budget-usd", str(run["budget_usd"])]
        if run.get("resume_session"):
            argv += ["--resume", run["resume_session"]]
        else:
            argv += ["--session-id", str(uuid.uuid4())]
        if run.get("system_prompt"):
            argv += ["--append-system-prompt", run["system_prompt"]]
        if run.get("allowed_tools"):
            argv += ["--allowedTools", *run["allowed_tools"]]
        if not god and run.get("kind") in ("chat", "worker"):
            argv += ["--disallowedTools", *ASSISTANT_DENY]
        sf = run.get("settings_file") or settings_file
        if god:
            # deny rules apply even in bypassPermissions mode, so the repo's project settings (deny lists, hooks) are not loaded at all
            argv += ["--setting-sources", "user"]
        elif sf and run.get("kind", "agent") == "agent":  # the template deny list is for coding agents, not the assistant
            argv += ["--settings", sf]
        return argv

    @staticmethod
    def parse_line(line: str) -> tuple[str, dict]:
        try:
            d = json.loads(line)
        except ValueError:
            return "raw", {"line": line}
        if not isinstance(d, dict) or not isinstance(d.get("type"), str):
            return "raw", {"line": line}
        t = d["type"]
        msg = d.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        if t == "assistant":
            blocks = []
            for c in content or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text":
                    blocks.append({"type": "text", "text": c.get("text", "")})
                elif c.get("type") == "tool_use":
                    blocks.append({"type": "tool_use", "id": c.get("id"), "name": c.get("name"), "input": c.get("input", {})})
                else:
                    blocks.append({"type": c.get("type")})
            out = {"blocks": blocks}
            if d.get("parent_tool_use_id"):
                out["parent_tool_use_id"] = d["parent_tool_use_id"]
            return "assistant", out
        if t == "user":
            blocks = []
            for c in content or []:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    blocks.append({"type": "tool_result", "tool_use_id": c.get("tool_use_id"),
                                   "content": _text_of(c.get("content")), "is_error": bool(c.get("is_error"))})
                elif isinstance(c, dict) and c.get("type") == "text":
                    blocks.append({"type": "text", "text": c.get("text", "")})
            return "user", {"blocks": blocks}
        if t == "system":
            out = _scalars(d)
            out.pop("type", None)
            if d.get("subtype") == "init":
                out["tools"] = len(d.get("tools") or [])
            return "system", out
        if t == "result":
            return "result", {k: d[k] for k in RESULT_KEEP if k in d}
        out = _scalars(d)
        out.pop("type", None)
        return t, out

    @staticmethod
    def status_from_result(payload: dict, returncode: int | None) -> str:
        if payload.get("is_error"):
            return "failed"
        if str(payload.get("subtype", "")).startswith("error"):
            return "failed"
        if returncode not in (0, None) and "is_error" not in payload:
            return "failed"
        so = payload.get("structured_output")
        if isinstance(so, dict):
            if so.get("status") == "blocked":
                return "blocked"
            if so.get("status") == "failed":
                return "failed"
        return "done"

    # ---------- subscriptions ----------
    def subscribe(self, run_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        run = self.store.run(run_id)
        task = self._tasks.get(run_id)
        finished = (run is not None and run["status"] in TERMINAL) or (task is not None and task.done())
        if finished:
            q.put_nowait(None)
        else:
            self._subs.setdefault(run_id, set()).add(q)
        return q

    def unsubscribe(self, run_id: str, q: asyncio.Queue) -> None:
        subs = self._subs.get(run_id)
        if subs:
            subs.discard(q)

    def _emit(self, run_id: str, type: str, payload: dict) -> None:
        payload = redact(payload)  # a tool may print a credential; it must not reach the database, the page or a log
        seq = self.store.append_event(run_id, type, payload)
        item = {"seq": seq, "ts": now(), "type": type, "payload": payload}
        for q in list(self._subs.get(run_id, ())):
            q.put_nowait(item)

    def on_finish(self, hook) -> None:
        self._hooks.append(hook)

    def _finish(self, run_id: str, hooks: bool = True) -> None:
        """Close the run's subscriptions and, unless told otherwise, run the finish hooks (the front desk's report
        relay). A run whose task was cancelled by the event loop shutting down must not start new work: on Linux the
        loop would then wait forever for a child it is no longer watching."""
        for q in self._subs.pop(run_id, set()):
            q.put_nowait(None)
        self._procs.pop(run_id, None)
        self._stopping.discard(run_id)
        if hooks and self._hooks:
            run = self.store.run(run_id)
            for hook in self._hooks:
                asyncio.create_task(self._hooked(hook, run))

    async def _hooked(self, hook, run: dict | None) -> None:
        try:
            await hook(run)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a hook's failure must be seen, not dropped with the task
            self.hook_errors += 1
            print(f"finish hook {getattr(hook, '__qualname__', hook)} failed for run {(run or {}).get('id')}: {type(e).__name__}: {e}", flush=True)

    # ---------- lifecycle ----------
    def _semaphore(self, kind: str = "agent") -> asyncio.Semaphore:
        pool = kind if kind in ("chat", "worker") else "agent"
        if pool not in self._sems:
            size = {"chat": self.max_parallel_chats, "worker": self.max_parallel_workers}.get(pool, self.max_parallel)
            self._sems[pool] = asyncio.Semaphore(size)
        return self._sems[pool]

    async def launch(self, run: dict) -> dict:
        self._claim(run)
        self._tasks[run["id"]] = asyncio.create_task(self._run_agent(run))
        return self.store.run(run["id"])  # type: ignore[return-value]

    async def launch_steps(self, run: dict, steps: AsyncIterator[tuple[str, dict]]) -> dict:
        self._claim(run)
        self._tasks[run["id"]] = asyncio.create_task(self._run_steps(run, steps))
        return self.store.run(run["id"])  # type: ignore[return-value]

    async def wait(self, run_id: str) -> None:
        task = self._tasks.get(run_id)
        if task:
            await asyncio.gather(task, return_exceptions=True)

    async def stop(self, run_id: str) -> bool:
        """Stop a run: signal its process group, or cancel a run still waiting for a slot. A run whose process is being
        spawned at this moment is only marked: cancelling asyncio mid-spawn leaves it waiting forever for pipes that
        never connect (seen on Linux), so _run_agent kills the child itself as soon as it exists."""
        task = self._tasks.get(run_id)
        if task is None or task.done():
            return False
        self._stopping.add(run_id)
        proc = self._procs.get(run_id)
        if proc is None:
            if run_id not in self._spawning:
                task.cancel()
            return True
        if proc.returncode is None:
            self._signal(proc, signal.SIGTERM)
            asyncio.get_running_loop().call_later(5, self._signal, proc, signal.SIGKILL)
        return True

    async def shutdown(self, timeout: float = 15.0) -> int:
        """The process is going away: take nothing new, stop every run (they end as `stopped`) and wait for them, so
        the event loop never has to cancel a task mid-spawn. Returns how many runs were still going."""
        self.draining = True
        going = [rid for rid, t in self._tasks.items() if not t.done()]
        for rid in going:
            await self.stop(rid)
        tasks = [t for t in self._tasks.values() if not t.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        return len(going)

    @staticmethod
    def _signal(proc: asyncio.subprocess.Process, sig: int) -> None:
        """Signal the whole process group (claude plus anything it started, e.g. a dev server)."""
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                pass

    async def follow_up(self, run_id: str, message: str) -> dict:
        parent = self.store.run(run_id)
        if not parent or not parent.get("session_id"):
            raise ValueError("this run has no session to resume yet")
        child = self.store.insert_run(
            repo=parent["repo"], kind="agent", title=parent.get("title"), prompt=message, mode=parent.get("mode"),
            cwd=parent.get("cwd"), worktree=parent.get("worktree"), branch=parent.get("branch"),
            model=parent.get("model"), effort=parent.get("effort"), permission_mode=parent.get("permission_mode"),
            max_turns=parent.get("max_turns"), budget_usd=parent.get("budget_usd"), system_prompt=parent.get("system_prompt"),
            resume_session=parent["session_id"], parent_id=run_id, engine=parent.get("engine"),  # the same engine continues the session
        )
        return await self.launch(child)

    def _child_env(self, run: dict) -> dict:
        env = {**os.environ, **self.env}
        if self.scripts_dir:
            env["PATH"] = f"{self.scripts_dir}{os.pathsep}{env.get('PATH', '')}"
        env.setdefault("DEVTOLI_URL", f"http://127.0.0.1:{os.environ.get('DEVTOLI_PORT', '8080')}")
        if run.get("id"):
            env["DEVTOLI_RUN_ID"] = run["id"]  # lets devtolictl say which run is calling (e.g. the front desk assigning work)
        keep_gh = env.get("DEVTOLI_AGENT_KEEP_GH_TOKEN") == "1"  # opt in (Docker) so the agent can use gh with the hub's PAT
        for name in HUB_ONLY_ENV:
            if keep_gh and name in ("GITHUB_TOKEN", "GH_TOKEN"):
                continue
            env.pop(name, None)
        for name in SECRET_ENV:
            env.pop(name, None)
        if run.get("engine") == "openhands":
            for name in CLAUDE_ONLY_ENV:
                env.pop(name, None)
        if env.get("PHOENIX_ENDPOINT") and run.get("repo"):
            env.setdefault("PHOENIX_PROJECT", run["repo"])
        return env

    async def _run_agent(self, run: dict) -> None:
        rid = run["id"]
        hooks = True
        try:
            async with self._semaphore(run.get("kind") or "agent"):
                if rid in self._stopping:
                    self.store.update_run(rid, status="stopped", ended_at=now())
                    return
                argv = self.build_argv(run, self.claude_bin, self.settings_file, self.permissions)
                self.store.update_run(rid, status="running", started_at=now())
                self._spawning.add(rid)
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *argv, cwd=run.get("cwd") or None, env=self._child_env(run),
                        stdin=asyncio.subprocess.PIPE if run.get("engine") == "openhands" else asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=STREAM_LIMIT, start_new_session=True,
                    )
                except (OSError, ValueError) as e:
                    msg = f"could not start {argv[0]}: {e}"
                    self._emit(rid, "error", {"message": msg})
                    self.store.update_run(rid, status="failed", error=msg, ended_at=now())
                    return
                finally:
                    self._spawning.discard(rid)
                self._procs[rid] = proc
                self.store.update_run(rid, pid=proc.pid)  # so a later process can end it if this one dies
                if proc.stdin is not None:  # the OpenHands bridge: secrets over stdin, then EOF
                    try:
                        proc.stdin.write(json.dumps(self._secrets_for(run)).encode())
                        await proc.stdin.drain()
                        proc.stdin.close()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                if rid in self._stopping:  # stop() arrived while the child was being spawned
                    self._signal(proc, signal.SIGTERM)
                    asyncio.get_running_loop().call_later(5, self._signal, proc, signal.SIGKILL)
                stderr_task = asyncio.create_task(proc.stderr.read())  # type: ignore[union-attr]
                result: dict | None = None
                fields: dict[str, Any] = {}
                limit = float(run.get("timeout_s") or self.timeouts.get(run.get("kind") or "agent") or self.timeouts["agent"])
                deadline = asyncio.get_running_loop().time() + limit
                try:
                    while True:
                        left = deadline - asyncio.get_running_loop().time()
                        if left <= 0:
                            raise RunTimeout(limit)
                        try:
                            line = await asyncio.wait_for(proc.stdout.readline(), timeout=left)  # type: ignore[union-attr]
                        except asyncio.TimeoutError:
                            raise RunTimeout(limit) from None
                        if not line:
                            break
                        text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not text.strip():
                            continue
                        etype, payload = self.parse_line(text)
                        if etype == "system" and payload.get("subtype") == "init" and payload.get("session_id"):
                            self.store.update_run(rid, session_id=payload["session_id"])
                        if etype == "result":
                            result = payload
                        self._emit(rid, etype, payload)
                except RunTimeout as e:
                    self._signal(proc, signal.SIGTERM)
                    asyncio.get_running_loop().call_later(5, self._signal, proc, signal.SIGKILL)
                    msg = f"timed out after {int(e.limit)}s (DEVTOLI_RUN_TIMEOUT*)"
                    fields.update(status="failed", error=msg)
                    self._emit(rid, "error", {"message": msg})
                except Exception as e:  # noqa: BLE001 - a broken stream (over-long line, db error) must not orphan claude
                    self._signal(proc, signal.SIGKILL)
                    msg = f"stream aborted: {type(e).__name__}: {e}"[:2000]
                    fields.update(status="failed", error=msg)
                    try:
                        self._emit(rid, "error", {"message": msg})
                    except Exception:  # noqa: BLE001 - the store itself may be what failed
                        pass
                code = await proc.wait()
                stderr_task.cancel()
                try:
                    err = (await stderr_task).decode("utf-8", errors="replace")[-2000:]
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    err = ""
                fields["ended_at"] = now()
                if "status" in fields:
                    pass
                elif rid in self._stopping:
                    fields["status"] = "stopped"
                elif result is not None:
                    fields.update(status=self.status_from_result(result, code), result=result,
                                  cost_usd=result.get("total_cost_usd"), turns=result.get("num_turns"))
                    if result.get("session_id"):
                        fields["session_id"] = result["session_id"]
                    if fields["status"] == "failed":
                        fields["error"] = str(result.get("result") or err or f"claude exited with {code}")[:2000]
                else:
                    fields.update(status="failed", error=err or f"claude exited with {code} without a result")
                    self._emit(rid, "error", {"message": fields["error"]})
                self.store.update_run(rid, **fields)
        except asyncio.CancelledError:
            self.store.update_run(rid, status="stopped", ended_at=now())
            hooks = rid in self._stopping  # an operator's stop: report it; a loop shutdown: do not start anything
        finally:
            self._finish(rid, hooks=hooks)

    async def _run_steps(self, run: dict, steps: AsyncIterator[tuple[str, dict]]) -> None:
        rid = run["id"]
        hooks = True
        self.store.update_run(rid, status="running", started_at=now())
        try:
            async for etype, payload in steps:
                self._emit(rid, etype, payload)
                if rid in self._stopping:
                    raise asyncio.CancelledError
            self.store.update_run(rid, status="done", ended_at=now())
        except asyncio.CancelledError:
            self.store.update_run(rid, status="stopped", ended_at=now())
            hooks = rid in self._stopping
        except Exception as e:  # noqa: BLE001 - any step failure ends the run with the message
            msg = f"{type(e).__name__}: {e}"
            self._emit(rid, "error", {"message": msg})
            self.store.update_run(rid, status="failed", error=msg, ended_at=now())
        finally:
            self._finish(rid, hooks=hooks)
