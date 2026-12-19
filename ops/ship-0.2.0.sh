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

# These checks must exist and pass before a merge. Any other check must not fail either, except the Claude review job,
# which is advisory: it fails at once when the repo has no Anthropic secret, so it is reported and never waited on.
REQUIRED_CHECKS='["lint", "tests (3.11)", "tests (3.13)"]'
ADVISORY_CHECKS='["review"]'

# One line, "failed|waiting|advisory", each a list of check names. No output means gh failed: the caller must retry.
check_summary() {
  gh pr checks "$1" -R "$REPO" --json name,bucket --jq "
    ($REQUIRED_CHECKS) as \$required | ($ADVISORY_CHECKS) as \$advisory
    | map(select(.name as \$n | \$advisory | index(\$n) | not)) as \$counted
    | [ (\$counted | map(select(.bucket == \"fail\" or .bucket == \"cancel\") | .name)),
        ((\$counted | map(select(.bucket == \"pending\") | .name))
          + (\$required - (\$counted | map(select(.bucket == \"pass\") | .name))) | unique),
        (map(select(.bucket == \"fail\" and (.name as \$n | \$advisory | index(\$n))) | .name)) ]
    | map(join(\", \")) | join(\"|\")" 2>/dev/null || true
}

# wait_green <pr> <sha>: wait until that commit is the PR's head and its required checks have all passed.
wait_green() {
  local pr=$1 sha=$2 head summary failed waiting="no answer from GitHub yet" advisory
  ((DRY)) && { note "(dry run) would wait for the checks of #$pr"; return; }
  note "waiting for the checks of #$pr"
  for _ in $(seq 1 120); do  # up to about 40 minutes
    head=$(gh pr view "$pr" -R "$REPO" --json headRefOid --jq .headRefOid 2>/dev/null || true)
    summary=""
    [[ $head == "$sha" ]] && summary=$(check_summary "$pr")
    if [[ -n $summary ]]; then
      IFS='|' read -r failed waiting advisory <<<"$summary"
      [[ -z $failed ]] || die "CI is not green on #$pr ($failed): https://github.com/$REPO/pull/$pr"
      if [[ -z $waiting ]]; then
        [[ -z $advisory ]] || note "#$pr: advisory check failed ($advisory), not blocking"
        note "#$pr is green"
        return
      fi
    fi
    sleep 20
  done
  die "#$pr is not green after 40 minutes (waiting for: $waiting): https://github.com/$REPO/pull/$pr"
}

# own_pr <branch> <state>: "number STATE" of the newest PR from that branch of this repo; a fork's branch does not count.
own_pr() {
  gh pr list -R "$REPO" --head "$1" --state "$2" --json number,state,isCrossRepository \
    --jq 'map(select(.isCrossRepository | not)) | .[0] | select(.) | "\(.number) \(.state)"'
}

# rebase_and_check <branch>: rebase it on origin/main in a throwaway worktree, after checking that the remote branch has
# no commits the local one lacks (they would be overwritten by the push). Sets REMOTE_SHA for the push's lease.
REMOTE_SHA=""
rebase_and_check() {
  local branch=$1 extra kept
  git rev-parse -q --verify "refs/heads/$branch" >/dev/null || die "local branch $branch is missing"
  run git fetch -q origin
  REMOTE_SHA=$(git rev-parse -q --verify "refs/remotes/origin/$branch" || true)
  if [[ -n $REMOTE_SHA ]]; then
    extra=$(git cherry "$branch" "$REMOTE_SHA" origin/main | sed -n 's/^+ //p')
    [[ -z $extra ]] || die "origin/$branch has commits your local branch lacks: ${extra//$'\n'/ }; bring them in first"
  fi
  new_worktree "$branch"
  if ! ( cd "$WT" && run git rebase -q origin/main ); then
    kept=$WT; WT=""  # keep it: the rebase to finish is in there
    die "$branch does not rebase cleanly; resolve it in $kept, run git rebase --continue there, then: git worktree remove $kept"
  fi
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
    wait_green "$pr" "$sha"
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
    existing=$(own_pr "$branch" all)
    if [[ $existing == *MERGED ]]; then note "$branch already merged (#${existing% *})"; continue; fi
    rebase_and_check "$branch"
    run git push -q --force-with-lease="$branch:$REMOTE_SHA" -u origin "$branch"
    if [[ -z $existing ]]; then
      body=$(git log -1 --format=%b "$branch" | sed '/^Co-Authored-By:/d')
      run gh pr create -R "$REPO" --base main --head "$branch" --title "$title (#$issue)" \
        --body "$body

Closes #$issue

🤖 Generated with [Claude Code](https://claude.com/claude-code)"
    fi
    ((DRY)) && { note "(dry run) would wait for and merge the PR of $branch"; continue; }
    pr=$(own_pr "$branch" open); pr=${pr% *}
    [[ -n $pr ]] || die "no open PR for $branch"
    sha=$(git rev-parse "$branch")
    wait_green "$pr" "$sha"
    cleanup  # gh deletes the local branch after the merge, which git refuses while a worktree has it checked out
    run gh pr merge "$pr" -R "$REPO" --squash --delete-branch --match-head-commit "$sha"
  done
fi

# ---------- release ----------
if stage_on release; then
  say "release $VERSION"
  if gh release view "v$VERSION" -R "$REPO" >/dev/null 2>&1; then
    note "v$VERSION is already released"
  else
    existing=$(own_pr "$RELEASE_BRANCH" all)
    pr=${existing% *}
    if [[ $existing != *MERGED ]]; then
      rebase_and_check "$RELEASE_BRANCH"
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
      run git push -q --force-with-lease="$RELEASE_BRANCH:$REMOTE_SHA" -u origin "$RELEASE_BRANCH"
      if [[ -z $existing ]]; then
        run gh pr create -R "$REPO" --base main --head "$RELEASE_BRANCH" --title "Release $VERSION" \
          --body "Dates the $VERSION section of CHANGELOG.md and lists the contributed changes (#43, #44, #120). Also adds \`ops/ship-$VERSION.sh\`, the script that merged the PRs of this release.

🤖 Generated with [Claude Code](https://claude.com/claude-code)"
      fi
      if ((!DRY)); then
        pr=$(own_pr "$RELEASE_BRANCH" open); pr=${pr% *}
        [[ -n $pr ]] || die "no open PR for $RELEASE_BRANCH"
        sha=$(git rev-parse "$RELEASE_BRANCH")
        wait_green "$pr" "$sha"
        cleanup
        run gh pr merge "$pr" -R "$REPO" --squash --delete-branch --match-head-commit "$sha"
      fi
    fi
    run git fetch -q origin
    target=origin/main  # dry run only; a real run tags the release PR's merge commit, whatever landed on main since
    if ((!DRY)); then
      target=$(gh pr view "$pr" -R "$REPO" --json mergeCommit --jq '.mergeCommit.oid // empty')
      [[ -n $target ]] || die "#$pr has no merge commit yet; run again with --from release"
    fi
    notes=$(mktemp "${TMPDIR:-/tmp}/devtoli-notes.XXXXXX")
    git show "$target:CHANGELOG.md" | awk -v v="## [$VERSION]" 'index($0, v) == 1 {on = 1; next} on && /^## \[/ {exit} on' > "$notes"
    ((DRY)) || [[ -s $notes ]] || die "could not find the $VERSION section in CHANGELOG.md at $target"
    run gh release create "v$VERSION" -R "$REPO" --target "$target" --title "devtoli $VERSION" --notes-file "$notes"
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
