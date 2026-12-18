#!/usr/bin/env bash
# Ship devtoli 0.2.0: the steps an agent may not take (merge, push, release, switch on Pages), in order, for the
# operator to run. Each step is skipped when it is already done, so the script can be run again after a failure.
#
#   bash <(git show release/0.2.0:ops/ship-0.2.0.sh) --dry-run     # print every command, change nothing
#   bash <(git show release/0.2.0:ops/ship-0.2.0.sh)               # do it
#   bash <(git show release/0.2.0:ops/ship-0.2.0.sh) --from release  # resume at a stage
#
# Run it from anywhere inside the devtoli checkout. It never switches the branch of that checkout (the live cockpit
# serves it): every rebase and commit happens in a throwaway worktree.
#
# Stages:
#   prs       approve the CI of the reviewed fork PRs (#126, #129), wait for green, squash-merge #50, #51, #126, #129.
#             A PR whose head moved since it was reviewed is refused: review the new commits first.
#   reviews   request changes on #124 and #125 (mangled text in both).
#   branches  for feat/130-github-pages, feat/55-mask-more-secret-shapes, feat/70-diff-read-only: rebase on
#             origin/main, push, open the PR, wait for green, squash-merge. One at a time, so each is tested on top of
#             the one before.
#   release   on release/0.2.0: rebase, date the 0.2.0 section of CHANGELOG.md and list the merged contributions,
#             PR, green, merge; then tag v0.2.0 on main and publish the GitHub release with that section as notes.
#   pages     switch on GitHub Pages from main /docs and print the URL.
#
# Needs: gh logged in with write access to the repo (`gh auth status`), git, python3.
set -euo pipefail

REPO=alphacrack/devtoli
VERSION=0.2.0
RELEASE_BRANCH=release/$VERSION
STAGES=(prs reviews branches release pages)

# The fork PRs and the head commit each was reviewed at (2026-12-18). The issue each closes is in its own body.
REVIEWED_PRS=(
  "50 cb0f279eb77f05ef4cca3c5b5051dbfc4b260322"
  "51 4e61fd6a1970ce5763e4610a18c76428ba5c98f1"
  "126 a2152ccc88a5232f056303b03650efda529af04e"
  "129 f32210b27868b806b0b1d7c46c35d309ddfc6722"
)
# Own branches, in merge order, with the issue each closes and the PR title.
OWN_BRANCHES=(
  "feat/130-github-pages|130|Project site for GitHub Pages in docs/"
  "feat/55-mask-more-secret-shapes|55|Secret masking: Stripe keys, JWTs, private key blocks and URL passwords"
  "feat/70-diff-read-only|70|Diff: read the worktree without touching its index"
)

DRY=0
FROM=""
while (($#)); do
  case "$1" in
    --dry-run) DRY=1 ;;
    --from) FROM="${2:?--from needs a stage: ${STAGES[*]}}"; shift ;;
    -h|--help) echo "usage: ship-$VERSION.sh [--dry-run] [--from ${STAGES[*]// /|}]; the header of the script says what each stage does"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
