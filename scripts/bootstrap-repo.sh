#!/usr/bin/env bash
# Wire one GitHub repo into the devtoli pipeline. Run from anywhere:
#
#   scripts/bootstrap-repo.sh owner/name [path-to-local-clone]
#
# It: creates the pipeline labels, copies templates/repo/ into the clone (without overwriting your files),
# sets the CLAUDE_CODE_OAUTH_TOKEN secret (and AGENT_GH_PAT / PHOENIX_* if present in the environment),
# and initialises OpenSpec. Commit and push the result yourself, then install the Claude GitHub App.
set -euo pipefail
repo="${1:?usage: $0 owner/name [clone-path]}"
clone="${2:-.}"
here="$(cd "$(dirname "$0")/.." && pwd)"

command -v gh >/dev/null || { echo "install the GitHub CLI first: https://cli.github.com"; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "run: gh auth login"; exit 1; }

echo "== labels on $repo"
python3 - "$here/templates/repo/.github/labels.yml" "$repo" <<'EOF'
import re, subprocess, sys
text = open(sys.argv[1]).read()
for name, color, desc in re.findall(r'- name: (\S+)\n\s+color: "([0-9a-f]+)"\n\s+description: (.+)', text):
    subprocess.run(["gh", "label", "create", name, "--repo", sys.argv[2], "--color", color, "--description", desc.strip(), "--force"], check=True)
EOF

echo "== templates into $clone (existing files are kept)"
mkdir -p "$clone"
(cd "$here/templates/repo" && find . -type f | while read -r f; do
  dest="$clone/$f"
  if [ -e "$dest" ]; then echo "keep   $f"; else mkdir -p "$(dirname "$dest")"; cp "$f" "$dest"; echo "add    $f"; fi
done)
chmod +x "$clone/scripts/agent.sh"

echo "== secrets"
# Values go to gh on stdin (never on a command line, where `ps` would show them). A public repo's workflows can be reached
# by outside issues, comments and pull requests, so credentials are only copied there when you ask: ONBOARD_SECRETS=public.
visibility=$(gh repo view "$repo" --json visibility --jq .visibility 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)
set_secret() {  # name value
  [ -n "$2" ] || return 1
  printf '%s' "$2" | gh secret set "$1" --repo "$repo" && echo "secret $1 set"
}
if [ "$visibility" != "private" ] && [ "$visibility" != "internal" ] && [ "${ONBOARD_SECRETS:-}" != "public" ]; then
  echo "secrets skipped: $repo is ${visibility:-of unknown visibility}. Set them yourself if you want the pipeline there:"
  echo "  gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo $repo     (or ANTHROPIC_API_KEY for a shared repo)"
  echo "or re-run with ONBOARD_SECRETS=public."
else
  set_secret CLAUDE_CODE_OAUTH_TOKEN "${CLAUDE_CODE_OAUTH_TOKEN:-}" || set_secret ANTHROPIC_API_KEY "${ANTHROPIC_API_KEY:-}" || {
    echo "No CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY in the environment. Generate a token with: claude setup-token   then:"
    echo "  gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo $repo"
  }
  set_secret AGENT_GH_PAT "${AGENT_GH_PAT:-}" || echo "AGENT_GH_PAT not set: PRs opened by the build workflow will not trigger CI/review (see README)."
  set_secret PHOENIX_ENDPOINT "${PHOENIX_ENDPOINT:-}" || true
  set_secret PHOENIX_API_KEY "${PHOENIX_API_KEY:-}" || true
fi

echo "== openspec"
if [ ! -d "$clone/openspec" ]; then
  (cd "$clone" && npx -y @fission-ai/openspec@latest init --tools claude 2>/dev/null || npx -y @fission-ai/openspec@latest init) || echo "openspec init needs a terminal; run it in the clone."
fi

cat <<EOF

Next:
  1. Review what was added, then commit it on a branch and open a pull request:
       cd $clone && git checkout -b devtoli/onboard && git add -A && git commit -m "chore: agent pipeline" && git push -u origin devtoli/onboard
  2. Install the Claude GitHub App on $repo: https://github.com/apps/claude  (or run /install-github-app in claude)
  3. Set the name of your test workflow in .github/workflows/agent-ci-triage.yml (workflows: ["CI"]).
  4. Fill in CLAUDE.md (stack, test command) and add your test commands to .claude/settings.json permissions.allow.
  5. Open an issue with the "User story" template and add the label agent:spec.
EOF
