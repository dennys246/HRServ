#!/bin/bash
# hrserv-up.sh — wait for dockerd (inside the Colima VM), then bring the
# HRServ stack up clean. macOS equivalent of deploy/hrserv.service.
#
# Same boot semantics as the Linux unit: every boot is a manual
# `dc down && dc up -d`, so compose's depends_on/service_healthy ordering is
# honored (it is IGNORED by `restart: unless-stopped` recovery — the exact
# race documented in deploy/hrserv.service).
#
# launchd has no cross-daemon ordering, so this script self-orders by
# polling `docker info` until the Colima VM has booted dockerd. Colima VM
# boot is 30–90s on a Mac Mini; the 300s bound mirrors the Linux unit's
# TimeoutStartSec=300 — bounded, visible failure over infinite hang.
#
# ROLE SELECTION: this node's compose file, and with it the data volume, is
# named in ~/.hrserv/node.env, outside the repository:
#
#     COMPOSE_ROLE_FILE=docker-compose.primary.yml
#
# There is no default. Without that file, or with anything but one of the two
# role files in it, this script stops before it touches Docker: starting the
# other role's file would bring the node up healthy on another, old or empty,
# database. Being outside the working tree, the setting survives every pull,
# checkout and reset, as long as the checkout is not moved back to a commit
# from before this file was read: that older script ignores it. It is the
# launchd counterpart of the systemd drop-in described in deploy/hrserv.service.
#
# It does NOT change when a replica is promoted: a promoted replica stays on
# docker-compose.replica.yml (docs/FAILOVER.md §"The one rule").
#
# `hrserv-up.sh --print-role` prints the compose file this node would boot
# from and changes nothing.
#
# It also stops before it touches Docker when this node's replication rule,
# docker/postgres/node/pg_hba.conf, is missing or malformed
# (scripts/configure_pg_hba.sh --check). That reports the file; the containers
# Docker restarted on its own keep running with whatever it holds.
#
# Invoked by com.hrfunc.hrserv.plist. Without --print-role it restarts the
# stack, so it is not for interactive use.
set -euo pipefail

DOCKER_BIN="${DOCKER_BIN:-/opt/homebrew/bin/docker}"
HRSERV_DIR="${HRSERV_DIR:-/opt/hrserv}"
DOCKER_WAIT_SECS="${DOCKER_WAIT_SECS:-300}"
NODE_ENV="${HRSERV_NODE_ENV:-$HOME/.hrserv/node.env}"

# Colima's docker socket lives under the operator's HOME (set by the plist).
export DOCKER_HOST="${DOCKER_HOST:-unix://$HOME/.colima/default/docker.sock}"

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S%z') hrserv-up: $*"; }

die() {
    log "ERROR: $*" >&2
    exit 1
}

# The file is read, not sourced: it decides which database starts, so only one
# plain setting is accepted from it.
read_role() {
    local role
    [[ -r "$NODE_ENV" ]] || die "cannot read $NODE_ENV, which names this node's compose file." \
        "Create it with one line, COMPOSE_ROLE_FILE=docker-compose.primary.yml on a node set up" \
        "as a primary or COMPOSE_ROLE_FILE=docker-compose.replica.yml on any other. The stack was not touched."
    local want="$NODE_ENV must have exactly one line COMPOSE_ROLE_FILE=docker-compose.primary.yml or COMPOSE_ROLE_FILE=docker-compose.replica.yml"
    [[ "$(grep -c '^COMPOSE_ROLE_FILE=' "$NODE_ENV")" == 1 ]] \
        || die "$want. The stack was not touched."
    role="$(sed -n -e 's/^COMPOSE_ROLE_FILE=//p' "$NODE_ENV")"
    case "$role" in
        \"*\") role="${role#\"}"; role="${role%\"}" ;;
        \'*\') role="${role#\'}"; role="${role%\'}" ;;
    esac
    case "$role" in
        docker-compose.primary.yml|docker-compose.replica.yml) ;;
        *) die "$want, but it says $(printf '%q' "$role"). The stack was not touched." ;;
    esac
    COMPOSE_ROLE_FILE="$role"
}

read_role
if [[ $# -eq 1 && "$1" == "--print-role" ]]; then
    echo "$COMPOSE_ROLE_FILE"
    exit 0
fi
[[ $# -eq 0 ]] || die "unknown argument: $1"

# Who may replicate from this node is one line in a file git ignores, and Postgres starts
# happily on an empty one, or on one with an extra rule. This reports such a file; it does
# not keep it from loading. Docker's restart policy has already started the containers, and
# they stay as they are: launchd runs this again every 30 seconds until the file is sound,
# and then restarts the stack once.
"$HRSERV_DIR/scripts/configure_pg_hba.sh" --check \
    || die "this node's replication rule is missing or malformed. The stack was left as Docker started it."

compose() {
    "$DOCKER_BIN" compose \
        -f "$HRSERV_DIR/docker/$COMPOSE_ROLE_FILE" \
        -f "$HRSERV_DIR/docker/docker-compose.macos.yml" \
        "$@"
}

log "waiting up to ${DOCKER_WAIT_SECS}s for dockerd at $DOCKER_HOST (role file: $COMPOSE_ROLE_FILE)"
deadline=$((SECONDS + DOCKER_WAIT_SECS))
until "$DOCKER_BIN" info >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
        log "ERROR: dockerd not reachable after ${DOCKER_WAIT_SECS}s — is the VM up? (colima list; launchd can say running when it is not, see deploy/launchd/README.md, Restart the Colima VM)"
        exit 1
    fi
    sleep 5
done

# Clean down BEFORE up — belt-and-suspenders against `restart:
# unless-stopped` having raced containers up over a half-ready VM. No -v:
# the named Postgres volume must survive.
log "dockerd ready; compose down (clean slate)"
compose down --remove-orphans
log "compose up -d"
compose up -d
log "stack is up:"
compose ps
