# devtoli: architecture

One cockpit and one assistant across all your GitHub repos. Stories are GitHub issues; a label state machine moves each story from spec to PR; headless Claude Code on your own Claude login does the work, in GitHub Actions or in a local worktree you watch live; Hermes is the front door you talk to; Phoenix shows what every agent did.

## Roles

| Layer | Tool | Role | Pays with |
|---|---|---|---|
| Source of truth | **GitHub Issues, Projects, Actions, PRs** | Stories, board, runner, review | GitHub plan |
| Hands | **Claude Code `-p`** (CLI, and the official GitHub Action for `@claude` and reviews) | Spec, implement, triage CI, review PRs | Your Claude login: a subscription token for your own repos (`CLAUDE_CODE_OAUTH_TOKEN`), or an API key (`ANTHROPIC_API_KEY`) |
| Front door | **Hermes Agent** (native install) | Slack/Telegram chat, GitHub webhooks, cron digests, label-based approvals | A small pay-per-token model of its own |
| Cockpit | **devtoli hub** (this repo, FastAPI + vanilla JS) | Repos with a readiness score and one-click onboarding; local agent runs in worktrees with live event streams, follow-ups, diff and PR; task delegation into the pipeline or a local run; needs-you inbox; pipeline board; chat through `claude -p` | — |
| Spec layer | **OpenSpec** in each repo | Proposal, specs, design, tasks per story; living specs after merge | — |
| Observability | **Arize Phoenix** (Docker) | Traces of every Claude Code run (turns, tools, subagents, cost) | — |
| Optional | **Microsoft Conductor** | Local run of the same flow with approval gates and a graph view | — |

```mermaid
flowchart LR
  you((You)) -- Slack / Telegram --> hermes[Hermes]
  you -- browser --> hub[devtoli cockpit]
  hermes -- gh: labels, comments --> gh[(GitHub<br/>issues · PRs · Actions)]
  hub -- REST: issues, labels --> gh
  hub -- gh: clone, labels, secrets, PRs --> gh
  hub -- claude -p stream-json, in a worktree --> cc1[Claude Code]
  hub -- claude -p + gh (chat) --> cc1
  gh -- webhooks --> hermes
  gh -- label agent:spec / agent:build / CI failed --> act[GitHub Actions]
  act -- scripts/agent.sh --> cc2[Claude Code -p]
  cc2 -- commits, proposal --> gh
  cc2 -. traces .-> phx[(Phoenix)]
  cc1 -. traces .-> phx
  hub --- db[(SQLite: repos, runs, events)]
```

## Engines: Claude Code or OpenHands

Every run (a coding agent, the front desk, a worker) has an `engine`. `claude` is headless Claude Code (`claude -p`,
your Claude login). `openhands` runs the same prompt on the OpenHands Software Agent SDK through
`scripts/oh_bridge.py`, which speaks Claude Code's stream-json back to the runner, so the dashboard, the World, the
feed and the report relay do not know the difference. Each repo keeps its own OpenHands conversations under
`~/devtoli/openhands/state/<owner>/<repo>` (resumed by session id like Claude sessions), workers assigned to a repo run
inside that repo's clone, and the front desk "Dev" (also on OpenHands when `DEVTOLI_ENGINE=openhands`) delegates with
`devtolictl assign`, so one central entry-point agent controls every repo's agent. OpenHands needs an LLM API key
(`LLM_MODEL`, `LLM_API_KEY`; a subscription login cannot be used by third-party agents). Design:
docs/design/2026-10-22-openhands-design.md.

## The cockpit

