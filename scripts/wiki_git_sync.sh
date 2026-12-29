#!/usr/bin/env bash
set -euo pipefail

# Auto-sync knowledge-wiki with Synology NAS bare repo (origin/main)
# Safe for both macOS (LaunchAgent WatchPaths + StartInterval) and Linux (systemd .path + .timer).

WIKI_DIR="${WIKI_DIR:-$HOME/knowledge-wiki}"
RAG_SCRIPT="${RAG_SCRIPT:-$HOME/gitrepos/paperstreet-ai/scripts/wiki_rag.py}"
LOCK_DIR="/tmp/knowledge-wiki-sync.lock"
HOST_SHORT="$(hostname -s 2>/dev/null || hostname)"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=5"

if [[ ! -d "$WIKI_DIR/.git" ]]; then
  exit 0
fi

# Atomic lock with stale-lock recovery (>10 min)
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  if [[ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +10 2>/dev/null)" ]]; then
    rmdir "$LOCK_DIR" 2>/dev/null || true
    mkdir "$LOCK_DIR" 2>/dev/null || exit 0
  else
    exit 0
  fi
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

cd "$WIKI_DIR"

# Ensure local git identity exists
if ! git config user.email >/dev/null 2>&1; then
  git config user.name "${GIT_USER_NAME:-PaperStreetAI Bot} ($HOST_SHORT)"
  git config user.email "${GIT_USER_EMAIL:-paperstreet@${HOST_SHORT}.local}"
fi

LOCAL_CHANGED=0
if [[ -n "$(git status --porcelain)" ]]; then
  git add -A
  if ! git diff --cached --quiet; then
    git commit -m "chore(wiki): auto-sync from ${HOST_SHORT} ($(date '+%Y-%m-%d %H:%M'))" >/dev/null
    LOCAL_CHANGED=1
  fi
fi

# Fetch remote (silently skip if NAS unreachable, e.g. Mac away from LAN/VPN)
if ! git fetch -q origin main 2>/dev/null; then
  exit 0
fi

LOCAL_HEAD="$(git rev-parse HEAD)"
REMOTE_HEAD="$(git rev-parse origin/main)"
PULLED=0

if [[ "$LOCAL_HEAD" != "$REMOTE_HEAD" ]]; then
  BASE="$(git merge-base HEAD origin/main)"
  if [[ "$LOCAL_HEAD" == "$BASE" ]]; then
    git pull -q --ff-only origin main
    PULLED=1
  elif [[ "$REMOTE_HEAD" != "$BASE" ]]; then
    # Diverged: merge preferring remote on conflict so automation never stalls
    git pull -q --no-rebase --no-edit -X theirs origin main || {
      git merge --abort 2>/dev/null || true
      exit 1
    }
    PULLED=1
  fi

  # Push if ahead of origin/main
  if [[ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]]; then
    git push -q origin main 2>/dev/null || true
  fi
fi

# Refresh local RAG whenever changes were pulled or committed
if [[ "$PULLED" -eq 1 || "$LOCAL_CHANGED" -eq 1 ]] && [[ -f "$RAG_SCRIPT" ]]; then
  python3 "$RAG_SCRIPT" --index >/dev/null || echo "[wiki_git_sync] Warning: wiki_rag.py --index failed" >&2
fi
