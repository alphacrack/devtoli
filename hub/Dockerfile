# The cockpit in one container (single process, DEVTOLI_ROLE=all): FastAPI + headless Claude Code, with node for the claude
# CLI and gh + git for GitHub and worktrees. Build context is the repository root (see docker-compose.yml).
# The image contains the proprietary Claude Code CLI: build it locally, do not publish it.
FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip git curl ca-certificates jq \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update && apt-get install -y --no-install-recommends gh \
 && npm install -g @anthropic-ai/claude-code \
 && rm -rf /var/lib/apt/lists/*
# Same layout as the repository, so the hub finds scripts/ (devtolictl for the assistant) and templates/ next to hub/.
WORKDIR /srv/devtoli
COPY hub/requirements.txt hub/requirements.txt
RUN pip install --no-cache-dir --break-system-packages -r hub/requirements.txt
COPY hub/app hub/app
COPY scripts scripts
COPY templates templates
# Agents run as an ordinary user: Claude Code refuses to skip permission checks as root, and nothing here needs root.
RUN useradd --create-home --uid 10001 devtoli && mkdir -p /srv/data /srv/repos /srv/chat && chown -R devtoli:devtoli /srv/data /srv/repos /srv/chat
USER devtoli
ENV DEVTOLI_ROLE=all DEVTOLI_DATA=/srv/data DEVTOLI_WORKSPACE=/srv/repos DEVTOLI_WORKDIR=/srv/chat
RUN git config --global user.name devtoli-agent && git config --global user.email devtoli-agent@users.noreply.github.com
WORKDIR /srv/devtoli/hub
EXPOSE 8080
# gh reads GH_TOKEN; expose the same PAT under both names so the API, gh and git (via gh's credential helper) share it.
CMD ["sh", "-c", "export GH_TOKEN=${GH_TOKEN:-$GITHUB_TOKEN}; [ -n \"$GH_TOKEN\" ] && gh auth setup-git >/dev/null 2>&1; exec uvicorn app.main:app --host 0.0.0.0 --port 8080 --no-access-log"]
