"""Files the cockpit keeps on disk hold run transcripts, GitHub data and sometimes credentials a tool printed, so the
directories are owner-only (0700), the files 0600, and anything token-shaped is masked before it is stored.
Standard library only (the supervisor imports this)."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any


def private_dir(path: str | os.PathLike) -> Path:
    """Create the directory if needed and make it readable by its owner only."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:  # a mounted volume or someone else's directory: not ours to tighten
        pass
    return p


def private_file(path: str | os.PathLike, create: bool = False) -> Path:
    p = Path(path)
    try:
        if create and not p.exists():
            os.close(os.open(p, os.O_CREAT | os.O_WRONLY, 0o600))
        elif p.exists():
            os.chmod(p, 0o600)
    except OSError:
        pass
    return p


# The secret part after a recognisable prefix; the prefix (and a few characters) stays so a reader can tell what it was.
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"                                       # never inside a longer word ("task-…", "desk-…")
    r"(sk-ant-[A-Za-z0-9]{2,8})[A-Za-z0-9_-]{16,}"                 # Anthropic API keys and OAuth tokens
    r"|(gh[pousr]_[A-Za-z0-9]{4})[A-Za-z0-9]{20,}"                 # GitHub tokens
    r"|(github_pat_[A-Za-z0-9]{4})[A-Za-z0-9_]{20,}"               # GitHub fine-grained tokens
    r"|(xox[abprs]-[A-Za-z0-9]{4})[A-Za-z0-9-]{10,}"               # Slack
    r"|(AKIA[0-9A-Z]{4})[0-9A-Z]{12}"                              # AWS access key ids
    r"|(sk-(?:proj-)?[A-Za-z0-9]{4})[A-Za-z0-9_-]{28,}"            # OpenAI-style keys
    r")"
)
SECRET_ENV_NAMES = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "AGENT_GH_PAT", "LLM_API_KEY",
                    "DEVTOLI_TOKEN", "DEVHUB_TOKEN", "PHOENIX_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")


def _known_values() -> list[str]:
    return sorted({v for n in SECRET_ENV_NAMES if (v := os.environ.get(n)) and len(v) >= 12}, key=len, reverse=True)


def redact_text(text: str, known: list[str] | None = None) -> str:
    for value in (_known_values() if known is None else known):
        if value in text:
            text = text.replace(value, "[redacted]")
    return _TOKEN.sub(lambda m: next(g for g in m.groups() if g) + "…[redacted]", text)


def redact(value: Any, known: list[str] | None = None) -> Any:
    """A copy of a JSON-like value with credentials masked: this process's own secrets wherever they appear, and
    anything shaped like a well-known token."""
    known = _known_values() if known is None else known
    if isinstance(value, str):
        return redact_text(value, known) if len(value) >= 12 else value
    if isinstance(value, dict):
        return {k: redact(v, known) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, known) for v in value]
    return value
