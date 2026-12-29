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
RUN (getent group "${PGID}" >/dev/null || groupadd -g "${PGID}" paperstreet) \
    && useradd -m -u "${PUID}" -g "${PGID}" -s /bin/bash paperstreet \
    && mkdir -p /home/paperstreet/.local/bin /home/paperstreet/.agents/skills \
                /home/paperstreet/.gemini /home/paperstreet/.google_workspace_mcp \
                /home/paperstreet/.config/paperstreet-telegram /home/paperstreet/.config/paperstreet-watcher \
                /home/paperstreet/knowledge-wiki /home/paperstreet/whatsapp-store \
                /home/paperstreet/tg-user-store /home/paperstreet/state-logs \
    && chown -R "${PUID}:${PGID}" /home/paperstreet

COPY docker/entrypoint.sh /usr/local/bin/paperstreet-entrypoint.sh
RUN chmod +x /usr/local/bin/paperstreet-entrypoint.sh

USER paperstreet
WORKDIR /home/paperstreet

# Install official Antigravity CLI (`agy`) into /home/paperstreet/.local/bin/agy
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash

# Copy homelab scripts, config templates, and read-only whatsapp-mcp-server
COPY --chown=paperstreet:paperstreet telegram-bridge/ /home/paperstreet/app/telegram-bridge/
COPY --chown=paperstreet:paperstreet event-watcher/ /home/paperstreet/app/event-watcher/
COPY --chown=paperstreet:paperstreet dashboard/ /home/paperstreet/app/dashboard/
COPY --chown=paperstreet:paperstreet scripts/ /home/paperstreet/app/scripts/
COPY --chown=paperstreet:paperstreet config/ /home/paperstreet/app/config/
COPY --chown=paperstreet:paperstreet docker/crontab /home/paperstreet/app/docker/crontab
COPY --chown=paperstreet:paperstreet whatsapp-mcp/whatsapp-mcp-server/ /home/paperstreet/app/whatsapp-mcp/whatsapp-mcp-server/

# Pre-sync whatsapp-mcp-server Python virtualenv
RUN chmod +x /home/paperstreet/app/scripts/*.sh /home/paperstreet/app/scripts/*.py \
             /home/paperstreet/app/telegram-bridge/*.py /home/paperstreet/app/event-watcher/*.py \
    && cd /home/paperstreet/app/whatsapp-mcp/whatsapp-mcp-server && uv sync

ENV HOME=/home/paperstreet \
    TZ=UTC \
    PATH="/home/paperstreet/.local/bin:/usr/local/bin:/usr/bin:/bin" \
    HOMELAB_DIR=/home/paperstreet/app \
    WIKI_DIR=/home/paperstreet/knowledge-wiki \
    WA_DB_PATH=/home/paperstreet/whatsapp-store/messages.db \
    TELEGRAM_CONFIG_DIR=/home/paperstreet/.config/paperstreet-telegram \
    WATCHER_CONFIG_DIR=/home/paperstreet/.config/paperstreet-watcher \
    NOTIFY_SCRIPT=/home/paperstreet/app/telegram-bridge/notify.py

ENTRYPOINT ["/usr/local/bin/paperstreet-entrypoint.sh"]
CMD ["supercronic", "/home/paperstreet/app/docker/crontab"]
