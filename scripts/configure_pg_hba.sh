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
#     ./scripts/configure_pg_hba.sh --check           # exit 0 only if the rule is sound and in use
#
# On a Mac, `tailscale serve` and Colima pass the peer's connection on, and Postgres sees
# Docker's gateway address in its place. --docker-range allows Docker's 172.16.0.0/12, so
# Postgres can't tell who is connecting. Any tailnet device, any process on the Mac and
# possibly a co-tenant's container can then try to log in as replicator, which can copy the
# whole database: the password is what stops them. Never use it on Linux.
#
# 127.0.0.1 matches no real peer: use it on a replica, and on a primary with no replica.
#
# After a change, tell the running Postgres to read it (no restart needed) and check it
# did: docs/OPERATIONS.md §"Check a node's replication rule".
#
# --check tells whether the file is sound. It does not stop Postgres loading a file that
# is not: the boot scripts run it to report one, not to prevent one.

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
# rule nobody reviewed, and git would not show it. Each part of the address is 0 to 255
# with no leading zero: Postgres refuses anything else, and only at its next start.
OCTET='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
IPV4_RE="^$OCTET\\.$OCTET\\.$OCTET\\.$OCTET\$"
RULE_RE="^host    replication     replicator     ($OCTET\\.$OCTET\\.$OCTET\\.$OCTET/32|172\\.16\\.0\\.0/12)  scram-sha-256\$"
HOW="scripts/configure_pg_hba.sh <peer-ip> | --docker-range | 127.0.0.1"

check() {
    local line=""
    if [ -L "$NODE_DIR" ] || [ -L "$NODE_FILE" ] || [ ! -f "$NODE_FILE" ] || [ ! -r "$NODE_FILE" ]; then
        echo "ERROR: cannot read $NODE_FILE, this node's replication rule." >&2
        echo "       Write it with: $HOW" >&2
        return 1
    fi
    # Byte for byte: the first line must be a rule, and the file must be that line and a
    # newline, nothing more.
    IFS= read -r line < "$NODE_FILE" || true
    if ! [[ "$line" =~ $RULE_RE ]] || ! printf '%s\n' "$line" | cmp -s - "$NODE_FILE"; then
        echo "ERROR: $NODE_FILE must hold exactly one line, as this script writes it." >&2
        echo "       Write it again with: $HOW" >&2
        return 1
    fi
    # Postgres reads it as another user, inside the container.
    if [ -z "$(find "$NODE_FILE" -perm -004)" ] || [ -z "$(find "$NODE_DIR" -maxdepth 0 -perm -005)" ]; then
        echo "ERROR: $NODE_FILE must be readable by everyone (644, in a 755 folder), or" >&2
        echo "       Postgres in the container cannot read it. Write it again with: $HOW" >&2
        return 1
    fi
}

case "$1" in
    --check)
        check
        # A node that is half moved has the file but still reads its rule from an edited
        # pg_hba.conf. --print leaves this out: the move needs it before that point.
        if ! grep -qx 'include node/pg_hba.conf' "$REPO_ROOT/docker/postgres/pg_hba.conf" 2>/dev/null; then
            echo "ERROR: $REPO_ROOT/docker/postgres/pg_hba.conf does not include the rule file:" >&2
            echo "       this node has not finished moving to it (docs/OPERATIONS.md)." >&2
            exit 1
        fi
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
        # Tailscale CGNAT is always 100.64/10.
        if ! [[ "$PEER_IP" =~ $IPV4_RE ]]; then
            echo "ERROR: '$PEER_IP' is not an IPv4 address (four numbers, 0 to 255, no leading zeros)." >&2
            exit 3
        fi
        if ! [[ "$PEER_IP" =~ ^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\. ]]; then
            echo "WARNING: '$PEER_IP' is outside the Tailscale CGNAT range 100.64.0.0/10." >&2
            echo "         Continuing — confirm this is intentional before deploying." >&2
        fi
        ADDRESS="$PEER_IP/32"
        ;;
esac

# This must be the checkout whose pg_hba.conf includes the file: run through a link from
# somewhere else, the script would write a rule nothing reads and report success.
if [ ! -f "$REPO_ROOT/docker/postgres/pg_hba.conf" ]; then
    echo "ERROR: $REPO_ROOT is not an HRServ checkout: run the script from the checkout itself." >&2
    exit 4
fi
if [ -d "$NODE_FILE" ]; then
    echo "ERROR: $NODE_FILE is a folder. Remove it and run this again." >&2
    exit 4
fi
mkdir -p "$NODE_DIR"
# A folder of ours with the wrong mode is put right; one that is not ours is refused.
if ! chmod 755 "$NODE_DIR" 2>/dev/null || [ ! -w "$NODE_DIR" ]; then
    echo "ERROR: cannot write in $NODE_DIR: it belongs to someone else. If Docker created it" >&2
    echo "       (a compose up before this script ran), remove it with: sudo rmdir $NODE_DIR" >&2
    exit 4
fi

# Write beside the target and rename, so a reader never sees half a file. The file must be
# readable by the postgres user inside the container, which is not this user: mktemp alone
# would leave it 0600.
tmp="$(mktemp "$NODE_DIR/.pg_hba.conf.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
printf 'host    replication     replicator     %s  scram-sha-256\n' "$ADDRESS" > "$tmp"
chmod 644 "$tmp"
mv -f "$tmp" "$NODE_FILE"
trap - EXIT
check

echo "This node's replication rule, in $NODE_FILE:"
echo "  $(cat "$NODE_FILE")"
echo "Now tell Postgres to read it, and check it did: docs/OPERATIONS.md, \"Check a node's replication rule\"."
