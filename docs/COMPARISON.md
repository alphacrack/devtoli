# How devtoli compares

As of 16 November 2026. Star counts and one-line descriptions come from each project's GitHub page on that date. These
projects move fast: check them yourself for what they do today. This page says where devtoli fits, not which tool is best.

## The landscape

| Kind of tool | Examples (GitHub stars on 16 Nov 2026) | In one line |
|---|---|---|
| Workspaces for parallel agents | [Orca](https://github.com/stablyai/orca) 126k, [T3 Code](https://github.com/pingdotgg/t3code) 62k, [herdr](https://github.com/herdrdev/herdr) 51k, [Vibe Kanban](https://github.com/BloopAI/vibe-kanban) 29k, [Paseo](https://github.com/getpaseo/paseo) 24k, [Paradev](https://github.com/ParadevAI/Paradev) 16k, [Claude Squad](https://github.com/smtg-ai/claude-squad) 9k, [emdash](https://github.com/generalaction/emdash) 6k | Desktop, terminal or mobile apps that run several coding agents side by side, usually one git worktree per task, across many agent CLIs |
| Agent management for work | [Paperclip](https://github.com/paperclipai/paperclip) 114k | An app for managing AI agents at work |
| Dashboards and orchestrators | [LoopForge](https://github.com/Tencent/LoopForge) 2k, [CLI Agent Orchestrator](https://github.com/awslabs/cli-agent-orchestrator) 2k, [Claude Code Agent Monitor](https://github.com/hoangsonww/Claude-Code-Agent-Monitor) 1k, [Codeman](https://github.com/Ark0N/Codeman) 0.8k | Self-hosted control planes, workflows and monitors for agent CLIs |
| Office visualisations | [Star Office UI](https://github.com/ringhyacinth/Star-Office-UI) 8k, [Claw Empire](https://github.com/GreenSheep01201/claw-empire) 1k, [cubefarm](https://github.com/leonvanzyl/cubefarm) 0.2k | Agents shown as characters in a pixel or 3D office |
| Voice for coding agents | [VoiceMode](https://github.com/mbailey/voicemode) 1k, [JARVIS](https://github.com/ethanplusai/jarvis) 1k | Speak to a coding agent and hear it answer |

## Where devtoli sits

devtoli is not another workspace for watching many terminals. Its idea is delegation: you deal with one assistant, and
the assistant deals with the agents.

- **One front desk.** You type or speak to Dev. He answers at once, does small things himself, hands real jobs to named
  workers that are reused per kind of task, and relays their reports. You do not manage sessions.
- **GitHub as the record.** Stories are issues, the pipeline is labels, results are pull requests. The pipeline runs in
  GitHub Actions, so work continues with the laptop closed, and you can always fall back to the GitHub UI.
- **Many repos, one inbox.** Onboarding wires a repo in one step and scores its readiness; one "needs you" strip
  collects approvals, questions, failed runs and failed CI across all of them.
- **You can watch and listen.** The 3D office shows real runs (who is working on what, with the latest line above each
  head), and local speech-to-text lets you run the whole thing hands-free.
- **Small and hackable.** Python and plain JavaScript without a build step, SQLite and markdown files for state.

## What devtoli does not do

- No desktop or mobile app: it is a local web page served on `127.0.0.1`.
- Two engines only: Claude Code and OpenHands. No Codex, OpenCode or Gemini CLI support yet.
- One operator on one machine. No accounts, roles, teams or hosted version.
- Spoken replies use the macOS voice; other systems fall back to the browser. Windows is not supported.
- Fewer conveniences for side-by-side terminal work than the workspace apps above (no embedded terminals, no split panes).

## Pick something else when

- You want many agent terminals side by side, with any agent CLI: Orca, Paradev, herdr, T3 Code, Vibe Kanban.
- You want to steer agents from your phone: Paseo, T3 Code.
- You manage agents for a team with roles and budgets: Paperclip.
- You only want voice on top of Claude Code: VoiceMode.