note() { printf '   %s\n' "$*"; }
die()  { printf '\033[31mstopped: %s\033[0m\n' "$*" >&2; exit 1; }
run()  { printf '   + %s\n' "$*"; ((DRY)) || "$@"; }

ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || die "run this from inside the devtoli checkout"
cd "$ROOT"
WT=""
cleanup() { [[ -n $WT && -d $WT ]] && git worktree remove --force "$WT" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# ---------- helpers ----------
pr_state() { gh pr view "$1" -R "$REPO" --json state --jq .state; }

# The Claude review job is advisory (not a required check) and fails at once when the repo has no ANTHROPIC_API_KEY or
# CLAUDE_CODE_OAUTH_TOKEN secret: it is reported, never waited on. Every other check (tests, lint) must pass.
ADVISORY_CHECKS='["review"]'

# The checks of a PR that are not advisory and are in the given bucket (pending, fail, cancel, pass, skipping), by name.
checks_in() {
  gh pr checks "$1" -R "$REPO" --json name,bucket \
    --jq "[.[] | select((.name | IN(${ADVISORY_CHECKS}[]) | not) and .bucket == \"$2\") | .name] | join(\", \")" 2>/dev/null || true
}

# Wait until the PR has checks, then until the ones that count finish; fail if any of them fails.
wait_green() {
  local pr=$1 n pending failed advisory
  ((DRY)) && { note "(dry run) would wait for the checks of #$pr"; return; }
  for _ in $(seq 1 30); do
    n=$(gh pr checks "$pr" -R "$REPO" --json name --jq length 2>/dev/null || true)
    ((${n:-0} > 0)) && break
    sleep 10
  done
  ((${n:-0} > 0)) || die "#$pr has no checks after 5 minutes; look at it on GitHub"
  for _ in $(seq 1 120); do  # up to 40 minutes
    pending=$(checks_in "$pr" pending)
    [[ -z $pending ]] && break
    sleep 20
  done
  [[ -z $pending ]] || die "checks of #$pr still running after 40 minutes ($pending)"
  failed=$(checks_in "$pr" fail)$(checks_in "$pr" cancel)
  [[ -z $failed ]] || die "CI is not green on #$pr ($failed): $(gh pr view "$pr" -R "$REPO" --json url --jq .url)"
  advisory=$(gh pr checks "$pr" -R "$REPO" --json name,bucket \
    --jq "[.[] | select((.name | IN(${ADVISORY_CHECKS}[])) and .bucket == \"fail\") | .name] | join(\", \")" 2>/dev/null || true)
  [[ -n $advisory ]] && note "#$pr: advisory check failed ($advisory), not blocking; it needs an Anthropic secret on the repo"
  note "#$pr is green"
}

# Approve the workflow runs a first-time contributor's PR is waiting on ("action_required"), but only those for the
# commit that was reviewed: runs of older commits, or of another fork's branch with the same name, stay unapproved.
approve_fork_runs() {
  local pr=$1 sha=$2 head ids id
  head=$(gh pr view "$pr" -R "$REPO" --json headRefName --jq .headRefName)
  ids=$(gh run list -R "$REPO" --branch "$head" --status action_required --json databaseId,headSha \
        --jq ".[] | select(.headSha == \"$sha\") | .databaseId")
  [[ -z $ids ]] && { note "#$pr: no runs of $sha waiting for approval"; return; }
  for id in $ids; do run gh api -X POST "repos/$REPO/actions/runs/$id/approve" --silent; done
}

new_worktree() {  # new_worktree <branch>: a throwaway worktree with that branch checked out
  cleanup
  WT=$(mktemp -d "${TMPDIR:-/tmp}/devtoli-ship.XXXXXX")
  rmdir "$WT"
  git worktree add -q "$WT" "$1"
}

stage_on() {  # true when this stage should run (honours --from)
  if [[ -n $FROM ]]; then
    [[ $1 == "$FROM" ]] && FROM="" || return 1
  fi
  return 0
}

# ---------- preflight ----------
say "preflight"
gh auth status -h github.com >/dev/null 2>&1 || die "gh is not logged in: gh auth login"
[[ " ${STAGES[*]} " == *" ${FROM:-prs} "* ]] || die "unknown stage '$FROM'; one of: ${STAGES[*]}"
for spec in "${OWN_BRANCHES[@]}" "$RELEASE_BRANCH||"; do
  b=${spec%%|*}
  git rev-parse -q --verify "refs/heads/$b" >/dev/null || die "local branch $b is missing"
done
run git fetch -q origin
note "repo $REPO, version $VERSION$( ((DRY)) && echo ', DRY RUN')"

# ---------- prs ----------
if stage_on prs; then
  say "merge the reviewed PRs"
  for spec in "${REVIEWED_PRS[@]}"; do
    read -r pr sha <<<"$spec"
    state=$(pr_state "$pr")
    [[ $state == MERGED ]] && { note "#$pr already merged"; continue; }
    [[ $state == OPEN ]] || die "#$pr is $state"
    head=$(gh pr view "$pr" -R "$REPO" --json headRefOid --jq .headRefOid)
    [[ $head == "$sha" ]] || die "#$pr moved since review ($sha -> $head): read the new commits, then update REVIEWED_PRS"
    approve_fork_runs "$pr" "$sha"
    wait_green "$pr"
    run gh pr merge "$pr" -R "$REPO" --squash --match-head-commit "$sha"
  done
fi

# ---------- reviews ----------
if stage_on reviews; then
  say "request changes on the docs PRs"
  review() {
    local pr=$1 body=$2
    [[ $(pr_state "$pr") == OPEN ]] || { note "#$pr is not open"; return; }
    if gh pr view "$pr" -R "$REPO" --json reviews --jq '.reviews[].state' | grep -q CHANGES_REQUESTED; then
      note "#$pr already has a change request"; return
    fi
    run gh pr review "$pr" -R "$REPO" --request-changes --body "$body"
  }
  review 124 "Thanks for this; the four problems it covers are the right ones. One thing before it can go in: most of the whisper.cpp section and everything after it (crash loops, missing hub/.venv) arrived as mangled bytes, as the diff view shows. Please re-save README.md as UTF-8 and push again."
  review 125 "Thanks, the diagram is a good start. A few things to fix:

- The jobs row of the table has mangled bytes (\`claude -p\` r…); please re-save as UTF-8.
- The table's separator row is \`| |--- |\`; it needs \`|---|---|\` to render.
- \`sup -- \"writes\" to --> state\` is not valid Mermaid (the stray \`to\`); \`sup -- \"writes\" --> state\`.
- \"Claude Code PI\" should be \"Claude Code CLI\".
- Line breaks mix \`<br/>\` and \`<br>\`; either is fine, one of them throughout."
fi

# ---------- branches ----------
if stage_on branches; then
  say "push, test and merge the agent's branches"
  for spec in "${OWN_BRANCHES[@]}"; do
    IFS='|' read -r branch issue title <<<"$spec"
    existing=$(gh pr list -R "$REPO" --head "$branch" --state all --json number,state --jq '.[0] | select(.) | "\(.number) \(.state)"')
    if [[ $existing == *MERGED ]]; then note "$branch already merged (#${existing% *})"; continue; fi
    run git fetch -q origin
    new_worktree "$branch"
    ( cd "$WT" && run git rebase -q origin/main ) || die "$branch does not rebase cleanly on origin/main; resolve it in $WT"
    run git push -q --force-with-lease -u origin "$branch"
    if [[ -z $existing ]]; then
      body=$(git log -1 --format=%b "$branch" | sed '/^Co-Authored-By:/d')
      run gh pr create -R "$REPO" --base main --head "$branch" --title "$title (#$issue)" \
        --body "$body

Closes #$issue

🤖 Generated with [Claude Code](https://claude.com/claude-code)"
    fi
    ((DRY)) && { note "(dry run) would wait for and merge the PR of $branch"; continue; }
    pr=$(gh pr list -R "$REPO" --head "$branch" --state open --json number --jq '.[0].number')
    [[ -n $pr ]] || die "no open PR for $branch"
    wait_green "$pr"
    cleanup  # gh deletes the local branch after the merge, which git refuses while a worktree has it checked out
    run gh pr merge "$pr" -R "$REPO" --squash --delete-branch --match-head-commit "$(git rev-parse "$branch")"
  done
fi

# ---------- release ----------
if stage_on release; then
  say "release $VERSION"
  if gh release view "v$VERSION" -R "$REPO" >/dev/null 2>&1; then
    note "v$VERSION is already released"
  else
    existing=$(gh pr list -R "$REPO" --head "$RELEASE_BRANCH" --state all --json number,state --jq '.[0] | select(.) | "\(.number) \(.state)"')
    if [[ $existing != *MERGED ]]; then
      run git fetch -q origin
      new_worktree "$RELEASE_BRANCH"
      ( cd "$WT" && run git rebase -q origin/main ) || die "$RELEASE_BRANCH does not rebase cleanly; resolve it in $WT"
      today=$(date +%Y-%m-%d)
      if grep -q "^## \[$VERSION\] - Unreleased" "$WT/CHANGELOG.md"; then  # dated already on an earlier run: leave it
        ((DRY)) && note "(dry run) would date the $VERSION section $today and add the contributed changes" || \
        python3 - "$WT/CHANGELOG.md" "$VERSION" "$today" <<'PY'
import re
import sys
path, version, today = sys.argv[1:]
text = open(path, encoding="utf-8").read()
head = f"## [{version}] - Unreleased\n"
assert head in text, f"no '{head.strip()}' in CHANGELOG.md"
start = text.index(head)
end = text.index("\n## [", start + len(head))
section = text[start:end].replace(head, f"## [{version}] - {today}\n")

def add(section, header, lines):
    marker = f"### {header}\n\n"
    new = "".join(f"- {line}\n" for line in lines if re.search(r"\(#\d+\)", line)[0] not in section)  # once only
    if marker in section:
        return section.replace(marker, marker + new, 1)
    return section.rstrip("\n") + f"\n\n{marker}{new}"

section = add(section, "Added", [
    "A `node --test` suite for the dashboard's formatting helpers and markdown renderer, which now live in "
    "`hub/app/static/format.js` (#44).",
    "A test that fails when a `DEVTOLI_*` setting is missing from `.env.example`; `DEVTOLI_HOME` is listed there now (#120).",
])
section = add(section, "Changed", [
    "`/api/runs/live` reads only the last 40 events of each run in SQL instead of decoding its whole history (#43).",
])
open(path, "w", encoding="utf-8").write(text[:start] + section + text[end:])
PY
        ( cd "$WT" && run git add CHANGELOG.md && run git commit -q -m "Release $VERSION: date the changelog, list the contributed changes" )
      fi
      run git push -q --force-with-lease -u origin "$RELEASE_BRANCH"
      if [[ -z $existing ]]; then
        run gh pr create -R "$REPO" --base main --head "$RELEASE_BRANCH" --title "Release $VERSION" \
          --body "Dates the $VERSION section of CHANGELOG.md and lists the contributed changes (#43, #44, #120). Also adds \`ops/ship-$VERSION.sh\`, the script that merged the PRs of this release.

🤖 Generated with [Claude Code](https://claude.com/claude-code)"
      fi
      if ((!DRY)); then
        pr=$(gh pr list -R "$REPO" --head "$RELEASE_BRANCH" --state open --json number --jq '.[0].number')
        [[ -n $pr ]] || die "no open PR for $RELEASE_BRANCH"
        wait_green "$pr"
        cleanup
        run gh pr merge "$pr" -R "$REPO" --squash --delete-branch --match-head-commit "$(git rev-parse "$RELEASE_BRANCH")"
      fi
    fi
    run git fetch -q origin
    notes=$(mktemp "${TMPDIR:-/tmp}/devtoli-notes.XXXXXX")
    git show origin/main:CHANGELOG.md | awk -v v="## [$VERSION]" 'index($0, v) == 1 {on = 1; next} on && /^## \[/ {exit} on' > "$notes"
    ((DRY)) || [[ -s $notes ]] || die "could not find the $VERSION section in CHANGELOG.md on origin/main"
    run gh release create "v$VERSION" -R "$REPO" --target main --title "devtoli $VERSION" --notes-file "$notes"
    rm -f "$notes"
  fi
fi

# ---------- pages ----------
if stage_on pages; then
  say "GitHub Pages"
  if gh api "repos/$REPO/pages" >/dev/null 2>&1; then
    note "Pages is already on"
  else
    run gh api -X POST "repos/$REPO/pages" -f "source[branch]=main" -f "source[path]=/docs" --silent
  fi
  ((DRY)) || note "site: $(gh api "repos/$REPO/pages" --jq .html_url 2>/dev/null || echo 'building, see Settings > Pages')"
fi

say "done"
