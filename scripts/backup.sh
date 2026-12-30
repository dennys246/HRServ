#!/bin/bash
# HRServ nightly backup: one encrypted dump, kept here and on every peer.
#
#   pg_dump (inside the Postgres container) | age  ->  $LOCAL_DIR/hrserv-<ts>.dump.age
#   rsync to each destination in BACKUP_PEERS, then compare checksums there
#
# The dump is encrypted as it streams, so plaintext never reaches the disk. This
# node needs only the age PUBLIC key: it can't read its own backups back. Every
# peer is attempted even if an earlier one fails, and any failure exits nonzero.
#
# Runs on the PRIMARY only: from launchd on macOS (com.hrfunc.backup.plist), cron
# on Linux. Must stay compatible with bash 3.2 and macOS's openrsync.
#
# Settings come from $HRSERV_BACKUP_ENV (default ~/.hrserv/backup.env):
#   AGE_RECIPIENTS    age public keys, separated by spaces or commas (required)
#   BACKUP_PEERS      rsync destinations separated by spaces, each ending in "/",
#                     e.g. "backup-a:/ backup-b:/" (required)
#   BACKUP_SSH_KEY    private key for reaching the peers (optional)
#   BACKUP_PING_URL   heartbeat URL, requested only after a full success (optional,
#                     but without it nobody hears about a missed backup)
#   LOCAL_DIR         default ~/.hrserv/backups/nightly
#   LOCAL_KEEP_DAYS   default 30; peers prune their own copies
#
# Setup, restore and drill: docs/BACKUP_RESTORE.md
set -euo pipefail
umask 077

ENV_FILE="${HRSERV_BACKUP_ENV:-$HOME/.hrserv/backup.env}"

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) hrserv-backup: $*"; }
die() {
    log "ERROR: $*"
    exit 1
}

[[ -r "$ENV_FILE" ]] || die "cannot read $ENV_FILE"
# shellcheck disable=SC1090
source "$ENV_FILE"
[[ -n "${AGE_RECIPIENTS:-}" ]] || die "AGE_RECIPIENTS is not set in $ENV_FILE"
[[ -n "${BACKUP_PEERS:-}" ]] || die "BACKUP_PEERS is not set in $ENV_FILE"
LOCAL_DIR="${LOCAL_DIR:-$HOME/.hrserv/backups/nightly}"
LOCAL_KEEP_DAYS="${LOCAL_KEEP_DAYS:-30}"

# The Mac host is shared: name HRServ's engine, never the current Docker context.
if [[ "$(uname -s)" == "Darwin" ]]; then
    export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"
fi

recipients=()
for key in ${AGE_RECIPIENTS//,/ }; do
    recipients+=(-r "$key")
done

ssh_cmd="ssh -o BatchMode=yes -o ConnectTimeout=20"
if [[ -n "${BACKUP_SSH_KEY:-}" ]]; then
    ssh_cmd="$ssh_cmd -o IdentitiesOnly=yes -i $BACKUP_SSH_KEY"
fi

container="$(docker ps -q \
    --filter label=com.docker.compose.project=hrserv \
    --filter label=com.docker.compose.service=postgres)"
[[ -n "$container" ]] || die "HRServ's Postgres container is not running"

mkdir -p "$LOCAL_DIR"
name="hrserv-$(date -u +%Y%m%dT%H%M%SZ).dump.age"
partial="$LOCAL_DIR/.$name.partial"
trap 'rm -f "$partial"' EXIT

rows="$(docker exec "$container" psql -U postgres -d hrserv -At \
    -c 'SELECT count(*) FROM hrf_submissions')"
# Keep owners and grants: a real restore needs them, a drill can skip them.
docker exec "$container" pg_dump -U postgres -d hrserv --format=custom \
    | age "${recipients[@]}" > "$partial"
mv "$partial" "$LOCAL_DIR/$name"
log "wrote $name ($rows submissions when it started)"

failed=0
for peer in $BACKUP_PEERS; do
    # --itemize-changes prints a line for anything missing or different, so an
    # empty dry run means the peer's copy has the same checksum. Unlike running
    # sha256sum there, this works with a key restricted to write-only rrsync.
    if rsync -a --timeout=120 -e "$ssh_cmd" "$LOCAL_DIR/$name" "$peer" \
        && diff="$(rsync -a --timeout=120 --checksum --dry-run --itemize-changes \
            -e "$ssh_cmd" "$LOCAL_DIR/$name" "$peer")" \
        && [[ -z "$diff" ]]; then
        log "copied to $peer and verified"
    else
        log "ERROR: no verified copy on $peer"
        failed=1
    fi
done

find "$LOCAL_DIR" -type f -name 'hrserv-*.dump.age' -mtime "+$LOCAL_KEEP_DAYS" -delete

[[ $failed -eq 0 ]] || die "backup incomplete: at least one peer has no verified copy"

if [[ -n "${BACKUP_PING_URL:-}" ]]; then
    curl -fsS -m 15 --retry 3 -o /dev/null "$BACKUP_PING_URL" \
        || log "WARNING: heartbeat failed; expect an alert although this backup is good"
else
    log "WARNING: BACKUP_PING_URL is not set, so a missed backup alerts nobody"
fi
log "backup complete"
