#!/bin/sh
# Daily backup of the bot's data (scores, statistics, alerts) and the quiz files, keeping the last 14.
# Add to cron:   0 3 * * *  /opt/openrank/deploy/backup.sh
set -eu
APP="${OPENRANK_DIR:-/opt/openrank}"
DEST="${OPENRANK_BACKUPS:-$HOME/openrank-backups}"
mkdir -p "$DEST"
STAMP=$(date +%Y%m%d-%H%M%S)
cd "$APP"
tar -czf "$DEST/openrank-$STAMP.tar.gz" quizzes scores.json stats.json alerts.json sent.json \
    marathon_state.json schedule.json 2>/dev/null || tar -czf "$DEST/openrank-$STAMP.tar.gz" quizzes scores.json stats.json
ls -1t "$DEST"/openrank-*.tar.gz | tail -n +15 | xargs -r rm --
echo "Backup written to $DEST/openrank-$STAMP.tar.gz"
