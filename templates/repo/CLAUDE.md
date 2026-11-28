# CLAUDE.md

<!-- Read on every run, interactive and headless. Keep it under 150 lines; add a rule each time the agent gets something wrong. -->

## What this project is
<!-- One paragraph: what it does, who uses it, the one thing that must never break. -->

## Stack and commands
- Install: `npm ci`            <!-- or pip install -r requirements.txt, make deps -->
- Test:    `npm test`          <!-- the agent runs this after every task; it must be fast and deterministic -->
- Lint:    `npm run lint`
- Build:   `npm run build`

## How work flows here
- Every change starts from a GitHub issue. The branch is `agent/<issue>-<slug>` (agent) or `feat/<issue>-<slug>` (human).
- The approved OpenSpec change lives in `openspec/changes/issue-<n>-*/`. Implement what it says, nothing more.
- Commit messages end with `(#<issue>)`. PRs say `Closes #<issue>`.
- Never push, never edit `.github/`, never touch secrets. The workflow pushes and opens PRs.
- When something is unclear, stop and return `blocked` with precise questions instead of guessing.

## Layout
<!-- src/ app code · tests/ · openspec/ specs · scripts/agent.sh headless entry point -->

## Rules learned the hard way
<!-- Add one line per correction, e.g. "Use literal unions, never TS enums." -->
