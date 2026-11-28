#!/usr/bin/env bash
# Install the OpenHands engine for the cockpit: the OpenHands Software Agent SDK in its own Python 3.12 venv
# (~/devtoli/openhands/.venv), used by scripts/oh_bridge.py when a run's engine is `openhands`.
#
#   scripts/setup-openhands.sh            # install or upgrade (pinned versions below)
#   scripts/setup-openhands.sh --check    # only report what is installed
#
# OpenHands talks to models through LiteLLM and needs an API key: put LLM_MODEL and LLM_API_KEY in .env
# (a Claude subscription login cannot be used by third-party agents; an Anthropic API key or any other provider can).
set -euo pipefail

# ~/devtoli, or ~/.devtoli when ~/devtoli is the source checkout, or an existing ~/devhub from before the rename
# (the same rule as home() in hub/app/paths.py)
DEVTOLI_HOME="${DEVTOLI_HOME:-$(d="$HOME/devtoli"; [ -f "$d/hub/app/paths.py" ] && d="$HOME/.devtoli"; [ -d "$HOME/devhub" ] && [ ! -e "$d" ] && echo "$HOME/devhub" || echo "$d")}"
OH_DIR="${DEVTOLI_OPENHANDS_DIR:-${DEVHUB_OPENHANDS_DIR:-$DEVTOLI_HOME/openhands}}"
VENV="$OH_DIR/.venv"
PY="${DEVTOLI_OPENHANDS_PYTHON:-$VENV/bin/python}"
VERSION="${OPENHANDS_SDK_VERSION:-1.58.0}"
PKGS=(openhands-sdk=="$VERSION" openhands-tools=="$VERSION" openhands-workspace=="$VERSION" openhands-agent-server=="$VERSION")

check() {
  if [ -x "$PY" ]; then
    OPENHANDS_SUPPRESS_BANNER=1 "$PY" - <<'EOF'
import importlib.metadata as m, sys
try:
    print(f"openhands-sdk {m.version('openhands-sdk')} · tools {m.version('openhands-tools')} · agent-server {m.version('openhands-agent-server')} · {sys.executable}")
except m.PackageNotFoundError as e:
    print(f"OpenHands SDK missing in {sys.executable}: {e}"); sys.exit(1)
EOF
  else
    echo "no OpenHands venv at $VENV (run scripts/setup-openhands.sh)"; return 1
  fi
  if [ -z "${LLM_API_KEY:-}" ] && ! grep -qs "^LLM_API_KEY=." "$(dirname "$0")/../.env" 2>/dev/null; then
    echo "LLM_API_KEY is not set (.env): OpenHands runs will fail until it is"
  fi
}

if [ "${1:-}" = "--check" ]; then check; exit $?; fi

command -v uv >/dev/null || { echo "uv is required (https://docs.astral.sh/uv/)"; exit 1; }
mkdir -p "$OH_DIR"
[ -x "$VENV/bin/python" ] || uv venv --python 3.12 "$VENV"
uv pip install --python "$VENV/bin/python" -q "${PKGS[@]}"
command -v tmux >/dev/null || echo "note: tmux is not installed; the agent's terminal falls back to plain subprocesses (fine for most tasks)"
check
echo "OpenHands engine ready. Set DEVTOLI_ENGINE=openhands in .env to make it the default, or pick it per run (--engine / the Launch dialog)."
