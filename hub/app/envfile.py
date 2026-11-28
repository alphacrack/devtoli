"""Load KEY=VALUE lines from the repo's .env into os.environ for native runs (docker compose uses env_file itself).
The real environment always wins; empty values are skipped; `# comments` (also after an empty value) and quotes are stripped."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import MutableMapping
from .paths import mirror_env

LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def load_env(path: str | Path, environ: MutableMapping[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    path = Path(path)
    if not path.is_file():
        return []
    loaded: list[str] = []
    for raw in path.read_text(errors="replace").splitlines():
        m = LINE.match(raw)
        if not m or raw.lstrip().startswith("#"):
            continue
        key, value = m.group(1), m.group(2).strip()
        if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        else:  # unquoted: a `#` at the start or after whitespace begins a comment (`KEY=   # hint` is an empty value)
            value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip()
        if not value or key in env:
            continue
        env[key] = value
        loaded.append(key)
    mirror_env(env)  # a .env written for the former name (DEVHUB_X) still applies
    return loaded
