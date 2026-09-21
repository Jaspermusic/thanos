#!/usr/bin/env bash
# Restore Thanos's SQLite database from a backup file produced by
# db_backup.sh (or an automatic backup). Use this when moving Thanos to a
# new machine, or rolling back after a bad change.
#
# Usage: ./scripts/db_restore.sh backups/thanos-20260101-020000.db
#
# Thanos is stopped for the duration of the copy so nothing writes to the
# database file mid-restore, then started again automatically.
set -euo pipefail
cd "$(dirname "$0")/.."

BACKUP_FILE="${1:?Usage: $0 <path-to-backup.db>}"
if [ ! -f "$BACKUP_FILE" ]; then
  echo "No such file: $BACKUP_FILE" >&2
  exit 1
fi

DB_FILE="thanos_data/thanos.db"

# Sanity-check the input before anything is stopped or overwritten: every
# SQLite database begins with this 16-byte magic string. Restoring a
# truncated download or the wrong file is otherwise only discovered after
# the live database has already been replaced.
if [ "$(head -c 15 "$BACKUP_FILE" 2>/dev/null || true)" != "SQLite format 3" ]; then
  echo "Refusing to restore: $BACKUP_FILE is not a SQLite database file." >&2
  exit 1
fi

echo "Stopping Thanos..."
./run.sh stop

mkdir -p thanos_data

# Keep the database we are about to replace. If the backup turns out to be
# the wrong one, this is the only way back.
#
# The -wal sidecar must be preserved *with* it. A clean shutdown checkpoints
# the write-ahead log back into the main file, but a crashed or SIGKILLed
# process does not: the most recent committed transactions then live only in
# thanos.db-wal. Copying the .db alone would silently discard them, and the
# `rm -f` further down deletes the original -wal moments later - so the
# "only way back" would be missing exactly the data most likely to matter.
# Restore this set by copying all three files back under their base names.
if [ -f "$DB_FILE" ]; then
  SAFETY="${DB_FILE}.pre-restore-$(date -u +%Y%m%d-%H%M%S)"
  cp "$DB_FILE" "$SAFETY"
  for sidecar in wal shm; do
    if [ -f "${DB_FILE}-${sidecar}" ]; then
      cp "${DB_FILE}-${sidecar}" "${SAFETY}-${sidecar}"
    fi
  done
  echo "Previous database saved as ${SAFETY}"
fi

echo "Restoring ${BACKUP_FILE} -> ${DB_FILE}..."
# Copy to a temporary name first, then rename into place: `mv` within the
# same directory is atomic, so an interrupted restore cannot leave a
# half-written database behind.
cp "$BACKUP_FILE" "${DB_FILE}.incoming"
mv -f "${DB_FILE}.incoming" "$DB_FILE"

# Critical: delete the write-ahead log and shared-memory sidecars belonging
# to the OLD database. SQLite replays a leftover -wal on next open, which
# would write stale pages straight over the file we just restored and
# silently undo the whole operation.
rm -f "${DB_FILE}-wal" "${DB_FILE}-shm"

echo "Starting Thanos..."
./run.sh start

echo "Restore complete. Tail logs with: ./run.sh logs"
