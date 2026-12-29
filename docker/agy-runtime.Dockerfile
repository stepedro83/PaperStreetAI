# Unified runtime image for Antigravity (agy) Cron, Telegram Bridge, and Event Watcher
FROM debian:bookworm-slim

ARG TARGETARCH
ARG SUPERCRONIC_VERSION=v0.2.33

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    ffmpeg \
    gettext-base \
    git \
    openssh-client \
    poppler-utils \
    python3 \
    python3-venv \
    rsync \
    sqlite3 \
    tesseract-ocr \
    tesseract-ocr-ita \
    tesseract-ocr-eng \
    tesseract-ocr-deu \
    tesseract-ocr-fra \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 22 LTS (required by chrome-devtools-mcp) and pre-install chrome-devtools-mcp
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npm install -g chrome-devtools-mcp@latest

# Install uv / uvx for Python MCP servers (google-workspace, whatsapp-mcp)
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

# Install local PaperStreetAI core library & CLIs (zero external deps)
COPY pyproject.toml /tmp/paperstreet-pkg/pyproject.toml
COPY paperstreet/ /tmp/paperstreet-pkg/paperstreet/
RUN uv pip install --system --break-system-packages --no-deps /tmp/paperstreet-pkg \
    && rm -rf /tmp/paperstreet-pkg

# Install supercronic for clean container-native cron scheduling (logs to stdout)
RUN ARCH="${TARGETARCH:-amd64}" \
    && curl -fsSL "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${ARCH}" \
       -o /usr/local/bin/supercronic \
    && chmod +x /usr/local/bin/supercronic

# Create non-root user (configurable PUID/PGID for NAS compatibility)
ARG PUID=1000
ARG PGID=1000
RUN (getent group "${PGID}" >/dev/null || groupadd -g "${PGID}" agy) \
    && useradd -m -u "${PUID}" -g "${PGID}" -s /bin/bash agy \
    && mkdir -p /home/agy/.local/bin /home/agy/.agents/skills \
                /home/agy/.gemini /home/agy/.google_workspace_mcp \
                /home/agy/.config/agy-telegram /home/agy/.config/agy-watcher \
                /home/agy/knowledge-wiki /home/agy/whatsapp-store \
                /home/agy/tg-user-store /home/agy/state-logs \
    && chown -R "${PUID}:${PGID}" /home/agy

COPY docker/entrypoint.sh /usr/local/bin/agy-entrypoint.sh
RUN chmod +x /usr/local/bin/agy-entrypoint.sh

USER agy
WORKDIR /home/agy

# Install official Antigravity CLI (`agy`) into /home/agy/.local/bin/agy
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash

# Copy homelab scripts, config templates, and read-only whatsapp-mcp-server
COPY --chown=agy:agy telegram-bridge/ /home/agy/agy-homelab/telegram-bridge/
COPY --chown=agy:agy event-watcher/ /home/agy/agy-homelab/event-watcher/
COPY --chown=agy:agy dashboard/ /home/agy/agy-homelab/dashboard/
COPY --chown=agy:agy scripts/ /home/agy/agy-homelab/scripts/
COPY --chown=agy:agy config/ /home/agy/agy-homelab/config/
COPY --chown=agy:agy docker/crontab /home/agy/agy-homelab/docker/crontab
COPY --chown=agy:agy whatsapp-mcp/whatsapp-mcp-server/ /home/agy/agy-homelab/whatsapp-mcp/whatsapp-mcp-server/

# Pre-sync whatsapp-mcp-server Python virtualenv
RUN chmod +x /home/agy/agy-homelab/scripts/*.sh /home/agy/agy-homelab/scripts/*.py \
             /home/agy/agy-homelab/telegram-bridge/*.py /home/agy/agy-homelab/event-watcher/*.py \
    && cd /home/agy/agy-homelab/whatsapp-mcp/whatsapp-mcp-server && uv sync

ENV HOME=/home/agy \
    TZ=UTC \
    PATH="/home/agy/.local/bin:/usr/local/bin:/usr/bin:/bin" \
    HOMELAB_DIR=/home/agy/agy-homelab \
    WIKI_DIR=/home/agy/knowledge-wiki \
    WA_DB_PATH=/home/agy/whatsapp-store/messages.db \
    TELEGRAM_CONFIG_DIR=/home/agy/.config/agy-telegram \
    WATCHER_CONFIG_DIR=/home/agy/.config/agy-watcher \
    NOTIFY_SCRIPT=/home/agy/agy-homelab/telegram-bridge/notify.py

ENTRYPOINT ["/usr/local/bin/agy-entrypoint.sh"]
CMD ["supercronic", "/home/agy/agy-homelab/docker/crontab"]