One Python package (`hub/app`), run either as a single FastAPI process (`DEVTOLI_ROLE=all`: Docker, tests) or, on your
machine, as separate services under `app/supervisor.py` (`scripts/devtoli up`): a **gateway** that serves the dashboard
and proxies each route to the service that owns it, **core** (reads and event streams), **jobs** (everything that
starts a process) and **voice**. The supervisor owns the `:8080` socket and hands it to the gateway, so a rollout of
any service, the gateway included, never closes the port. Rollouts are blue/green: the new instance starts on a free
port, the gateway follows `~/devtoli/run/state.json` within a second, the old instance drains (jobs and voice: no new
work, in-flight claude processes finish) and then stops. What used to be in-process state is in the store: which
instance owns a run, the front desk's threads, pending worker reports and the feed. Three modules carry the cockpit:

- `store.py`: SQLite (stdlib) at `$DEVTOLI_DATA/devtoli.db` with `repos` (path, onboarded_at, health), `runs` (kind `agent|onboard`, mode `local|worktree`, status `queued|running|done|blocked|failed|stopped|interrupted`, session id, model, cost, turns, result) and `events` (one row per stream-json event, sequenced per run).
- `runner.py`: spawns `claude -p <prompt> --output-format stream-json --verbose --permission-mode … --max-turns … [--model] [--effort] [--max-budget-usd] [--session-id | --resume] [--append-system-prompt] [--settings <template deny list>]` with argv lists (never a shell), reads stdout line by line, persists each event, fans it out to SSE subscribers, and sets the final status from Claude Code's own `result` event (cost, turns, `structured_output.status`). Follow-ups are new runs with `--resume` in the same worktree. A semaphore caps parallel runs; runs left `running` at startup become `interrupted`. Onboarding uses the same loop with a step iterator, so the UI has one console for both.
- `workspace.py`: `gh repo clone`, `git worktree add` on branch `agent/<slug>` from `origin/<default>`, `git diff` (committed + uncommitted), push + `gh pr create`, and the onboarding steps of `scripts/bootstrap-repo.sh` in Python (labels, templates without overwrite, stack detection that fills `CLAUDE.md` and the CI workflow name in `agent-ci-triage.yml`, secrets via `gh secret set` from stdin, `openspec init`, a commit on `devtoli/onboard`, never a push) plus a health checklist (cloned, labels, workflows, agent.sh, CLAUDE.md placeholders, settings, secrets, Claude App unverifiable, CI name resolves, pipeline files pushed).

```
POST /api/runs ──► store.insert_run ──► Runner.launch ──► claude -p … (cwd = worktree)
                                                             │ stdout line ──► parse ──► store.append_event ──► every SSE subscriber
GET /api/runs/{id}/events (SSE, ?after=seq or Last-Event-ID) ◄── replay from the store, then live, then `event: done`
result event ──► run.status / cost / turns / session_id
```

| Route | Does |
|---|---|
| `GET /api/repos` | repos in scope ∪ known repos, each with health, score, running and waiting counts |
| `POST /api/repos/{owner}/{repo}/onboard` | onboarding as a run: clone → labels → templates → stack → secrets → openspec → commit → health |
| `POST /api/repos/{owner}/{repo}/health` | recompute the checklist |
| `GET/POST /api/runs`, `GET /api/runs/{id}` | list, launch (`repo, prompt, mode, model, effort, permission_mode, max_turns, budget_usd, engine`), detail with follow-ups |
| `GET /api/runs/{id}/events` | SSE stream |
| `POST /api/runs/{id}/stop`, `/message`, `/pr`; `GET /diff`; `DELETE` | stop, follow up, open PR, diff, remove worktree |
| `POST /api/tasks` | story → GitHub issue (`story` + `agent:spec`) or a local worktree run |
| `GET /api/inbox` | needs-you items: `spec:ready`, `agent:blocked`, failed/blocked runs (24 h), failed CI, agent PRs |
| `GET /api/issues/{owner}/{repo}/{n}` | issue body + comments for the spec drawer |
| `GET /api/overview`, `POST /api/issues/…/{decision}`, `POST /api/chat` | the board, label transitions, the assistant |

