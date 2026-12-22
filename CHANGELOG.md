# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security

- Every GitHub Action in the workflows and the repo templates is pinned to a full commit SHA (the version stays as a comment), so a moved tag cannot change the code that runs with the pipeline's secrets; Dependabot still proposes updates (#105).

## [0.2.0] - 2026-12-18

### Added

- A `node --test` suite for the dashboard's formatting helpers and markdown renderer, which now live in `hub/app/static/format.js` (#44).
- A test that fails when a `DEVTOLI_*` setting is missing from `.env.example`; `DEVTOLI_HOME` is listed there now (#120).
- Screen-reader announcements in the cockpit: toasts are a polite live region (error toasts use `role="alert"`) and the chat log uses `role="log"`, so assistant replies and errors are read out (#48).
- Installable package: `uvx devtoli --demo`, `uv tool install devtoli` or `pipx install devtoli` start the cockpit without a checkout. The wheel carries the dashboard, the repo templates and the scripts the runner calls. Settings then come from `.env` in the data directory (`~/devtoli/.env`).
- `devtoli` and `devtolictl` commands for installed copies, and `devtoli --version`.
- A project site for GitHub Pages in `docs/`: `index.html` and `site.css`, plain HTML in the cockpit's colours, served from `main` / `/docs` (#130).

### Changed

- `/api/runs/live` reads only the last 40 events of each run in SQL instead of decoding its whole history (#43).
- The supervisor starts its services under the package's real name, so the same code runs from a checkout (`app`) and from the wheel (`devtoli`). `devtoli update` on an installed copy points to the package manager; `devtoli launchd install` starts the installed command.
- Opening a run's Diff no longer touches its worktree: no `git add -N` and no `git reset`, so what the agent staged stays staged, and git does not refresh the index either. The uncommitted part is now diffed against `HEAD`, so staged changes show too, and untracked files are rendered one by one (#70).

### Security

- Guarded mode refuses the git commands that discard uncommitted work: `git checkout -- <path>`, `git checkout .`, forced `checkout` and `switch`, `git restore` of the working tree, and `git stash pop`, `drop` and `clear`. Bare `git checkout <name>` and `git restore <path>` are no longer on the allow list, because one pattern cannot tell a branch from a file; agents use `git switch`, `git checkout -b` and `git restore --staged`. `git -C` is refused as well. Reported in [#53](https://github.com/alphacrack/devtoli/issues/53).
- Secret masking in stored and streamed run transcripts now also covers Stripe secret and restricted keys (`sk_live_`, `rk_live_`, `sk_test_`), JWTs (Supabase `service_role` keys among them), PEM private key blocks, and the password of a connection URL (`postgres://app:[redacted]@db/prod`; scheme, user and host stay readable) (#55).

## [0.1.0] - 2026-12-01

First public release.

### Added

- Cockpit and inbox: a local dashboard with a repo list and readiness score, a "Needs you" inbox, a pipeline board, a run list, and a view of open pull requests and CI.
- One-click onboarding: clone, pipeline labels, templates copied without overwriting, stack detection, and a local commit that is never pushed for you.
- Agent runs: headless Claude Code in a worktree or the checkout, with a live console, follow-ups in the same session, a diff view and a button to open the pull request.
- Label pipeline templates: workflows, prompts and `scripts/agent.sh` in `templates/repo`, which take a story from issue to spec to pull request through GitHub Actions.
- Front desk assistant: "Dev" answers in chat, hands larger jobs to named workers and relays their reports. Memory is kept as local markdown files with full-text search.
- Local voice: speech-to-text with whisper.cpp and text-to-speech with macOS `say`.
- 3D office world: every run shown as a person in a Three.js office view.
- OpenHands engine: an optional second engine, selectable per run.
- Services: gateway, core, jobs and voice run under a supervisor, with blue/green rollouts and a reload that restarts nothing.
- `devtolictl`: a control CLI for the cockpit, for use from a terminal or by the assistant.
- Demo mode: the whole cockpit on fake data, with no tokens. The assistant gives scripted chat replies there.
- Either Claude credential in CI: a subscription token (`CLAUDE_CODE_OAUTH_TOKEN`) or an `ANTHROPIC_API_KEY`, for the workflows, onboarding, the readiness check and `scripts/set-agent-secrets.sh`.
- Pipeline feedback on the issue: when a run stops, the issue says why and what to do next, including when GitHub refuses to let the workflow open the pull request.

### Security

- Guarded permissions by default for agent runs. God mode is an explicit opt-in and is shown in the dashboard.
- Hardened workflows: they act only for `OWNER`, `MEMBER` and `COLLABORATOR`, never run for fork pull requests, and treat issue text, comments and CI logs as untrusted data.
- Privilege separation in the pipeline: the workflows that run an agent have a read-only token and name no secret that could write; a separate workflow (`agent-publish`) that executes nothing the agent produced pushes and comments. The agent gets the issue as it was when it was labelled, the pipeline's script, prompts and settings come from the default branch, and a credential found in the agent's output stops the run.
- Agents in CI run every shell command inside Claude Code's sandbox (bubblewrap on the runner) with credentials scrubbed from their subprocesses. The build agent cannot write git config or hooks and does not commit: the workflow commits its changes after the credential check.
- In guarded mode no run can bypass permissions, and the assistant is limited to `devtolictl` and a named list of `gh` commands.
- Onboarding copies credentials only to private repositories unless told otherwise.
- Private local data: the data directory and the control socket are readable by the user only, and token-shaped strings are redacted from everything stored from a run (events, results, errors, feed, reports).
