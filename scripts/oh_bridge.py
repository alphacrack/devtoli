#!/usr/bin/env python3
"""devtoli ↔ OpenHands bridge: one agent run on the OpenHands Software Agent SDK, speaking Claude Code's stream-json.

The cockpit's runner starts this instead of `claude -p` when a run's engine is `openhands`. It reads the task, runs an
OpenHands agent (terminal, file editor, task tracker) in the run's working directory and prints one JSON object per
line in the shape the runner already understands (`system`, `assistant`, `user`, `error`, `result`), so the dashboard,
the World, the feed and the front desk's report relay work unchanged. The conversation is persisted under
--state-dir, so a later run can `--resume` it (the runner passes the previous run's session id).

Runs under the OpenHands venv (scripts/setup-openhands.sh; Python 3.12). The LLM comes from the environment:
LLM_MODEL (LiteLLM name, e.g. anthropic/claude-sonnet-5-5), LLM_API_KEY, optional LLM_BASE_URL. The key is removed
from the process environment once the LLM holds it, so shell commands the agent runs cannot read it.

The event conversion (`convert`) works on plain dicts (an event's `model_dump()`), so it is unit-tested from the hub's
own venv without the SDK installed.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any

TOOLS = ("terminal", "file_editor", "task_tracker")
FINAL_TOOLS = ("finish",)


# ---------- pure conversion ----------
def _texts(items: Any) -> str:
    out = []
    for c in items or []:
        if isinstance(c, dict):
            if c.get("type") == "text" or "text" in c:
                out.append(str(c.get("text") or ""))
        elif isinstance(c, str):
            out.append(c)
    return "\n".join(t for t in out if t)


def _args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            d = json.loads(raw)
            return d if isinstance(d, dict) else {"value": d}
        except ValueError:
            return {"raw": raw}
    return {}


def convert(ev: dict, session_id: str) -> list[dict]:
    """One SDK event (as a dict) -> zero or more stream-json lines."""
    kind = ev.get("kind") or ev.get("type") or ""
    src = ev.get("source")
    if kind == "MessageEvent":
        if src != "agent":
            return []
        text = _texts((ev.get("llm_message") or {}).get("content"))
        if not text.strip():
            return []
        return [{"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}, "session_id": session_id}]
    if kind == "ActionEvent":
        content: list[dict] = []
        thought = _texts(ev.get("thought"))
        if thought.strip():
            content.append({"type": "text", "text": thought})
        call = ev.get("tool_call") or {}
        name = ev.get("tool_name") or call.get("name") or "tool"
        args = _args(call.get("arguments") if call else None) or _args(ev.get("action"))
        if name in FINAL_TOOLS:
            msg = str(args.get("message") or args.get("final_answer") or "").strip()
            if msg:
                content.append({"type": "text", "text": msg})
        else:
            content.append({"type": "tool_use", "id": ev.get("tool_call_id") or call.get("id") or ev.get("id"), "name": name, "input": args})
        return [{"type": "assistant", "message": {"role": "assistant", "content": content}, "session_id": session_id}] if content else []
    if kind == "ObservationEvent":
        if ev.get("tool_name") in FINAL_TOOLS:
            return []  # the finish tool only echoes the answer back
        obs = ev.get("observation") or {}
        text = obs.get("text") if isinstance(obs.get("text"), str) else _texts(obs.get("content"))
        if not text and isinstance(obs, dict):
            text = _texts(obs.get("to_llm_content")) or str(obs.get("output") or obs.get("result") or "")
        err = bool(obs.get("is_error") or obs.get("error"))
        return [{"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ev.get("tool_call_id"), "content": text or "", "is_error": err}]}}]
    if kind == "AgentErrorEvent":
        return [{"type": "error", "message": str(ev.get("error") or "agent error"), "tool_name": ev.get("tool_name")}]
    if kind == "ConversationErrorEvent":  # the run itself failed (iteration cap, budget, LLM errors): the reason must reach the run
        return [{"type": "error", "message": fatal_error_from(ev) or "conversation error"}]
    if kind == "UserRejectObservation":
        return [{"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ev.get("tool_call_id"), "content": str(ev.get("rejection_reason") or "rejected"), "is_error": True}]}}]
    if kind == "ConversationStateUpdateEvent" and ev.get("key") == "execution_status":
        return [{"type": "system", "subtype": "status", "status": str(ev.get("value")), "session_id": session_id}]
    return []


def fatal_error_from(ev: dict) -> str | None:
    if (ev.get("kind") or ev.get("type")) != "ConversationErrorEvent":
        return None
    code, detail = str(ev.get("code") or "").strip(), str(ev.get("detail") or "").strip()
    return f"{code}: {detail}" if code and detail else (detail or code or "conversation error")


def final_text_from(ev: dict) -> str | None:
    """The agent's answer, if this event carries one (a `finish` call or a plain agent message)."""
    kind = ev.get("kind") or ev.get("type") or ""
    if kind == "ActionEvent" and (ev.get("tool_name") or (ev.get("tool_call") or {}).get("name")) in FINAL_TOOLS:
        args = _args((ev.get("tool_call") or {}).get("arguments")) or _args(ev.get("action"))
        return str(args.get("message") or args.get("final_answer") or "").strip() or None
    if kind == "MessageEvent" and ev.get("source") == "agent":
        t = _texts((ev.get("llm_message") or {}).get("content")).strip()
        return t or None
    return None