Without `GITHUB_TOKEN` (or with `DEVTOLI_DEMO=1`) the same routes run on a demo GitHub, a demo runner that replays a canned transcript, and a demo workspace, so the whole UI can be exercised with no tokens.

### Services and supervisor topology

```mermaid
flowchart LR
  browser[Browser] -- "HTTP / SSE (8080)" --> gw[gateway<br/>gateway.py (:8080)]
  sup[devtolid<br>supervisor.py] -. "inherits :8080 fd" .-> gw
  sup -. "spawns & health-checks" .-> core[core<br>DEVTOLI_ROLE=core]
  sup -. "spawns & drains" .-> jobs[jobs<br>DEVTOLI_ROLE=jobs]
  sup -. "spawns & drains" .-> voice[voice<br>DEVTOLI_ROLE=voice]
  sup -- "writes" to --> state[(state.json)]
  gw -. "reads active urls" .-> state
  gw -- "reads, SSE, chat history" --> core
  gw -- "runs, onboard, tasks, chat" --> jobs
  gw -- "/api/voice.*" --> voice
  core -- "reads / prunes" --> db[(SQLite<br>devtoli.db)]
  jobs -- "writes runs & events" --> db
  jobs -- "clone, worktrees, diff" --> ws[workspace<br>~/devtoli/repos]
  jobs -- "spawns claude -p" --> claude[Claude Code PI]
  jobs -- "GitHub REST & gh CLI" --> gh[(GitHub)]
  voice -- "STT & TTS" --> speech[whisper.cpp / say]
```

