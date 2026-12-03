# Security policy

devtoli is a local, self-hosted cockpit for one operator. It runs coding agents on your machine and in your repositories, with your own GitHub and Claude credentials. Read the threat model below before you point it at code or issues you do not control.

## Supported versions

devtoli is pre-1.0. Only the latest release receives security fixes. There are no backports.

| Version | Supported |
|---|---|
| Latest release | Yes |
| Older releases | No |

## Reporting a vulnerability

Report vulnerabilities privately through GitHub private vulnerability reporting:

1. Open the repository: https://github.com/alphacrack/devtoli
2. Go to the **Security** tab.
3. Click **Report a vulnerability**.

Do not open a public issue, pull request or discussion for a vulnerability.

Please include:

- the release or commit you tested
- how devtoli was started (`scripts/devtoli up`, Docker, or a single process)
- the permission mode (guarded or god) and the engine (Claude Code or OpenHands)
- steps to reproduce, and what an attacker gains
- logs if they help, with tokens removed

You can expect a first response within 7 days. Please keep the details private until a fix is released.

## Scope and threat model

### What devtoli is

- A single-operator tool. It is not a multi-tenant service. There are no user accounts and no roles. Anyone who can use the dashboard or the control CLI acts as the operator.
- A process launcher. Agents run as your operating system user, in clones and worktrees on your disk.
- A client of your accounts. Agents act with your own GitHub and Claude credentials. A run can do whatever those credentials and the permission mode allow.

### What devtoli does to protect you

- **Local only.** The gateway binds to `127.0.0.1:8080`. Nothing listens on a public interface.
- **Host and Origin checks.** Requests with an unexpected `Host` header are refused. State-changing requests from a foreign `Origin` are refused, so a web page on another site cannot drive the cockpit from your browser.
- **Optional token.** When `DEVTOLI_TOKEN` is set, the API refuses requests that do not carry it.
- **Guarded permissions by default.** Coding agents get an allow list (tests, local git, read-only `gh`) and a deny list: `git push`, `git fetch`, `gh pr merge`, comments and reviews, secrets, edits under `.github/`, `.claude/` and `.git/`, reads of `.env` and of credential files in your home directory, `curl` and `wget`, and the git commands that throw away uncommitted work (`git reset --hard`, `git clean`, `git checkout -- <path>`, `git restore` of the working tree, `git stash pop`, `drop` and `clear`). The assistant and its workers get a named list of `gh` commands (issues, pull requests, runs, labels, search) and `devtolictl`, nothing else.
- **God mode is an explicit opt-in, for the whole cockpit.** `DEVTOLI_AGENT_PERMISSIONS=god` removes all permission checks. The dashboard shows when it is on. In guarded mode no single run can ask to bypass permissions, whether you, the assistant or a worker starts it.
- **The hub's tokens stay with the hub.** The hub's own `GITHUB_TOKEN`, `GH_TOKEN`, `DEVTOLI_TOKEN` and `AGENT_GH_PAT` are removed from the agent's environment. Agents use your own `gh` login for GitHub.
- **Careful onboarding.** Onboarding commits to a local branch and does not push. It copies credentials only to private repositories, unless you explicitly allow public ones (`DEVTOLI_ONBOARD_SECRETS=public`).
- **Hardened workflows.** The workflows that onboarding installs act only for people GitHub lists as `OWNER`, `MEMBER` or `COLLABORATOR`. They never run for pull requests from forks or for Dependabot's branches. A pipeline label counts only when a maintainer added it: one that an issue template applied for an outside author starts nothing.
- **A workflow that runs an agent cannot write.** The workflows that run Claude Code (`agent-spec`, `agent-build`, `agent-ci-triage`) have a read-only token and name no secret that could write. GitHub hands a runner only the secrets its workflow file mentions, so a personal access token never reaches a machine an agent ran on. What the agent produced leaves as an artifact. A separate workflow, `agent-publish`, holds the write access. It always runs the default branch's copy of itself and executes nothing the agent produced: it copies the files of one proposal, or fetches the commits, into a fresh checkout and publishes them.
- **The label approves what you read.** The agent gets the issue's title and body as they were when a maintainer added the label, not as they are by the time it runs, and without HTML comments, which GitHub does not show you. For the build step an outsider's issue body is left out: the approved proposal is the specification. The comment that asks for your approval lists every file of the proposal and shows the proposal and its tasks.
- **A branch cannot change its own pipeline.** `scripts/agent.sh`, the prompts, the result schema and the agent's permission settings are taken from the default branch. No agent loads `.claude/settings.json` or `.mcp.json` from the branch it works on. A spec branch can only differ from the default branch in its own `openspec/changes/<id>/` directory. A build only adds commits to the spec branch, never rewrites it, and is not published when its commits touch `.github/`, `.claude/`, `scripts/agent.sh`, `prompts/` or `schemas/`.
- **Untrusted input is labelled.** Issue text, comments and CI logs are passed to agents as untrusted data, not as instructions, inside a wrapper whose name is random for every run. Comments by people outside the three groups above are dropped.
- **A credential in the output stops the run.** Before anything is handed over, the agent's result, the files it wrote and its new commits are searched for the literal values of the job's credentials. A hit publishes nothing and tells you to rotate.
- **Private local data.** The data directory and the control socket are readable by your user only (modes `0700` and `0600`).
- **Redaction.** Token-shaped strings and the hub's own secrets are masked in everything the hub keeps from a run: events, results, errors, the assistant's feed and worker reports. What you type yourself, a prompt for example, is stored as typed.

