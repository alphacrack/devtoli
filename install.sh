#!/usr/bin/env bash
# One-time setup: a virtualenv with the hub's dependencies, then how to start. Safe to re-run.
#   ./install.sh            install
#   ./install.sh --demo     install, then start the cockpit on demo data (no GitHub token, no Claude login needed)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null || { echo "python3 not found. Install Python 3.11 or newer." >&2; exit 1; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "Python 3.11 or newer is required (found $("$PY" -V 2>&1))." >&2; exit 1; }
[ -d hub/.venv ] || "$PY" -m venv hub/.venv
hub/.venv/bin/python -m pip install --quiet --upgrade pip
hub/.venv/bin/python -m pip install --quiet -r hub/requirements.txt
[ -f .env ] || (umask 077 && cp .env.example .env)   # it will hold tokens: readable by you only
chmod go-rwx .env 2>/dev/null || true
echo "Installed. Optional tools the cockpit uses when present:"
for tool in git gh claude; do
  if command -v "$tool" >/dev/null; then echo "  ok       $tool"; else echo "  missing  $tool"; fi
done
cat <<'TXT'

Start it:
  DEVTOLI_DEMO=1 scripts/devtoli up      demo data: every button works, nothing touches GitHub or spends tokens
  scripts/devtoli up                    live: uses GITHUB_TOKEN from .env, or the GitHub CLI's login (gh auth login)
Then open http://127.0.0.1:8080   ·   scripts/devtoli status | logs <service> -f | down

Agents need Claude Code (https://claude.com/claude-code): `claude login` on this machine is enough.
TXT
if [ "${1:-}" = "--demo" ]; then DEVTOLI_DEMO=1 exec scripts/devtoli up; fi