| Service / Process | What goes through it |
| |--- |
| `devtolid` (`supervisor.py`) | Owns the `:8080` listening socket, spawns `core`, `jobs`, `voice` on localhost ports and passes the socket fd to `gateway`, writes `run/state.json`, runs blue/green rollouts with drain, and restarts crashed workers. |
| `gateway` (`gateway.py`) | Serves the dashboard files (`/`, `/s/<hash>/`, `/static/`), answers `/api/gateway`, and proxies `/api/*` to the active instance listed in `state.json`. |
| `core` (`DEVTOLI_ROLE=core`) | Handles reads and streams (`GET /api/repos`, `GET /api/runs`, SSE `/api/runs/{id}/events`, `/api/chat/(events|history)`, `/api/inbox`, `/api/overview`, `/api/health`, `/api/memory`) and runs background pruning and health checks. |
| `jobs` (`DEVTOLI_ROLE=jobs`) | Handles everything that spawns a process or mutates repos: `POST /api/runs`, `stop`, `message`, `pr`, `DELETE /api/runs/{id}`, `POST /api/repos/.../onboard`, `POST /api/tasks`, and `POST /api/chat`. Manages the workspace, `claude -p` r�{+, and GitHub calls. |
| `voice` (`DEVTOLI_ROLE=voice`) | Handles `/api/voice/*` for local speech-to-text (whisper.cpp + ffmpeg) and text-to-speech (macOS `say`). |

### Compared with other tools

A dated survey of the agent cockpits and where devtoli sits among them is in [COMPARISON.md](COMPARISON.md).

## The label state machine

| Label | Meaning | Set by |
|---|---|---|
| `story` | user story (issue template) | you |
| `agent:spec` | write an OpenSpec proposal | you, devtoli "Spec it", or Hermes on "spec 42" |
| `spec:ready` | proposal posted on the issue and pushed to `agent/<n>-<slug>` | `agent-publish.yml` (after `agent-spec.yml`) |
| `agent:build` | **approved**: implement the proposal, open a PR | you: devtoli "Approve", Hermes "approve 42", or the label by hand |
| `agent:pr` | PR open with `Closes #n` | `agent-publish.yml` (after `agent-build.yml`) |
| `agent:blocked` | the agent asked questions in a comment | the workflows, or a reject |

Labels are the only coordination mechanism, so every surface shows the same truth and you can always fall back to the GitHub UI. Approval is a human adding `agent:build`; nothing in the system adds it on its own (Hermes's skill forbids it, the workflows never set it, and labels added with the workflow's own token don't trigger workflows anyway).

## One story's path

1. You open an issue with the **User story** template (story, acceptance criteria, out of scope).
2. Hermes gets the `issues` webhook, checks the acceptance criteria are testable, and tells you in Slack (or asks for the missing criteria on the issue).
3. You say "spec 42" (or click **Spec it**). The label `agent:spec` starts `agent-spec.yml`: with a read-only token, Claude Code reads the issue as it was when the label was added, runs OpenSpec's propose flow and validates it. When that run finishes, `agent-publish.yml` copies the change's files into a fresh checkout, pushes `openspec/changes/issue-42-…` to branch `agent/42-…`, posts the proposal on the issue and sets `spec:ready`.
4. Hermes pings you: "Spec ready for #42". You read the proposal on the issue and reply "approve 42" (or click **Approve**). That sets `agent:build`.
5. `agent-build.yml` checks out the spec branch, Claude Code implements task by task with tests, again with a read-only token. The agent does not commit (Claude Code's sandbox keeps `.git/config` read-only): after `agent.sh` has searched the working tree for credentials, the workflow commits it as `<title> (#42)`; the commits leave as a git bundle, and `agent-publish.yml` pushes them and opens the PR with `Closes #42`, then sets `agent:pr`.
6. The PR triggers your CI and `claude-review.yml` (inline review comments).
7. If CI fails, `agent-ci-triage.yml` explains root cause and fix (read-only) and `agent-publish.yml` posts it on the PR; you can answer `@claude fix the CI failure described above` and the official action fixes it on the branch.
8. You merge; the issue closes. Later, `openspec archive` folds the change into the living specs.
9. Every Claude Code run appears in Phoenix as a trace; Hermes's morning digest tells you what is waiting on you.

## Why these choices

**Why raw `claude -p` for the pipeline and the official Action for `@claude`.** The pipeline steps must be deterministic: fixed prompt, fixed tool allow-list, JSON result validated against `schemas/result.json`, labels flipped by the workflow rather than by the model. `scripts/agent.sh` gives that and runs identically in Actions, Conductor and your shell. The official Action is better at the conversational cases (mentions, reviews) because it handles GitHub App auth, progress comments and bot-loop protection for you.

**Why the workflow, not the model, pushes and opens PRs.** The pipeline prompts tell the agent to commit and stop; the workflow pushes and opens the PR with a PAT, which also makes the PR trigger CI and the review workflow (PRs opened with the default `GITHUB_TOKEN` trigger nothing). The template `.claude/settings.json` denies `git push`, merging, secrets and `.github/` edits, so an agent in the pipeline cannot publish its own work even when text in an issue asks it to; `scripts/agent.sh` also removes the workflow's GitHub tokens from the agent's environment.

**Why Hermes has its own model budget.** The cockpit drives Claude Code through the official `claude` CLI and Action. Hermes is a separate agent with its own model configuration, so it gets a small model of its own for chat and routing, and shells out to the real `claude` CLI when a job needs Claude Code.

**Why labels and not a queue.** Labels are visible in GitHub, Hermes, devtoli and Projects at once, survive restarts, and need no extra service. The cost is that a label is a single flag: concurrency groups in the workflows (`agent-issue-<n>`) stop two runs on one issue, and the Hermes "stuck work" cron catches a run that died.

## Usage and limits

- Subscription limits apply to automation too: a plan's usage windows count every headless run. `AGENT_MAX_TURNS`, `timeout-minutes` and the per-issue concurrency group cap what one story can consume; `--output-format json` reports `total_cost_usd` per run (a client-side estimate), which `agent.sh` keeps in `.agent/result.json` and the workflows upload as an artifact.
- `--bare` is deliberately not used: it is faster but ignores subscription credentials.
- The OAuth token is tied to the person who ran `claude setup-token` and lasts a year; store it as a repo or org secret, rotate it by running the command again.

## Security

- Local data is owner-only (0700/0600), token-shaped strings are masked in everything stored from a run (events, results, errors, feed, reports), and onboarding copies credentials to private repos only. The workflows shipped to repos act only for the owner, members and collaborators and never run for fork pull requests.
- The pipeline's invariant, pinned by `hub/tests/test_templates.py`: a workflow that runs an agent has a read-only token and names no secret that could write (GitHub scopes secrets to the workflow file, not the job, so the personal access token lives in a file of its own), and the workflow that writes executes nothing an agent produced. The agent workflow hands its work over as an artifact (`result.json`, the files of one OpenSpec change, or a git bundle of new commits). `agent-publish.yml` starts on `workflow_run`, so it is always the default branch's copy; it learns which issue it is about from the run's title (set by `run-name` before any agent starts) and treats the artifact as data. `hub/tests/test_publish_workflow.py` runs its script against a local remote: one change directory only, no agent-configuring files, no fork's pull request adopted, no pipeline files in a build, no branch rewritten.
- `scripts/agent.sh`, the prompts, the schema and `.claude/settings.json` are read from the default branch (`git archive refs/remotes/origin/<default>`), no agent loads the checkout's own settings or `.mcp.json`, the agent gets the issue text from the triggering event rather than a later fetch (HTML comments removed), and a literal credential in the result, the working tree or the new commits ends the run with exit code 3 and nothing published. What this does not cover: the build agent runs the project's tests next to the Claude credential of its own job.
- Localhost-only dashboard; `DEVTOLI_TOKEN` header auth (the SSE route also takes `?token=` because EventSource cannot send headers); fine-grained PATs scoped to the repos.
- Cockpit runs: `DEVTOLI_AGENT_PERMISSIONS=guarded` (the default) keeps each run's own permission mode (never `bypassPermissions`: the API answers 403 and the command builder downgrades it), gives coding agents the template's allow and deny lists as an extra `--settings` layer and gives the assistant and workers a named list of `gh` commands with a deny layer on top (credentials, account, deletion, raw API, `--body-file`, `--admin`); `god` launches every run with `--permission-mode bypassPermissions --setting-sources user`, so nothing an agent does is blocked, not even by a deny list in the repo's own `.claude/settings.json`. State-changing requests from a foreign Origin are refused; the token compare is constant-time. Guarded mode limits destructive actions; it is not a sandbox.
- Headless runs in guarded mode load the repo's `.claude/settings.json` and `.mcp.json` without a trust prompt, so treat them as code: review changes to them like CI config.
- Hermes webhooks are HMAC-signed; one route per event type, each with its own secret; expose port 8644 through a tunnel (cloudflared, tailscale funnel), not a port-forward.
- Hermes's Slack gateway denies everyone not in `SLACK_ALLOWED_USERS`.

## Not built yet

| Gap | Next step |
|---|---|
| Teams gateway for Hermes | `hermes gateway setup` lists Microsoft Teams; not configured here |
| Phoenix for GitHub-hosted runners | Phoenix Cloud endpoint + key as secrets (wired), or a self-hosted runner next to your local Phoenix |
| Conductor path untested | Validate `conductor/story-to-pr.yaml` against the current workflow-syntax doc |
| Auto-fix after CI triage | Today it is one `@claude fix …` comment away; a label `agent:autofix` could run `agent.sh build` on the PR branch |
| Multi-repo stories | One issue → one repo. Cross-repo work needs a parent issue per repo |
| Multi-agent compare | Launch N variants of one task and pick the best diff |
| Hermes ↔ cockpit | A Slack line when a local run ends; "launch on repo X" from Slack |
| Tracker intake | Linear / Jira issues as task sources next to GitHub |
| `claude agents` | Show Anthropic's local fleet view sessions next to cockpit runs |
