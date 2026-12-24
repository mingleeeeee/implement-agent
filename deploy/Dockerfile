# Image for the implement agent (scripts/implement.ps1). Every phase runs in its own container from this image
# with only the secrets it needs. It runs as the non-root user `agent` so Claude Code can run its tools there.
FROM node:20-bookworm-slim AS node

FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl gnupg build-essential jq \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update && apt-get install -y --no-install-recommends gh \
 && apt-get purge -y gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* \
 && npm install -g @anthropic-ai/claude-code@2.1.335 \
 && git config --system safe.directory '*' \
 && git config --system core.autocrlf false \
 && useradd -m -u 1000 agent \
 && mkdir -p /work/ws /work/run && chown -R agent:agent /work
# Chromium for the tests that open a real browser (the PDF page count and the screens). The version of Playwright decides
# the browser build: keep it at the version the target repository's install picks.
RUN pip install --no-cache-dir playwright==1.66.0 && playwright install-deps chromium && rm -rf /var/lib/apt/lists/* \
 && su agent -c "playwright install chromium"
# The target repository's packages, ready in the image: a run's venv sees them (--system-site-packages), so its install
# takes seconds and not up to 23 minutes of downloads. A package the target adds later is still installed by the run.
COPY deploy/target-requirements.txt /tmp/target-requirements.txt
RUN pip install --no-cache-dir -r /tmp/target-requirements.txt
ENV DISABLE_AUTOUPDATER=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY agent/ agent/
COPY prompts/ prompts/
COPY config.json ./
USER agent
# /work/ws: a Docker volume per run (the clone and its venv); /work/run: this run's folder on the PC
ENTRYPOINT ["python", "-m", "agent.main"]
