#!/bin/bash
# Tell a heartbeat monitor that this replica is keeping up with the primary.
#
# /healthz can't: a replica that lost its primary still has a healthy database, so it
# stays green while its copy goes stale. This runs every 5 minutes from cron ON THE
# REPLICA and requests REPLICA_PING_URL only if all of these hold, so the monitor also
# notices when the replica itself is down:
#   - Postgres is a standby, and connected to the primary
#   - the primary was heard from in the last 2 minutes
#   - nothing that arrived has been waiting to be applied for more than 5 minutes, and
#     applying isn't paused
# It can't see what the primary hasn't sent yet.
#
# Prints nothing when all is well. Otherwise it prints the reason and exits nonzero.
#
# Settings come from $HRSERV_REPLICA_ENV (default ~/.hrserv/replica.env):
#   REPLICA_PING_URL   heartbeat URL (required). It works like a password.
#
# After a promotion, remove its cron line: a primary fails this check on purpose.
# Setup: docs/NEW_NODE_SETUP.md Step 10
set -euo pipefail

ENV_FILE="${HRSERV_REPLICA_ENV:-$HOME/.hrserv/replica.env}"

die() {
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) hrserv-replica: $*"
    exit 1
}

[[ -r "$ENV_FILE" ]] || die "cannot read $ENV_FILE"
# shellcheck disable=SC1090
source "$ENV_FILE"
[[ -n "${REPLICA_PING_URL:-}" ]] || die "REPLICA_PING_URL is not set in $ENV_FILE"

# The Mac host is shared: name HRServ's engine, never the current Docker context.
if [[ "$(uname -s)" == "Darwin" ]]; then
    export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"
fi

container="$(docker ps -q \
    --filter label=com.docker.compose.project=hrserv \
    --filter label=com.docker.compose.service=postgres)" || die "cannot reach Docker"
[[ -n "$container" ]] || die "HRServ's Postgres container is not running"

# Tests shorten these two.
silent_secs="${REPLICA_SILENT_SECS:-120}"
stalled_secs="${REPLICA_STALLED_SECS:-300}"

# After a quiet spell, a change caught between arriving and being applied can look stalled
# for one run. The monitor's grace period covers that.
# The primary sends something at least every 30 seconds, even when nothing changes.
state="$(docker exec "$container" psql -U postgres -d hrserv -At -c "
    SELECT CASE
        WHEN NOT pg_is_in_recovery() THEN 'this node is not a standby'
        WHEN NOT EXISTS (SELECT FROM pg_stat_wal_receiver WHERE status = 'streaming')
            THEN 'not connected to the primary'
        WHEN (SELECT last_msg_receipt_time FROM pg_stat_wal_receiver)
                < clock_timestamp() - interval '$silent_secs seconds'
            THEN 'connected, but the primary has gone silent'
        WHEN pg_is_wal_replay_paused() THEN 'applying changes is paused'
        WHEN pg_last_wal_receive_lsn() > pg_last_wal_replay_lsn()
                AND coalesce(pg_last_xact_replay_timestamp(), '-infinity')
                    < clock_timestamp() - interval '$stalled_secs seconds'
            THEN 'changes arrive but are not being applied'
        ELSE 'ok'
    END")" || die "cannot query Postgres"
[[ "$state" == "ok" ]] || die "$state"

curl -fsS -m 15 --retry 3 -o /dev/null "$REPLICA_PING_URL" || die "the heartbeat request failed"