### What devtoli cannot protect you from

- **Prompt injection.** Agents read issue and pull request text, comments, CI logs and the files in a repository. Any of these can contain text written to steer the agent. Labelling input as untrusted lowers the risk. It does not remove it. Assume that a determined author of such text can sometimes make an agent do something you did not ask for, within what the permission mode allows.
- **Guarded mode is not a sandbox.** The allow and deny lists match the commands an agent asks to run. They do not isolate the process. An agent in guarded mode may still run a repository's tests, and those tests are code that runs as your user, with your files and your network. Do not run agents on repositories whose code you would not run yourself.
- **God mode.** In god mode an agent can push, merge, read any file your user can read, and run any command. A successful prompt injection in god mode has the same reach. Do not use god mode on repositories that accept issues, comments or pull requests from people you do not trust.
- **Engine differences.** Guarded mode is built on Claude Code's permission settings. Runs on the optional OpenHands engine do not use those settings. Treat OpenHands runs as unrestricted.
- **Repository configuration is code.** A repository's `.claude/settings.json` and `.mcp.json` can change what a headless run does. Review changes to them as you would review CI configuration.
- **Your credentials.** A leaked or over-scoped GitHub token or Claude token is as dangerous here as anywhere. devtoli cannot narrow what a token is allowed to do.
- **The Claude credential in CI.** The job that runs the agent needs the Claude token or API key. devtoli removes the GitHub tokens from the agent, asks Claude Code to scrub credentials from the commands it runs and refuses to publish output that contains the literal value. The build step still runs your tests, which is code, on the same machine as that credential, with network access and (on GitHub's runners) `sudo`. An agent that was talked into it can read the credential and send it somewhere; an encoded or split value is not detected. This is the one secret the pipeline cannot keep from a build agent. On a public repository prefer an `ANTHROPIC_API_KEY` with a spend limit over your subscription token, label only issues you have read, and rotate the credential if a run stops because one appeared.
- **The assistant acts on your word, and reads GitHub.** In guarded mode the assistant can still add labels (which is how a spec is approved), comment and merge, because you ask it to. It also reads issue and pull request text. Text written to steer it could make it do one of those things unasked. Keep branch protection with required reviews on repositories that take outside contributions.
- **Agent pull requests run in your CI.** A pull request the pipeline opens is a branch of your repository, so your CI treats it like your own: it runs the agent's code with whatever secrets your CI workflows give to same-repository pull requests. Keep deployment credentials behind environments with required reviewers.
- **`MEMBER` and `COLLABORATOR` are GitHub's labels, not a permission check.** An organisation member without write access to the repository still counts as a member.
- **A private repository that becomes public keeps its secrets.** Onboarding skips public repositories, but it cannot follow a later change of visibility. Before you make a repository public, delete the agent secrets (`gh secret delete`) or decide that you want the pipeline there.
- **The tracing key.** With Phoenix tracing on, its endpoint and key are part of the agent's Claude Code settings in CI. Treat that key as visible to the agent.
- **Other users on the same machine.** A loopback port can be reached by every local user and process. Without `DEVTOLI_TOKEN`, each of them can use the cockpit as you.
- **No transport encryption.** The dashboard speaks plain HTTP on loopback. It is not built to be reached over a network. The event stream also accepts the token as a URL parameter, so treat any URL that contains it as a secret.

## Hardening checklist for operators

- Keep guarded mode. Turn on god mode only for repositories where you trust every person who can write an issue, a comment or a pull request.
- Set `DEVTOLI_TOKEN` when anyone else can reach the machine: shared hosts, other local accounts, remote desktop.
- Never expose port 8080. No port forwarding, no public tunnel, no reverse proxy without its own authentication.
- Use a fine-grained GitHub token, limited to the repositories you onboard and to the permissions the README lists.
- Review the workflows in `templates/repo/.github/workflows/` before you onboard a public repository. Read the onboarding commit before you push it.
- Prefer an API key over a personal subscription token for shared or team repositories. A repository secret that holds your personal token lets that repository's workflows act as you.
- Keep the data directory (`~/devtoli` by default) private. Do not move it to a shared or synced folder.
- Remove tokens from logs and screenshots before you share them in an issue.

## Out of scope

These are not treated as vulnerabilities in devtoli:

- Issues that require local access to the same user account, for example reading `~/devtoli`, the control socket or the environment of a running service.
- The behaviour of Claude Code and OpenHands themselves, including what a model decides to do within the permissions it was given. Report those to their own projects.
- Anything an agent does in god mode. God mode removes the checks on purpose.
- Setups that expose port 8080 to a network against the checklist above.

These are in scope, and we want to hear about them:

- a way around the Host check, the Origin check or `DEVTOLI_TOKEN`
- a guarded run that performs a denied action because of how devtoli launches or configures it
- a shipped workflow that acts for someone outside `OWNER`, `MEMBER` and `COLLABORATOR`, or that runs for a fork pull request
- a shipped workflow that runs an agent and can write or names a secret that can, or a publishing step that executes something an agent produced
- a secret that reaches a public repository, a stored run, a log or an API response
- local files or sockets created with wider permissions than stated above
