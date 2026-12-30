#!/bin/bash
# Runs on a backup PEER, from cron: file away the primary's dumps and prune old ones.
#
#   backup_archive.sh DIR     DIR/incoming -> DIR/nightly
#
# The primary's key can write to DIR/incoming and nowhere else. Moving each dump to
# DIR/nightly puts it out of reach, so someone who takes over the primary can't
# overwrite the backup history. Setup: docs/BACKUP_RESTORE.md
set -euo pipefail

ROOT="${1:?usage: backup_archive.sh DIR}"
SETTLE_MINUTES="${SETTLE_MINUTES:-60}" # the primary may still be verifying newer files
KEEP_DAYS="${KEEP_DAYS:-365}"
KEEP_NEWEST="${KEEP_NEWEST:-30}" # kept whatever their age, in case backups stopped

cd "$ROOT/incoming"
settled="-cmin +$SETTLE_MINUTES"
[[ "$SETTLE_MINUTES" != "0" ]] || settled=""
# ctime, unlike mtime, can't be set by the sender. An existing file is never replaced.
# shellcheck disable=SC2086
find . -maxdepth 1 -type f -name 'hrserv-*.dump.age' $settled | while IFS= read -r file; do
    name="${file#./}"
    if [[ "$name" == *[!A-Za-z0-9._-]* || -e "$ROOT/nightly/$name" ]]; then
        echo "backup_archive: leaving $name in incoming (odd name, or already archived)" >&2
        continue
    fi
    touch "$name" # age counts from arrival here, not from the sender's timestamp
    mv "$name" "$ROOT/nightly/$name"
done

cd "$ROOT/nightly"
# Names contain no spaces or newlines (checked above), so parsing ls is safe.
# shellcheck disable=SC2012
ls -1t | tail -n "+$((KEEP_NEWEST + 1))" | while IFS= read -r name; do
    find "./$name" -maxdepth 0 -type f -name 'hrserv-*.dump.age' -mtime "+$KEEP_DAYS" -delete
done
