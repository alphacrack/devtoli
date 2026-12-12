"""Every DEVTOLI_* setting read by the code must be in .env.example.

A contributor who adds a setting and forgets the example file makes the
cockpit look broken for the next person. The test names the missing ones.
"""

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"

# Names the cockpit sets for itself, or that only a supervisor passes down to
# a child process. They are not settings a person writes in .env.example.
INTERNAL = {
    "DEVTOLI_ADOPT",  # set by the supervisor for an adopted service
    "DEVTOLI_GENERATION",  # set by the supervisor, one per service start
    "DEVTOLI_INSTANCE_ID",  # set by the supervisor for each service
    "DEVTOLI_INSTANCE_URL",  # set by the supervisor from its own port
    "DEVTOLI_LISTEN_FD",  # socket handed to an adopted service
    "DEVTOLI_ROLE",  # set by the supervisor and by the container entrypoint
    "DEVTOLI_RUN_ID",  # set for a run, so devtolictl can name its caller
    "DEVTOLI_URL",  # filled in by a run that talks to a local cockpit
    "DEVTOLI_WHISPER_PORT",  # chosen by the supervisor for each voice instance
    "DEVTOLI_X",  # a placeholder in the DEVHUB_X -> DEVTOLI_X rename docstring
}

SETTING = re.compile(r"\bDEVTOLI_[A-Z0-9_]+\b")


def settings_in_code() -> set[str]:
    found: set[str] = set()
    for path in APP_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in SETTING.finditer(text):
            name = match.group(0)
            # a name the code builds, such as DEVTOLI_UPSTREAM_<SERVICE>, is
            # a prefix, not a setting of its own
            if name.endswith("_"):
                continue
            found.add(name)
    return found - INTERNAL


def documented_settings() -> set[str]:
    return set(SETTING.findall(ENV_EXAMPLE.read_text(encoding="utf-8")))


def test_env_example_documents_every_setting():
    missing = sorted(settings_in_code() - documented_settings())
    assert not missing, f"settings in hub/app/ that .env.example does not list: {missing}"
