"""Turn a typed task into what the pipeline needs: a GitHub issue body in the story-template shape, a prompt for a
local run, and the system prompt every cockpit run carries."""
from __future__ import annotations

import re

COCKPIT_SYSTEM_PROMPT = """You are running headless from the devtoli cockpit in the repository {repo}{where}.
Rules: never push, never edit .github/ or secrets, never run destructive git commands (reset --hard, clean, force).
Commit in small steps with conventional commit messages. Run the project's test command before you finish and do not
stop with failing tests. Finish with a short summary: what changed, how it was verified, what the reviewer should look
at. If you are blocked or the task is ambiguous, stop and say precisely what you need instead of guessing."""


def short_title(text: str, limit: int = 80) -> str:
    """A run's title from free text: the first line; its first sentence when that fits; otherwise cut at a word with
    an ellipsis. Never mid-word ("...keep text as the default. Cov")."""
    line = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
    if len(line) <= limit:
        return line
    sentence = re.match(r"(.+?[.!?])(\s|$)", line)
    if sentence and len(sentence.group(1)) <= limit:
        return sentence.group(1)
    cut = line[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or line[: limit - 1]) + "…"


def cockpit_system_prompt(repo: str, branch: str | None, mode: str) -> str:
    if branch:
        where = f" on branch {branch} (an isolated git worktree; only this branch is yours)"
    else:
        where = " (the main checkout; there may be uncommitted work, leave it alone)"
    return COCKPIT_SYSTEM_PROMPT.format(repo=repo, where=where)


def _criteria(acceptance: list[str]) -> list[str]:
    return [c.strip() for c in (acceptance or []) if c and c.strip()]


def issue_body(story: str, acceptance: list[str], out_of_scope: str = "", notes: str = "") -> str:
    parts = [f"### Story\n\n{(story or '').strip()}"]
    crit = _criteria(acceptance)
    if crit:
        parts.append("### Acceptance criteria\n\n" + "\n".join(f"- [ ] {c}" for c in crit))
    if (out_of_scope or "").strip():
        parts.append(f"### Out of scope\n\n{out_of_scope.strip()}")
    if (notes or "").strip():
        parts.append(f"### Notes for the agent\n\n{notes.strip()}")
    return "\n\n".join(parts) + "\n"


def local_prompt(title: str, story: str, acceptance: list[str], out_of_scope: str = "", notes: str = "") -> str:
    parts = [f"Implement this task in the current checkout.\n\n# {title.strip()}\n\n## Story\n{(story or '').strip()}"]
    crit = _criteria(acceptance)
    if crit:
        parts.append("## Acceptance criteria\n" + "\n".join(f"- {c}" for c in crit))
    if (out_of_scope or "").strip():
        parts.append(f"## Out of scope\n{out_of_scope.strip()}")
    if (notes or "").strip():
        parts.append(f"## Notes\n{notes.strip()}")
    parts.append(
        "## How to work\n"
        "1. Read CLAUDE.md and the code the story touches first; keep the change to what the story asks.\n"
        "2. For each acceptance criterion with testable behaviour, write a failing test, then make it pass.\n"
        "3. Run the project's test command before you finish; do not stop with failing tests.\n"
        "4. Commit in small steps with clear messages. Do not push; the operator opens the PR from the cockpit.\n"
        "5. If something is unclear or blocked, stop and explain exactly what you need instead of guessing.\n"
        "End with a short summary: what changed, how it was verified, and anything the reviewer should look at."
    )
    return "\n\n".join(parts) + "\n"
