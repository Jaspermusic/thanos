#!/usr/bin/env bash
# Snapshot Thanos's SQLite database to backups/, using a consistent
# VACUUM INTO copy (safe even while the app is running). Run this any time
# before a risky change, or just to grab a copy before moving the app to
# another machine.
#
# Usage: ./scripts/db_backup.sh
# Output: backups/thanos-<timestamp>.db
set -euo pipefail
cd "$(dirname "$0")/.."

DB_FILE="thanos_data/thanos.db"
if [ ! -f "$DB_FILE" ]; then
  echo "No database found at ${DB_FILE}" >&2
  exit 1
fi

mkdir -p backups
STAMP="$(date -u +%Y%m%d-%H%M%S)"
OUT="backups/thanos-${STAMP}.db"

echo "Snapshotting live database..."
# Paths are passed as arguments, never interpolated into the Python source:
# a directory name containing a quote would otherwise break this script (or
# worse, inject code into it).
python3 - "$DB_FILE" "$OUT" <<'PYEOF'
import os
import sqlite3
import sys

src, dest = sys.argv[1], sys.argv[2]
if not os.path.isfile(src) or os.path.getsize(src) == 0:
    sys.exit(f"live database {src} is missing or empty; refusing to write an empty snapshot")

con = sqlite3.connect(src)
try:
    con.execute("PRAGMA busy_timeout=30000")
    if sqlite3.sqlite_version_info >= (3, 27, 0):
        con.execute("VACUUM INTO ?", (dest,))
    else:
        # VACUUM INTO arrived in SQLite 3.27 (2019); older enterprise hosts
        # reject it as a *syntax* error. The online backup API is available
        # everywhere and gives the same live-safe, self-contained copy.
        print(f"(SQLite {sqlite3.sqlite_version} predates VACUUM INTO - using the online backup API)")
        partial = dest + ".partial"
        try:
            target = sqlite3.connect(partial)
            try:
                con.backup(target)
            finally:
                target.close()
            os.replace(partial, dest)
        except BaseException:
            if os.path.exists(partial):
                os.unlink(partial)
            raise
finally:
    con.close()
PYEOF

echo "Backup written to ${OUT}"
echo "(Thanos also takes an automatic daily backup - see README)"
