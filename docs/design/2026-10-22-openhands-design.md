# OpenHands as an engine: one OpenHands per repo, Dev at the front (2026-10-22)

## What was asked

"Use OpenHands around each repo and use the entry points from OpenHands to delegate the agents, so each repo has its
own OpenHands and all OpenHands are controlled by one central Dev OpenHands entry-point agent."

## What was found (research, 2026-10-22)

- OpenHands V1 is the **Software Agent SDK** (`openhands-sdk`, `openhands-tools`, `openhands-workspace`,
  `openhands-agent-server`, 1.58.0, Python ≥ 3.12): `Agent(llm, tools)` + `Conversation(agent, workspace,
  persistence_dir, conversation_id, callbacks)`; `send_message()` / `run()`; events (`MessageEvent`, `ActionEvent`,
  `ObservationEvent`, `AgentErrorEvent`, `ConversationStateUpdateEvent`) persisted as JSON under
  `persistence_dir/<conversation id>` and resumable by id; metrics (`accumulated_cost`, token usage) on the state.
  Delegation inside the SDK is a tool (`TaskToolSet` with file-based sub-agents) that shares the parent's workspace.
  The agent server (`python -m openhands.agent_server`) exposes the same over REST + WebSocket.
- Models go through LiteLLM: `LLM_MODEL` + `LLM_API_KEY` (+ `LLM_BASE_URL`). **A Claude subscription login cannot be
  used**: Anthropic's 2026 terms forbid subscription OAuth tokens in third-party harnesses and block them. OpenHands
  needs an API key (Anthropic, OpenAI, Gemini, a local server, …).
- The hub runs on Python 3.14; the SDK is installed in its own 3.12 venv (`~/devtoli/openhands/.venv`, `uv`).
  `tmux` is optional (the terminal tool falls back to subprocesses).

## Decisions

1. **An engine per run, not a second cockpit.** Every run has `engine` (`claude` | `openhands`). The runner starts
   `scripts/oh_bridge.py` (under the OpenHands venv) instead of `claude -p`; the bridge prints Claude Code's
   stream-json (`system`/`assistant`/`user`/`error`/`result`), so the store, SSE streams, the chat bubbles, the World,
   the feed and the front desk's report relay are untouched. Permission prompts do not exist on this engine (no
   confirmation policy), which matches the cockpit's god-mode default.
2. **Each repo has its own OpenHands.** Conversations persist under `~/devtoli/openhands/state/<owner>/<repo>`
   (`cockpit/assistant` for the front desk and repo-less workers). A worker assigned to a repo runs *inside the repo's
   clone* (`cwd`), and its conversation id is the run's session id, so the same named worker resumes its OpenHands
   conversation on the next task for that repo (same rules as Claude sessions: last task done, < 24 h, < 10 tasks;
   never across engines or working directories).
3. **One central entry point.** The front desk "Dev" runs on the same engine as its workers when
   `DEVTOLI_ENGINE=openhands` and delegates exactly as before: `devtolictl assign "<task>" --repo <repo> --category <c>`
   (through the OpenHands terminal tool), which the hub turns into that repo's worker run. Dev therefore controls every
   repo's OpenHands from one conversation, and the user keeps one voice.
4. **Entry points used:** the SDK's `Conversation` (local workspace = the repo), its event callbacks (for the live
   stream), persistence (per-repo state), `finish` (the agent's answer), and the terminal/file-editor/task-tracker
   tools. The agent server is installed but not yet managed by the supervisor (see Next).
5. **Selection:** `DEVTOLI_ENGINE` is the cockpit default; `--engine` on `devtolictl launch` / `assign`, `engine` on
   `POST /api/runs` and `/api/chat/assign`, and the Launch dialog pick per run. `LLM_API_KEY` never enters a process environment: the runner pipes it to the bridge
   over stdin, and OpenHands runs do not receive the Claude login. Follow-ups keep their engine; sessions never resume
   across engines (an engine switch starts fresh sessions with their prompts); the bridge only resumes ids whose state
   exists and reports `resumed` truthfully; budgets go through `LocalConversation` (the factory drops them); fatal
   `ConversationErrorEvent`s become the run's error.

## Files

- `scripts/oh_bridge.py` (the engine), `scripts/setup-openhands.sh` (venv + pinned SDK), `hub/tests/fake_llm.py`
  (scripted OpenAI-compatible server) and `hub/tests/test_openhands.py` (conversion, argv, engine selection, one real
  bridge run when the venv exists).
- Hub: `engine` column (`store.py`), `Runner.build_argv` dispatch + env (`runner.py`), `ChatThreads.engine` and
  `assign(engine, cwd)` (`claude_cli.py`), `RunOptions.engine` / `AssignIn.engine` (`routes/common.py`, `routes/jobs.py`),
  `devtolictl --engine` (`ctl.py`), the Launch dialog (`index.html`, `app.js`), `/api/health` reports the engines.

## Next (not built)

- **Agent server per repo under devtolid**: `python -m openhands.agent_server` with `cwd` = the repo, rolled out
  blue/green like the other services; the bridge then connects with `Workspace(host=…)` instead of running the
  conversation in-process. Gives a long-lived process per repo and Docker sandboxes (`DockerWorkspace`).
- **MCP tools for Dev**: expose `delegate`, `inbox`, `recall` as an MCP server so Dev's delegation is a typed tool
  call rather than a shell command.
- Cost mapping for new model names (LiteLLM warns when a model is not in its price table; cost shows 0).
