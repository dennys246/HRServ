#!/bin/bash
# Promote this replica to primary. RUN ONLY DURING A REAL FAILOVER, on the replica,
# after fencing the old primary. Read docs/FAILOVER.md first: the databases of two nodes
# accepting writes at once (split-brain) can't be rejoined afterwards.
#
# What it does:
#   1. Checks that this node is a standby and that the old primary has stopped
#      sending to it. Shows the newest submission, so you can see what you'd keep.
#   2. Promotes Postgres and waits until it accepts writes.
#   3. Sets NODE_ROLE=primary in docker/.env, so the role survives reboots and pulls,
#      and recreates the hrserv container.
#   4. Checks that hrserv now reports itself as the primary.
#
# If it fails after step 2, fix the cause and run it again: it picks up at step 3.
#
# The node keeps running from docker-compose.replica.yml afterwards. NEVER switch it
# to docker-compose.primary.yml: that file uses a different data volume, so the
# promoted data would seem to vanish and an old or empty database take its place.
#
# What it does NOT do: fence the old primary, move api.hrfunc.org, move the nightly
# backup, or rebuild the old primary as a replica. See docs/FAILOVER.md.
#
# Usage:
#   ./scripts/promote_replica.sh             # checks only, changes nothing
#   ./scripts/promote_replica.sh --confirm   # promote

set -euo pipefail

CONFIRM=false
for arg in "$@"; do
    case "$arg" in
        --confirm) CONFIRM=true ;;
        --help | -h)
            sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d; s/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown argument: $arg" >&2
            exit 2
            ;;
    esac
done

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) promote: $*"; }
abort() {
    log "ABORT: $*" >&2
    exit 3
}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/docker/.env"
[[ -f "$ENV_FILE" ]] || abort "$ENV_FILE is missing"
# With sudo, docker/.env would end up owned by root and the next boot couldn't read it.
[[ "$(id -u)" != "0" ]] || abort "run this as the user that runs the stack, without sudo"
# Exists from just before the promotion until hrserv is primary, so that a rerun can tell
# "I promoted this" from a stale copy of the database that merely isn't a standby.
STARTED_FILE="$ROOT/docker/.env.promotion-started"
# Compose prefers the shell's value over docker/.env, so a leftover one would win.
unset NODE_ROLE

compose=(docker compose -f "$ROOT/docker/docker-compose.replica.yml")
# macOS/Colima: address HRServ's engine explicitly. The Mac host is shared
# with other projects and its current Docker context — or a DOCKER_HOST left
# in the operator's shell — may point at any of them; promoting "whatever
# postgres that engine has" is not an option. So override unconditionally
# (same socket hrserv-up.sh uses at boot).
if [[ "$(uname -s)" == "Darwin" ]]; then
    export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"
    compose+=(-f "$ROOT/docker/docker-compose.macos.yml")
fi

sql() { "${compose[@]}" exec -T postgres psql -U postgres -d hrserv -v ON_ERROR_STOP=1 -qtAc "$1"; }
app_role() {
    "${compose[@]}" exec -T hrserv python -c \
        'import json, urllib.request as u; print(json.load(u.urlopen("http://127.0.0.1:8000/healthz", timeout=5))["node_role"])' \
        2>/dev/null || true
}

# --- Checks ---------------------------------------------------------------
# Keep each query in a plain assignment: bash ignores a failure inside [[ ]] or an argument.
in_recovery="$(sql 'SELECT pg_is_in_recovery()')" \
    || abort "cannot query Postgres; is the replica's stack running?"
if [[ "$in_recovery" == "t" ]]; then
    log "Postgres is a standby."
    # A crashed primary can look connected for up to a minute (wal_receiver_timeout).
    streams="$(sql "SELECT count(*) FROM pg_stat_wal_receiver WHERE status = 'streaming'")" \
        || abort "cannot check whether the old primary is still sending"
    if [[ "$streams" != "0" ]]; then
        abort "the old primary is still streaming to this node, so it is not fenced.
Stop it first (docs/FAILOVER.md, Step 1). If it has just crashed, wait a minute and retry."
    fi
    log "Nothing is streaming to this node."
    last_change="$(sql "SELECT coalesce(pg_last_xact_replay_timestamp()::text, 'none since this standby started')")" \
        || abort "cannot read the time of the last change"
    log "Last change received: $last_change"
elif [[ "$(app_role)" == "primary" ]]; then
    abort "this node is already the primary."
elif [[ "$in_recovery" != "f" || ! -f "$STARTED_FILE" ]]; then
    # An empty database, an original primary, or a copy that lost its standby.signal.
    abort "Postgres here is not a standby, and this script did not promote it. This is not a replica."
else
    log "Postgres was already promoted; hrserv was not. Continuing from there."
fi
newest="$(sql "SELECT coalesce((SELECT 'id ' || id || ', ' || uploaded_at FROM hrf_submissions ORDER BY id DESC LIMIT 1), 'none')")" \
    || abort "cannot read the submissions"
log "Newest submission: $newest"

if ! $CONFIRM; then
    log "Checks passed. Nothing was changed."
    log "Before --confirm: the old primary's stack must be down and unable to restart (docs/FAILOVER.md, Step 1)."
    exit 0
fi

# --- Promotion ------------------------------------------------------------
if [[ "$in_recovery" == "t" ]]; then
    log "Promoting Postgres"
    touch "$STARTED_FILE"
    [[ "$(sql 'SELECT pg_promote(true, 60)')" == "t" ]] \
        || abort "Postgres did not finish promoting within 60 seconds. Check its log, then run this again."
fi

log "Setting NODE_ROLE=primary in $ENV_FILE"
tmp="$(mktemp "$ENV_FILE.XXXXXX")" # created with mode 600
trap 'rm -f "$tmp"' EXIT
{
    awk '!/^[[:space:]]*(export[[:space:]]+)?NODE_ROLE[[:space:]]*=/' "$ENV_FILE"
    echo "NODE_ROLE=primary"
} > "$tmp"
mv "$tmp" "$ENV_FILE"

log "Recreating hrserv"
"${compose[@]}" up -d --no-deps hrserv

deadline=$((SECONDS + ${ROLE_WAIT_SECS:-60}))
until [[ "$(app_role)" == "primary" ]]; do
    if (( SECONDS >= deadline )); then
        abort "Postgres is promoted, but hrserv does not report itself as primary.
Check its log ('logs hrserv'), then run this again."
    fi
    sleep 1
done
rm -f "$STARTED_FILE"

log "This node is now the primary. Still to do, in order (docs/FAILOVER.md):"
cat <<'NEXT'
  1. Point api.hrfunc.org at this node's tunnel, path ^/(healthz|upload_json)$ (Step 3).
  2. Send a test upload through hrfunc.org (Step 4).
  3. Check that this node boots from docker-compose.replica.yml (Step 5).
     It now does so AS THE PRIMARY. Do not switch it to docker-compose.primary.yml.
  4. Start the nightly backup here, and retire it on the old primary (Step 6).
  5. Rebuild the old primary as a replica of this node (Step 7).
NEXT
