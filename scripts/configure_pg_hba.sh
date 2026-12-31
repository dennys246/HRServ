#!/usr/bin/env bash
# Set who may replicate from this node.
#
# The rule is one line in docker/postgres/node/pg_hba.conf, which git ignores and the
# tracked docker/postgres/pg_hba.conf includes. It holds a real address on some nodes, and
# this repo is public: that is why it is not tracked. Being ignored, no pull, checkout,
# reset or ordinary stash can change it; `git clean -x` and `git stash -a` still remove it.
# Without the file Postgres refuses to start, so a node nobody configured fails loudly.
#
# Usage (run from anywhere, on each node):
#     ./scripts/configure_pg_hba.sh 100.64.1.42       # Linux primary: the peer's tailnet IP
#     ./scripts/configure_pg_hba.sh --docker-range    # macOS primary
#     ./scripts/configure_pg_hba.sh 127.0.0.1         # no replica: nobody
#     ./scripts/configure_pg_hba.sh --print           # show this node's rule
#     ./scripts/configure_pg_hba.sh --check           # exit 0 only if the rule is well formed
#
# On a Mac, `tailscale serve` and Colima pass the peer's connection on, and Postgres sees
# Docker's gateway address in its place. --docker-range allows Docker's 172.16.0.0/12, so
# Postgres can't tell who is connecting. Any tailnet device, any process on the Mac and
# possibly a co-tenant's container can then try to log in as replicator, which can copy the
# whole database: the password is what stops them. Never use it on Linux.
#
# 127.0.0.1 matches no real peer: use it on a replica, and on a primary with no replica.
#
# After a change, tell the running Postgres to read it (no restart needed):
#     docker compose -f docker/docker-compose.<role>.yml exec -T postgres \
#         psql -U postgres -d hrserv -c 'SELECT pg_reload_conf()'
# and check it took: docs/OPERATIONS.md §"Check a node's replication rule".

set -euo pipefail

usage() {
    cat >&2 <<'USAGE'
Usage: scripts/configure_pg_hba.sh <PEER_TAILSCALE_IP> | --docker-range | --print | --check

Writes this node's replication rule to docker/postgres/node/pg_hba.conf, which
git ignores. The peer is the OTHER node in the primary/replica pair. On a macOS
primary, pass --docker-range instead. On a node nobody replicates from, pass
127.0.0.1. --print shows the current rule; --check verifies it.
USAGE
    exit 2
}

[ "$#" -eq 1 ] || usage

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NODE_DIR="$REPO_ROOT/docker/postgres/node"
NODE_FILE="$NODE_DIR/pg_hba.conf"

# Exactly what this script writes, and nothing else: an extra line in this file would be a
# rule nobody reviewed, and git would not show it.
RULE_RE='^host    replication     replicator     (([0-9]{1,3}\.){3}[0-9]{1,3}/32|172\.16\.0\.0/12)  scram-sha-256$'

check() {
    if [ ! -f "$NODE_FILE" ] || [ ! -r "$NODE_FILE" ]; then
        echo "ERROR: cannot read $NODE_FILE, this node's replication rule." >&2
        echo "       Write it with: scripts/configure_pg_hba.sh <peer-ip> | --docker-range | 127.0.0.1" >&2
        return 1
    fi
    # Count lines with awk, so a last line without a newline still counts.
    if [ "$(awk 'END { print NR }' "$NODE_FILE")" != 1 ] || ! grep -qE "$RULE_RE" "$NODE_FILE"; then
        echo "ERROR: $NODE_FILE must hold exactly one line, as this script writes it." >&2
        echo "       Write it again with: scripts/configure_pg_hba.sh <peer-ip> | --docker-range | 127.0.0.1" >&2
        return 1
    fi
}

case "$1" in
    --check)
        check
        exit 0
        ;;
    --print)
        check
        cat "$NODE_FILE"
        exit 0
        ;;
    --docker-range)
        ADDRESS="172.16.0.0/12"
        ;;
    *)
        PEER_IP="$1"
        # Validate it looks like an IPv4 address. Tailscale CGNAT is always 100.64/10.
        if ! [[ "$PEER_IP" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
            echo "ERROR: '$PEER_IP' does not look like an IPv4 address." >&2
            exit 3
        fi
        if ! [[ "$PEER_IP" =~ ^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\. ]]; then
            echo "WARNING: '$PEER_IP' is outside the Tailscale CGNAT range 100.64.0.0/10." >&2
            echo "         Continuing — confirm this is intentional before deploying." >&2
        fi
        ADDRESS="$PEER_IP/32"
        ;;
esac

# Write beside the target and rename, so a reader never sees half a file. The file must be
# readable by the postgres user inside the container, which is not this user: mktemp alone
# would leave it 0600.
mkdir -p "$NODE_DIR"
chmod 755 "$NODE_DIR"
tmp="$(mktemp "$NODE_DIR/.pg_hba.conf.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
printf 'host    replication     replicator     %s  scram-sha-256\n' "$ADDRESS" > "$tmp"
chmod 644 "$tmp"
mv -f "$tmp" "$NODE_FILE"
trap - EXIT
check

echo "This node's replication rule, in $NODE_FILE:"
echo "  $(cat "$NODE_FILE")"
echo "Now tell Postgres to read it: SELECT pg_reload_conf() (docs/OPERATIONS.md)."
