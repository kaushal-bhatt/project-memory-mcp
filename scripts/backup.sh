#!/bin/bash
# Back up this project's memory data (index + saved solutions).
# Usage: PROJECT_ROOT=/path/to/project ./backup.sh   (defaults to the current directory)
set -euo pipefail

PROJECT_ROOT="${PROJECT_ROOT:-$(pwd)}"
DATA_DIR="${MEMORY_DATA_DIR:-$PROJECT_ROOT/.project-memory/data}"
BACKUP_DIR="${BACKUP_DIR:-$PROJECT_ROOT/.project-memory/backups}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)

mkdir -p "$BACKUP_DIR"
tar czf "$BACKUP_DIR/memory-backup-$TIMESTAMP.tar.gz" -C "$DATA_DIR" .
echo "Backup saved to $BACKUP_DIR/memory-backup-$TIMESTAMP.tar.gz"
