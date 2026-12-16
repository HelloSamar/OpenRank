#!/bin/sh
# Fetch the newest quiz files and code from GitHub (the bot reads quiz files fresh each time /startOpenRank is used).
# Add to cron:   */10 * * * *  /opt/openrank/deploy/update.sh
# Only fast-forward changes are taken, and the bot's own data files are never overwritten.
set -eu
cd "${OPENRANK_DIR:-/opt/openrank}"
# The bot writes these files on the server; tell git not to treat them as edits to merge around.
git update-index --skip-worktree scores.json stats.json alerts.json sent.json marathon_state.json 2>/dev/null || true
git fetch --quiet origin main
git merge --ff-only --quiet origin/main || echo "Could not fast-forward (local changes?): update skipped."
