#!/usr/bin/env bash
# Set the agent secrets on your repos from credentials you already have locally. Nothing to paste.
#
#   scripts/set-agent-secrets.sh owner/repo [owner/repo ...]   # these repos
#   scripts/set-agent-secrets.sh --all                          # every onboarded clone under $DEVTOLI_WORKSPACE (~/devtoli/repos)
#   scripts/set-agent-secrets.sh --check owner/repo             # only show which secrets each repo has (no writes)
#   options: --dry-run   say what would be set, write nothing
#            --verify    spend one tiny `claude -p` call first to prove the token still works
#            --public    also set them on public repos (skipped by default: a public repo's workflows can be reached
#                        by anyone's issues, comments and pull requests; same as DEVTOLI_ONBOARD_SECRETS=public)
#
# The Claude credential is CLAUDE_CODE_OAUTH_TOKEN (your subscription, from `claude setup-token`) or ANTHROPIC_API_KEY
# (an API key; the better fit for shared or public repos). At least one is needed; whichever you have is set.
# Each value is taken from, first match wins:
#   1. the environment      2. <this repo>/.env      3. the `export NAME=…` line in ~/.zshrc, ~/.zprofile, ~/.bashrc
# Rotate the token with `claude setup-token` (or the key in the Anthropic console), update that line (or .env), run again.
# AGENT_GH_PAT, PHOENIX_ENDPOINT and PHOENIX_API_KEY are set as well whenever they are in the environment or .env.
# Values are handed to `gh secret set` on stdin, never on a command line. Credentials are never printed.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# ~/devtoli, or ~/.devtoli when ~/devtoli is the source checkout, or an existing ~/devhub from before the rename
# (the same rule as home() in hub/app/paths.py)
DEVTOLI_HOME="${DEVTOLI_HOME:-$(d="$HOME/devtoli"; [ -f "$d/hub/app/paths.py" ] && d="$HOME/.devtoli"; [ -d "$HOME/devhub" ] && [ ! -e "$d" ] && echo "$HOME/devhub" || echo "$d")}"
WORKSPACE="${DEVTOLI_WORKSPACE:-${DEVHUB_WORKSPACE:-$DEVTOLI_HOME/repos}}"
CLAUDE_NAMES=(CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY)
NAMES=("${CLAUDE_NAMES[@]}" AGENT_GH_PAT PHOENIX_ENDPOINT PHOENIX_API_KEY)
dry=0 verify=0 check=0 all=0 public=0
[[ "${DEVTOLI_ONBOARD_SECRETS:-${DEVHUB_ONBOARD_SECRETS:-${ONBOARD_SECRETS:-}}}" == "public" ]] && public=1
repos=()
for a in "$@"; do
  case "$a" in
    --dry-run) dry=1 ;; --verify) verify=1 ;; --check) check=1 ;; --all) all=1 ;; --public) public=1 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    */*) repos+=("$a") ;;
    *) echo "unknown argument: $a (repos are owner/name)" >&2; exit 2 ;;
  esac
done

command -v gh >/dev/null || { echo "install the GitHub CLI first: https://cli.github.com" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "run: gh auth login" >&2; exit 1; }

# ---- find a value for NAME: env, then .env, then shell profiles (export lines). Prints "source<TAB>value". ----
value_of() {
  local name="$1" v line f src=""
  v="${!name:-}"
  if [[ -n "$v" ]]; then
    src="environment"
  else
    for f in "$here/.env" "$HOME/.zshrc" "$HOME/.zprofile" "$HOME/.bashrc"; do
      [[ -f "$f" ]] || continue
      line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${name}=" "$f" 2>/dev/null | tail -n 1 || true)"
      [[ -n "$line" ]] || continue
      v="${line#*=}"
      v="${v%%[[:space:]]#*}"                       # drop an inline comment
      v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"   # drop surrounding quotes
      v="$(printf '%s' "$v" | sed -E 's/[[:space:]]+$//')"
      if [[ -n "$v" ]]; then src="$f"; break; fi
      v=""
    done
  fi
  printf '%s\t%s\n' "$src" "$v"
}

# ---- which repos ----
if (( all )); then
  while IFS= read -r g; do
    d="$(dirname "$g")"
    [[ -f "$d/.github/workflows/agent-spec.yml" ]] || continue
    repos+=("$(basename "$(dirname "$d")")/$(basename "$d")")
  done < <(find "$WORKSPACE" -mindepth 3 -maxdepth 3 -name .git -not -path "*/.worktrees/*" 2>/dev/null)
fi
(( ${#repos[@]} )) || { echo "no repos given. Usage: $0 owner/repo … | --all | --check owner/repo" >&2; exit 2; }

# ---- check mode: read-only ----
if (( check )); then
  for r in "${repos[@]}"; do
    have="$(gh secret list --repo "$r" 2>/dev/null | awk '{print $1}' | tr '\n' ' ')"
    printf '%-40s' "$r"
    for n in "${NAMES[@]}"; do [[ " $have " == *" $n "* ]] && printf ' %s✓' "$n" || printf ' %s✗' "$n"; done
    echo
  done
  exit 0
fi

# ---- gather values (bash 3.2 on macOS: no associative arrays, so VAL_<NAME> / SRC_<NAME>) ----
for n in "${NAMES[@]}"; do
  IFS=$'\t' read -r src v < <(value_of "$n")
  eval "VAL_$n=\$v; SRC_$n=\$src"
done
if [[ -z "$VAL_CLAUDE_CODE_OAUTH_TOKEN$VAL_ANTHROPIC_API_KEY" ]]; then
  echo "No Claude credential found: neither CLAUDE_CODE_OAUTH_TOKEN nor ANTHROPIC_API_KEY is in the environment, $here/.env or your shell profile." >&2
  echo "Create a token with:  claude setup-token   and put it in $here/.env as CLAUDE_CODE_OAUTH_TOKEN=…  (or put an API key there as ANTHROPIC_API_KEY=…)" >&2
  exit 1
fi
for n in "${CLAUDE_NAMES[@]}"; do
  vn="VAL_$n"; sn="SRC_$n"
  v="${!vn}"
  [[ -n "$v" ]] && echo "$n: ${#v} chars, from ${!sn}" || echo "$n: not set locally, skipped"
done
for n in AGENT_GH_PAT PHOENIX_ENDPOINT PHOENIX_API_KEY; do
  vn="VAL_$n"; sn="SRC_$n"
  [[ -n "${!vn}" ]] && echo "$n: from ${!sn}" || echo "$n: not set locally, skipped"
done

# ---- optional: prove each Claude credential works before pushing it anywhere (one tiny call each) ----
if (( verify )); then
  command -v claude >/dev/null || { echo "--verify needs the claude CLI on PATH" >&2; exit 1; }
  for n in "${CLAUDE_NAMES[@]}"; do
    vn="VAL_$n"; [[ -n "${!vn}" ]] || continue
    vdir="$(mktemp -d)"   # an empty directory of our own: nothing there for Claude Code to load as project settings
    # only this credential in the environment, so the call proves this one (an API key would win over the token);
    # unset and export are builtins, so the value never appears on a command line
    out="$(unset CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY; export "$n=${!vn}"; cd "$vdir" && claude -p "Reply with exactly: pong" --output-format json --setting-sources user \
          --model claude-haiku-5-5 --max-turns 1 --permission-mode dontAsk --no-session-persistence --tools "" 2>/dev/null || true)"
    rmdir "$vdir" 2>/dev/null || true
    if grep -q '"is_error":false' <<<"$out" && grep -qi pong <<<"$out"; then
      echo "verify: $n works (one haiku call)"
    else
      echo "verify: $n did NOT work. Replace it (claude setup-token, or a new key), update the source above, retry." >&2
      exit 1
    fi
  done
fi

# ---- set ----
for r in "${repos[@]}"; do
  vis="$(gh repo view "$r" --json visibility --jq .visibility 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)"
  if [[ "$vis" != "private" && "$vis" != "internal" ]] && (( ! public )); then
    echo "$r: skipped, the repo is ${vis:-of unknown visibility}. Its workflows can be reached by outside issues, comments and pull requests; add --public if you want the credentials there." >&2
    continue
  fi
  have="$(gh secret list --repo "$r" 2>/dev/null | awk '{print $1}' | tr '\n' ' ')" || { echo "$r: cannot list secrets (no access?)" >&2; continue; }
  for n in "${NAMES[@]}"; do
    vn="VAL_$n"; v="${!vn}"
    [[ -n "$v" ]] || continue
    state="new"; [[ " $have " == *" $n "* ]] && state="updated"
    if (( dry )); then
      echo "$r: would set $n ($state)"
    else
      printf '%s' "$v" | gh secret set "$n" --repo "$r" && echo "$r: $n $state"
    fi
  done
done
(( dry )) && echo "(dry run: nothing written)" || true
