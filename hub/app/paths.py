"""Where devtoli keeps its files, and the bridge from the project's former name (DevHub).

Installs made before the rename keep working unchanged: settings written as DEVHUB_X are read as DEVTOLI_X, an existing
~/devhub directory stays the home directory, and an existing devhub.db stays the database. Standard library only (the
supervisor imports this)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import MutableMapping

PREFIX, LEGACY_PREFIX = "DEVTOLI_", "DEVHUB_"


def mirror_env(env: MutableMapping[str, str] | None = None) -> None:
    """Every DEVHUB_X becomes DEVTOLI_X unless DEVTOLI_X has a value too (the new name wins). An empty DEVTOLI_X counts
    as unset: a container that passes `DEVTOLI_TOKEN=` must not switch off the token an older `DEVHUB_TOKEN` sets."""
    env = os.environ if env is None else env
    for key in [k for k in env if k.startswith(LEGACY_PREFIX)]:
        new = PREFIX + key[len(LEGACY_PREFIX):]
        if not env.get(new):
            env[new] = env[key]


def is_checkout(path: Path) -> bool:
    """True when `path` is a copy of devtoli's source (what `git clone …/devtoli` in the home folder makes)."""
    return (path / "hub" / "app" / "paths.py").is_file()


def home() -> Path:
    """DEVTOLI_HOME, else ~/devtoli; a ~/devhub from before the rename is kept while there is no ~/devtoli.

    When ~/devtoli is the source checkout itself, the data goes to ~/.devtoli instead: runtime files and the clones of
    onboarded repos must not live inside devtoli's own git tree (agents there would also load its CLAUDE.md).
    scripts/set-agent-secrets.sh, setup-voice.sh and setup-openhands.sh repeat this rule in bash."""
    explicit = os.environ.get("DEVTOLI_HOME")
    if explicit:
        return Path(explicit).expanduser()
    new, old = Path("~/devtoli").expanduser(), Path("~/devhub").expanduser()
    if is_checkout(new):
        new = Path("~/.devtoli").expanduser()
    return old if old.is_dir() and not new.exists() else new


def setting_dir(name: str, default: str) -> Path:
    """A directory from DEVTOLI_<name>, else <home>/<default>."""
    value = os.environ.get(PREFIX + name)
    return Path(value).expanduser() if value else home() / default


def database(data_dir: Path) -> Path:
    old = Path(data_dir) / "devhub.db"
    return old if old.exists() else Path(data_dir) / "devtoli.db"


mirror_env()