# ---------- the run ----------
def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--workspace", required=True, help="working directory of the agent (the repo clone or worktree)")
    p.add_argument("--prompt", required=True, help="the task")
    p.add_argument("--system-prompt", default=None, help="appended to the agent's system prompt")
    p.add_argument("--state-dir", required=True, help="where conversations are persisted (one OpenHands per repo)")
    p.add_argument("--resume", default=None, help="conversation id to continue")
    p.add_argument("--model", default=None, help="LiteLLM model name (default: $LLM_MODEL)")
    p.add_argument("--max-iterations", type=int, default=120)
    p.add_argument("--max-budget-usd", type=float, default=None)
    p.add_argument("--agent-name", default="agent")
    p.add_argument("--secrets-stdin", action="store_true", help="read a JSON object with LLM_API_KEY from stdin (never in the environment)")
    a = p.parse_args(argv)

    os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")
    t0 = time.monotonic()
    model = a.model or os.environ.get("LLM_MODEL") or "anthropic/claude-sonnet-5-5"
    secrets: dict = {}
    if a.secrets_stdin:
        try:
            secrets = json.loads(sys.stdin.read() or "{}") or {}
        except ValueError:
            secrets = {}
    api_key = secrets.get("LLM_API_KEY") or os.environ.pop("LLM_API_KEY", None)
    os.environ.pop("LLM_API_KEY", None)  # the agent's shell must never see the key
    base_url = os.environ.get("LLM_BASE_URL") or None
    if not api_key:
        emit({"type": "result", "subtype": "error_config", "is_error": True, "result": "LLM_API_KEY is not set: OpenHands needs an API key (a Claude subscription login cannot be used by third-party agents). Set LLM_API_KEY and LLM_MODEL in .env.", "session_id": a.resume or "", "num_turns": 0, "total_cost_usd": 0, "duration_ms": 0})
        return 2

    try:
        from openhands.sdk import LLM, Agent, Tool
        from openhands.sdk.context import AgentContext
        from openhands.sdk.conversation.impl.local_conversation import LocalConversation  # the factory drops the budget
        import openhands.tools.file_editor  # noqa: F401 - importing a tool module registers its definition
        import openhands.tools.task_tracker  # noqa: F401
        import openhands.tools.terminal  # noqa: F401
    except Exception as e:  # noqa: BLE001
        emit({"type": "result", "subtype": "error_config", "is_error": True, "result": f"the OpenHands SDK is not installed in this interpreter ({sys.executable}): {e}. Run scripts/setup-openhands.sh.", "session_id": a.resume or "", "num_turns": 0, "total_cost_usd": 0, "duration_ms": 0})
        return 2

    llm = LLM(model=model, api_key=api_key, base_url=base_url, usage_id=a.agent_name)
    tools = [Tool(name=n) for n in TOOLS]
    ctx = AgentContext(system_message_suffix=a.system_prompt) if a.system_prompt else None
    agent = Agent(llm=llm, tools=tools, agent_context=ctx)
    os.makedirs(a.state_dir, exist_ok=True)
    os.makedirs(a.workspace, exist_ok=True)

    conv_id = uuid.UUID(a.resume) if a.resume else uuid.uuid4()
    resumed = False
    if a.resume:  # the SDK silently starts a fresh conversation under an unknown id; say so and use a new id instead
        if (Path(a.state_dir) / conv_id.hex / "base_state.json").is_file():
            resumed = True
        else:
            emit({"type": "system", "subtype": "note", "note": f"no OpenHands conversation {conv_id} under {a.state_dir}; starting a new one"})
            conv_id = uuid.uuid4()
    state: dict[str, Any] = {"final": None, "turns": 0, "stopped": False, "error": None}
    lines_emitted = 0

    def on_event(event) -> None:
        nonlocal lines_emitted
        try:
            d = event.model_dump(mode="json")
        except Exception:  # noqa: BLE001
            return
        if "kind" not in d:
            d["kind"] = type(event).__name__
        ft = final_text_from(d)
        if ft:
            state["final"] = ft
        fe = fatal_error_from(d)
        if fe:
            state["error"] = fe
        if d.get("kind") == "ActionEvent" or (d.get("kind") == "MessageEvent" and d.get("source") == "agent"):
            state["turns"] += 1
        for line in convert(d, str(conv_id)):
            emit(line)
            lines_emitted += 1

    kwargs: dict[str, Any] = dict(agent=agent, workspace=a.workspace, persistence_dir=a.state_dir, conversation_id=conv_id,
                                  callbacks=[on_event], max_iteration_per_run=a.max_iterations, delete_on_close=False, visualizer=None)
    if a.max_budget_usd is not None:
        kwargs["max_budget_per_run"] = a.max_budget_usd  # LocalConversation takes it; Conversation() would not

    def start_failed(e: BaseException) -> int:
        emit({"type": "result", "subtype": "error_start", "is_error": True, "result": f"could not start the OpenHands conversation: {type(e).__name__}: {e}",
              "session_id": "", "num_turns": 0, "total_cost_usd": 0, "duration_ms": int((time.monotonic() - t0) * 1000)})
        return 1

    try:
        conversation = LocalConversation(**kwargs)
    except Exception as e:  # noqa: BLE001 - a conversation that cannot be resumed (incompatible tools) starts fresh
        if not resumed:
            return start_failed(e)
        emit({"type": "system", "subtype": "note", "note": f"could not resume conversation {conv_id} ({type(e).__name__}: {e}); starting a new one"})
        conv_id, resumed = uuid.uuid4(), False
        kwargs["conversation_id"] = conv_id
        try:
            conversation = LocalConversation(**kwargs)
        except Exception as e2:  # noqa: BLE001
            return start_failed(e2)

    emit({"type": "system", "subtype": "init", "engine": "openhands", "session_id": str(conv_id), "model": model, "cwd": a.workspace,
          "tools": list(TOOLS) + list(FINAL_TOOLS), "resumed": resumed, "budget_usd": a.max_budget_usd})

    def on_term(signum, frame):  # the runner stops a run by signalling its process group
        state["stopped"] = True
        try:
            conversation.pause()
        except Exception:  # noqa: BLE001
            pass

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    err: str | None = None
    try:
        conversation.send_message(a.prompt)
        conversation.run()
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        emit({"type": "error", "message": err})
    status = ""
    cost = 0.0
    usage: dict[str, Any] = {}
    try:
        status = str(getattr(conversation.state, "execution_status", "") or "")
        status = status.split(".")[-1].lower()
        m = conversation.state.stats.get_combined_metrics()
        cost = float(getattr(m, "accumulated_cost", 0.0) or 0.0)
        tu = getattr(m, "accumulated_token_usage", None)
        if tu is not None:
            usage = {"input_tokens": getattr(tu, "prompt_tokens", 0), "output_tokens": getattr(tu, "completion_tokens", 0),
                     "cache_read_input_tokens": getattr(tu, "cache_read_tokens", 0), "cache_creation_input_tokens": getattr(tu, "cache_write_tokens", 0)}
    except Exception:  # noqa: BLE001
        pass
    try:
        conversation.close()
    except Exception:  # noqa: BLE001
        pass
    failed = bool(err) or bool(state["error"]) or status in ("error", "stuck")
    subtype = "success" if not failed else ("error_during_execution" if err else f"error_{status or 'conversation'}")
    result = (err or state["error"] or f"agent ended in state {status}") if failed else (state["final"] or "")
    emit({"type": "result", "subtype": subtype, "is_error": failed, "result": result, "session_id": str(conv_id), "num_turns": state["turns"],
          "total_cost_usd": round(cost, 6), "duration_ms": int((time.monotonic() - t0) * 1000), "usage": usage, "stop_reason": "stopped" if state["stopped"] else status})
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
