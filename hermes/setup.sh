#!/usr/bin/env bash
# Registers the devtoli skill, GitHub webhook routes and cron jobs with a running Hermes install.
# Run once after `hermes gateway setup` (Slack) and after copying hermes/config.yaml and ~/.hermes/.env.
#
#   DEVTOLI_REPOS=you/app1,you/app2 hermes/setup.sh
#
# Each `webhook subscribe` prints a URL and an HMAC secret. Add them in GitHub (org or repo → Settings → Webhooks):
# payload URL = the printed URL (through your tunnel), content type application/json, secret = the printed secret,
# events = the ones listed per route below.
set -euo pipefail
cd "$(dirname "$0")"

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
DELIVER="${DELIVER:-slack}"          # slack | telegram | discord | log

echo "== skill"
mkdir -p "$HERMES_HOME/skills/devtoli-ops"
cp skills/devtoli-ops/SKILL.md "$HERMES_HOME/skills/devtoli-ops/SKILL.md"

echo "== webhook routes (GitHub events: issues / pull_request / workflow_run)"
hermes webhook subscribe github-issues --events "issues" --skills devtoli-ops --deliver "$DELIVER" \
  --description "Story intake + spec:ready notices" \
  --prompt "GitHub issues event '{action}' on {repository.full_name}#{issue.number} '{issue.title}' by {sender.login}. Labels now: {issue.labels}. Body: {issue.body}. Follow the devtoli-ops skill: on 'opened' check the story is specifiable; on 'labeled' with spec:ready tell me it is waiting for approval; on 'labeled' with agent:blocked relay the agent's questions from the last comment; otherwise respond [SILENT]."

hermes webhook subscribe github-pulls --events "pull_request" --skills devtoli-ops --deliver "$DELIVER" \
  --description "PR opened/ready notices" \
  --prompt "GitHub pull_request event '{action}' on {repository.full_name}#{pull_request.number} '{pull_request.title}' from branch {pull_request.head.ref}: {pull_request.html_url}. If action is opened or ready_for_review and the branch starts with agent/, tell me in one line that a PR is ready for review. Otherwise respond [SILENT]."

hermes webhook subscribe github-ci --events "workflow_run" --skills devtoli-ops --deliver "$DELIVER" \
  --description "Failed CI runs" \
  --prompt "GitHub workflow_run '{workflow_run.name}' on {repository.full_name} branch {workflow_run.head_branch} finished with conclusion '{workflow_run.conclusion}': {workflow_run.html_url}. If the conclusion is failure, tell me in one line with the link; the triage workflow will comment the analysis on the PR. Otherwise respond [SILENT]."

echo "== cron"
hermes cron create "0 8 * * 1-5" \
  "Morning dev digest for repos $DEVTOLI_REPOS: list issues waiting for approval (spec:ready), blocked (agent:blocked), PRs to review (agent:pr), and workflow runs that failed in the last 24h. Follow the devtoli-ops skill format. If nothing is waiting on me, say so in one line." \
  --name "devtoli morning digest" --skill devtoli-ops --deliver "$DELIVER"

hermes cron create "every 2h" \
  "For repos $DEVTOLI_REPOS: find issues that have carried the label agent:spec or agent:build for more than 2 hours with no new comment (the workflow probably failed). For each, link the latest Actions run. If none, respond [SILENT]." \
  --name "devtoli stuck-work check" --skill devtoli-ops --deliver "$DELIVER"

echo
echo "Done. Now: hermes webhook list   (copy each URL + secret into GitHub webhooks)"
echo "      hermes cron list"
