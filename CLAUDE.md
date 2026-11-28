# CLAUDE.md

Read on every run, interactive and headless. Keep it under 150 lines; add a rule each time the agent gets something wrong.

## What this project is
devtoli: a local cockpit that runs headless Claude Code (and optionally OpenHands) agents across one operator's GitHub
repos. A FastAPI hub (`hub/app`, split into gateway/core/jobs/voice services under a supervisor) plus a vanilla-JS
dashboard (`hub/app/static`, no build step), a front-desk assistant that delegates to named workers, local voice, a 3D
"World" view, and a GitHub label pipeline that the onboarded repos get from `templates/repo`. The one thing that must
never break: the running cockpit on port 8080 (it rolls services out blue/green and is never restarted).

## Stack and commands
- Install: `./install.sh`, or for development `python3 -m venv hub/.venv && hub/.venv/bin/pip install -r hub/requirements-dev.txt` (Python 3.11+)
- Test:    `python -m pytest hub/tests -q -p no:cacheprovider --timeout=120`, from the repo root (`hub/.venv/bin/python` locally; fake `claude` and `gh` executables are fixtures written by the tests)
- Lint:    `python -m ruff check hub/app hub/tests` (CI runs it; there is no formatter step) and `node --check` on changed JS
- Commands run from the repo root, one per call, no `cd` or `&&`: the pipeline's permission rules match a command from its start.
- Build:   none (static files are served as they are); `scripts/devtoli up` runs the cockpit as services, `scripts/devtoli status` shows it

## How work flows here
- Every change starts from a GitHub issue on this repo (the backlog: labels `story`, `p1`..`p3`, `area:*`). The branch is
  `agent/<issue>-<slug>` (agent) or `feat/<issue>-<slug>` (human).
- The approved OpenSpec change, when there is one, lives in `openspec/changes/issue-<n>-*/`. Implement what it says, nothing more.
- Commit messages end with `(#<issue>)`. PRs say `Closes #<issue>`.
- Never push, never edit `.github/`, never touch secrets. The workflow pushes and opens PRs.
- When something is unclear, stop and return `blocked` with precise questions instead of guessing.

## Layout
- `hub/app/main.py` builds one FastAPI app; `DEVTOLI_ROLE` picks the routers (`routes/core.py` reads, `routes/jobs.py` starts
  and owns processes, `routes/voice.py`, `routes/internal.py` for the supervisor). `gateway.py` fronts them on 8080,
  `supervisor.py` starts and rolls them out (`scripts/devtoli`).
- `runner.py` (claude -p / OpenHands bridge, per-kind pools), `claude_cli.py` (front desk + workers), `workspace.py`
  (clones, worktrees, onboarding), `github.py` (REST with ETags), `store.py` (SQLite), `memory.py` (markdown + FTS5),
  `voice.py` (whisper.cpp + say), `tasks.py` (prompts), `ctl.py` (`scripts/devtolictl`).
- `hub/app/static/`: `app.js` (page), `console.js` (run console), `world.js` (3D office), `voice.js`, `api.js`, `styles.css`.
- `templates/repo/` is the product: what every onboarded repo receives (workflows, prompts, `scripts/agent.sh`, `.claude/settings.json`).
  The copies at this repo's root (`.github/workflows/agent-*.yml`, `prompts/`, `schemas/`, `scripts/agent.sh`, `AGENTS.md`)
  are this repo's OWN pipeline, produced by onboarding itself. Change the product in `templates/repo/`; change this
  repo's pipeline at the root; never assume one mirrors the other.
- `hub/tests/`: pytest; `fake_service.py` stands in for a service, fake CLIs are written by fixtures; `test_templates.py` pins the pipeline's security guards.
- `docs/ARCHITECTURE.md`, `docs/COMPARISON.md`, `docs/design/` (dated design notes), `README.md` (operator guide), `SECURITY.md` (threat model).

## Working on the cockpit from inside the cockpit (dogfooding)
- The cockpit that launched you is live on http://127.0.0.1:8080, serving the operator's own checkout. You work in a
  separate clone or worktree under the workspace (`~/devtoli/repos` by default); nothing you edit there is live until it
  is merged and pulled.
- Never start another cockpit on port 8080 and never run `scripts/devtoli up|down|rollout|reload` from a task. To run the
  app for a check, use demo mode on a free port: `cd hub && DEVTOLI_DEMO=1 .venv/bin/uvicorn app.main:app --port 8097`.
- Never call `devtolictl` against the live cockpit from a task unless the task is explicitly about the cockpit API; it would
  stop, launch or approve real work.
- Tests must not touch `~/devtoli/data` or `~/devtoli/repos`: fixtures use `tmp_path` (see `FileMemory(tmp_path / "memory")`).
- Static JS modules import from `./api.js`: every helper you use must be in the import line (a missing import is a
  silent `ReferenceError` at runtime, there is no bundler to catch it). Run `node --check <file>` on every JS file you touch.

## Rules learned the hard way
- Guarded permissions are the default and must stay the default. Deny rules in `.claude/settings.json` apply even under
  `bypassPermissions`, which is why god mode (an explicit opt-in) passes `--setting-sources user`.
- `templates/repo` and this repo's own pipeline files must stay identical apart from the two differences pinned in
  `tests/test_templates.py`; never weaken a guard there (fork check, author check, comment filter, token stripping).
- Settings are `DEVTOLI_*`; `app/paths.py` keeps `DEVHUB_*`, `~/devhub` and `devhub.db` from before the rename working. Do not remove it casually.
- The gateway caches `/s/<hash>/` files as immutable; a change needs a fresh tab, never a server restart.
- `zsh` does not word-split unquoted variables; use arrays or `${=var}` in scripts.
- Commit only the files you changed, with explicit paths; other sessions share the operator's checkout.
