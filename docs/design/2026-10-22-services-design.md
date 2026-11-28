# devtoli as local services: no restarts, blue/green rollouts (2026-10-22)

**Goal.** Major components run as separate processes so an improvement to one does not restart everything; the stateful,
process-owning components (agent runs, the front desk, voice) roll out blue/green; the cockpit at :8080 never goes
down; all of it local (GitHub Actions only for tests, never for rollouts).

## Shape

```
devtolid (supervisor; stdlib only)          owns the :8080 listening socket, ~/devtoli/run/{state.json,ctl.sock,logs/}
 ├─ gateway   app.gateway:app  (fd=socket)  static UI (re-hashed on change, no restart) + reverse proxy by path → service
 ├─ core      app.main:app  role=core       repos, overview, inbox, health, issues, tasks(github), memory, run reads + SSE
 ├─ jobs      app.main:app  role=jobs       runner (claude processes), onboarding, worktrees/PRs, front desk + workers
 └─ voice     app.main:app  role=voice      whisper-server (own port per instance) + say
```

Every service is the same package with `DEVTOLI_ROLE` selecting the routers and background work it owns; the gateway
routes each request by method + path to a service (`app/gateway.py: ROUTES`). All services share the SQLite store
(WAL) so any instance can serve reads of any run.

## State that used to live in one process

| was in memory | now |
|---|---|
| run event fan-out (runner `_subs`) | still in-process for the owning instance; any other instance streams the run by polling the `events` table (`Runner.has(run_id)` decides) |
| assistant feed (`ChatThreads.history`) | `feed` table (seq, ts, type, payload); `/api/chat/events` replays and polls it, woken early by the local queue |
| front-desk threads (`threads`, `_session_of`) | `threads` table (session_key → run_id) and `runs.session_key` |
| pending worker reports (`_pending`) | `reports` table (session_key, run_id, text, delivered_at); the active jobs instance delivers them (`report_loop`, every 2 s) when the front desk is idle |
| which process owns a run | `runs.owner` = the jobs instance URL; `stop` is forwarded to the owner when it is not local |
| `mark_interrupted()` at startup | only runs owned by this instance URL (or with no owner, the single-process case); the supervisor marks the runs of an instance that died |

## Rollout (blue/green, per service)

`devtoli rollout jobs` (or `all`): start a new instance on a free port → wait for `/internal/status` ok → flip
`state.json` (the gateway re-reads it within a second; new requests go green) → tell blue `POST /internal/drain`
(no new runs; `launch()` raises while draining; pending reports are left in the store for green) → wait until blue
reports `active == 0` (claude processes finished, SSE clients reconnect to green on their own) → SIGTERM blue
(uvicorn graceful) → remove it. `--drain-timeout` (default none) caps the wait; `--kill` skips it.
Gateway rollout: the new gateway inherits the same socket (both accept during the overlap), the supervisor waits until
it answers `/api/gateway`, then SIGTERMs the old one. The port never closes.
Static UI: the gateway recomputes the `/s/<hash>/` version from file mtimes+sizes (≤ once per second); a reload shows
the new cockpit, no process changes.

## Operating

`scripts/devtoli up [--foreground]`, `status`, `rollout [service|all] [--kill] [--drain-timeout S]`, `reload` (the
supervisor re-executes in place, adopting the socket and every service from state.json), `logs <service> [-f]`, `down`, `watch` (rolls out the services whose files changed: static → none, voice.py → voice, runner/claude_cli/
workspace → jobs, gateway.py → gateway, anything else → all). `devtoli launchd install` keeps the supervisor alive
across logins (KeepAlive). `.claude/launch.json` `hub-live` runs `devtoli up --foreground`.

## Not done

- Nothing is clustered or remote: one machine, one supervisor, `127.0.0.1` only (the host-check middleware stays).
- Docker keeps the single-process image (`DEVTOLI_ROLE=all`); compose users restart as before.
