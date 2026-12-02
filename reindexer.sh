#!/bin/bash
INTERVAL=${REINDEX_INTERVAL:-1800}
PROJECT_ROOT=${PROJECT_ROOT:-/project}
LAST_COMMIT_FILE="/tmp/last_known_commit"

echo "=== Project Memory Auto-Reindexer ==="
echo "Interval: ${INTERVAL}s"
echo "Project: ${PROJECT_ROOT}"
echo ""

echo "[$(date)] Running initial index..."
python /app/scripts/manifest_indexer.py
echo ""

if [ -d "$PROJECT_ROOT/.git" ]; then
    git -C "$PROJECT_ROOT" rev-parse HEAD 2>/dev/null > "$LAST_COMMIT_FILE"
fi

while true; do
    sleep "$INTERVAL"
    SHOULD_REINDEX=false

    if [ -d "$PROJECT_ROOT/.git" ]; then
        CURRENT_COMMIT=$(git -C "$PROJECT_ROOT" rev-parse HEAD 2>/dev/null)
        LAST_COMMIT=$(cat "$LAST_COMMIT_FILE" 2>/dev/null)
        if [ "$CURRENT_COMMIT" != "$LAST_COMMIT" ]; then
            echo "[$(date)] Git change detected: $LAST_COMMIT -> $CURRENT_COMMIT"
            SHOULD_REINDEX=true
            echo "$CURRENT_COMMIT" > "$LAST_COMMIT_FILE"
        fi
    else
        SHOULD_REINDEX=true
    fi

    if [ "$SHOULD_REINDEX" = true ]; then
        echo "[$(date)] Re-indexing project..."
        python /app/scripts/manifest_indexer.py
        echo "[$(date)] Re-index complete."
    else
        echo "[$(date)] No changes detected, skipping."
    fi
done
