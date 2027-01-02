#!/bin/bash
# install.sh — install the HRServ macOS boot chain (launchd flavor).
#
# macOS equivalent of the systemd install steps in deploy/hrserv.service and
# deploy/docker.service.d/wait-for-tailscale.conf. Renders the operator
# username into the plists and copies them to /Library/LaunchDaemons.
#
# Deliberately does NOT bootstrap (start) the daemons: com.hrfunc.hrserv
# runs `compose down && up -d` the moment it loads, which would kill a
# manually-started stack — the same trap deploy/hrserv.service warns about
# ("don't systemctl start from the terminal you ran dc up -d in"). The next
# reboot activates everything; a deliberate reboot IS the verification
# drill. See deploy/launchd/README.md.
#
# Usage, from the operator account (not a root shell):
#   sudo /opt/hrserv/deploy/launchd/install.sh
set -euo pipefail

HRSERV_DIR="/opt/hrserv"
LAUNCHD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DAEMONS=(com.hrfunc.colima com.hrfunc.hrserv)

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: run with sudo (installing to /Library/LaunchDaemons needs root)." >&2
    exit 1
fi
OPERATOR="${SUDO_USER:-}"
if [[ -z "$OPERATOR" || "$OPERATOR" == "root" ]]; then
    echo "ERROR: run via sudo from the operator account, not from a root shell —" >&2
    echo "the daemons run as that user (Colima state lives in their home dir)." >&2
    exit 1
fi

# Resolve the operator's real home dir instead of assuming /Users/<name>.
OPERATOR_HOME="$(dscl . -read "/Users/$OPERATOR" NFSHomeDirectory 2>/dev/null | sed 's/^NFSHomeDirectory: //')"
OPERATOR_HOME="${OPERATOR_HOME:-/Users/$OPERATOR}"

# The nightly backup belongs on the primary only; its settings file marks it.
if [[ -f "$OPERATOR_HOME/.hrserv/backup.env" ]]; then
    DAEMONS+=(com.hrfunc.backup)
    if [[ ! -x /opt/homebrew/bin/age ]]; then
        echo "ERROR: missing /opt/homebrew/bin/age — brew install age" >&2
        exit 1
    fi
else
    # A retired primary must not start backing up again at its next boot.
    rm -f /Library/LaunchDaemons/com.hrfunc.backup.plist
    echo "NOTE: no $OPERATOR_HOME/.hrserv/backup.env, so the nightly backup is not installed."
    echo "The primary needs it: docs/BACKUP_RESTORE.md"
fi
if [[ ! -f "$OPERATOR_HOME/.hrserv/vm.env" ]]; then
    echo "NOTE: no $OPERATOR_HOME/.hrserv/vm.env, so nobody is told if the Colima VM dies."
    echo "To set it up: docs/MONITORING.md, \"Mac VM alert\""
fi

# Every docker call addresses HRServ's Colima engine explicitly. The host is
# shared (AvServ, Reflect, HRServ) and its current Docker context belongs to
# nobody in particular — HRServ never reads it and never changes it.
operator_docker() {
    sudo -u "$OPERATOR" -H env DOCKER_HOST="unix://$OPERATOR_HOME/.colima/default/docker.sock" \
        /opt/homebrew/bin/docker "$@"
}

# --- Preconditions (mirrors the PRECONDITION block in wait-for-tailscale.conf)
fail=0
for bin in /opt/homebrew/bin/tailscale /opt/homebrew/bin/colima /opt/homebrew/bin/docker; do
    if [[ ! -x "$bin" ]]; then
        echo "ERROR: missing $bin — brew install $(basename "$bin")" >&2
        fail=1
    fi
done
# The node's role lives outside the repository, where no pull or checkout can
# change it. The boot script refuses to start the stack without it.
ROLE_FILE=""
if ! ROLE_FILE="$(sudo -u "$OPERATOR" -H "$LAUNCHD_DIR/bin/hrserv-up.sh" --print-role)"; then
    echo "ERROR: this node's role is not set (see the message above). On a node set up as a" >&2
    echo "primary:  echo COMPOSE_ROLE_FILE=docker-compose.primary.yml > $OPERATOR_HOME/.hrserv/node.env" >&2
    echo "On any other node, a promoted replica included, name docker-compose.replica.yml." >&2
    fail=1
    ROLE_FILE=""
fi
# Without this node's replication rule Postgres refuses to start.
if ! sudo -u "$OPERATOR" -H "$HRSERV_DIR/scripts/configure_pg_hba.sh" --check; then
    echo "ERROR: this node's replication rule is not set (see the message above). On a node" >&2
    echo "nobody replicates from:  cd $HRSERV_DIR && scripts/configure_pg_hba.sh 127.0.0.1" >&2
    fail=1
fi
if [[ ! -f "$HRSERV_DIR/docker/.env" ]]; then
    echo "ERROR: $HRSERV_DIR/docker/.env missing — do NEW_NODE_SETUP Step 7 first." >&2
    fail=1
fi
# The repo must be mounted INSIDE the Colima VM: bind-mount sources resolve
# in the VM, and Docker silently fabricates missing sources as empty
# directories — Postgres then crash-loops on "input in flex scanner failed"
# reading a directory where its config should be. Colima only shares $HOME
# and /tmp/colima by default; /opt/hrserv needs an explicit colima.yaml
# mounts entry (see deploy/launchd/README.md §"Key macOS differences").
# Caught live on big-mac-mini 2026-07-15. Only checkable while the VM runs.
if sudo -u "$OPERATOR" -H /opt/homebrew/bin/colima status >/dev/null 2>&1; then
    if ! sudo -u "$OPERATOR" -H /opt/homebrew/bin/colima ssh -- \
            test -f "$HRSERV_DIR/docker/docker-compose.replica.yml" 2>/dev/null; then
        echo "ERROR: $HRSERV_DIR is not visible inside the Colima VM — its bind mounts" >&2
        echo "would become empty directories. Add both \"~\" (QUOTED — bare ~ is YAML" >&2
        echo "null) and /opt/hrserv to the mounts: list in ~/.colima/default/colima.yaml" >&2
        echo "(listing mounts REPLACES the defaults), then colima stop &&" >&2
        echo "colima start --activate=false (never let colima switch the host context)." >&2
        echo "If com.hrfunc.colima is already loaded, restart the VM as in" >&2
        echo "deploy/launchd/README.md, \"Restart the Colima VM\", instead." >&2
        fail=1
    fi
else
    echo "NOTE: Colima VM not running — could not verify $HRSERV_DIR is mounted inside" >&2
    echo "the VM. Ensure colima.yaml's mounts: include it, or Postgres will crash-loop." >&2
fi

# colima's per-profile autoActivate (default true) makes ANY `colima start`
# of this profile switch the shared host's current Docker context. The boot
# wrapper passes --activate=false, but a manual start or `colima restart`
# would not — the config key covers both. Fail closed: the 2026-09-30
# co-tenancy rule (no project changes the host's context) is not optional.
colima_yaml="$OPERATOR_HOME/.colima/default/colima.yaml"
if [[ -f "$colima_yaml" ]] && ! grep -Eq '^autoActivate:[[:space:]]*false[[:space:]]*$' "$colima_yaml"; then
    echo "ERROR: $colima_yaml does not set 'autoActivate: false' — any manual" >&2
    echo "colima start/restart would switch the host's Docker context (shared host)." >&2
    echo "Set it (takes effect on the next colima start; no restart needed now)." >&2
    fail=1
fi

# The hrserv image build needs BuildKit (Dockerfile uses RUN --mount), and
# unlike Linux Docker, Homebrew's docker CLI doesn't bundle buildx. Caught
# live on big-mac-mini's first drill boot 2026-07-15.
if ! operator_docker buildx version >/dev/null 2>&1; then
    echo "ERROR: 'docker buildx' not available for $OPERATOR — the hrserv image build" >&2
    echo "requires BuildKit. Fix: brew install docker-buildx, and wire" >&2
    echo "cliPluginsExtraDirs if needed (see 'brew info docker-buildx')." >&2
    fail=1
fi
# One check that validates three things at once: the compose plugin is wired
# for the operator, compose is new enough to parse `ports: !override`
# (>= 2.24, required by docker-compose.macos.yml), and docker/.env
# interpolates the role file cleanly. No docker daemon needed for `config`.
if [[ -n "$ROLE_FILE" ]] && ! operator_docker compose \
        -f "$HRSERV_DIR/docker/$ROLE_FILE" \
        -f "$HRSERV_DIR/docker/docker-compose.macos.yml" \
        config --quiet; then
    echo "ERROR: compose config validation failed for $OPERATOR. Either the brew" >&2
    echo "compose plugin isn't wired (cliPluginsExtraDirs in ~/.docker/config.json;" >&2
    echo "see 'brew info docker-compose'), compose is < 2.24 (can't parse" >&2
    echo "'ports: !override'), or docker/.env is missing required values —" >&2
    echo "the compose error above says which." >&2
    fail=1
fi
[[ $fail -eq 0 ]] || exit 1

if [[ "$LAUNCHD_DIR" != "$HRSERV_DIR/deploy/launchd" ]]; then
    echo "WARNING: running from $LAUNCHD_DIR but the installed daemons will execute" >&2
    echo "scripts from $HRSERV_DIR/deploy/launchd — make sure that checkout is current." >&2
fi


# FileVault halts boot at the disk-unlock screen — fatal for headless reboots.
if fdesetup status | grep -q "FileVault is On"; then
    echo "WARNING: FileVault is ON. This box will stop at the unlock screen on every" >&2
    echo "reboot and the boot chain will never run. Disable it: sudo fdesetup disable" >&2
fi

# --- Install
mkdir -p "$HRSERV_DIR/logs"
chown "$OPERATOR" "$HRSERV_DIR/logs"
chmod 755 "$LAUNCHD_DIR"/bin/*.sh

for name in "${DAEMONS[@]}"; do
    target="/Library/LaunchDaemons/$name.plist"
    # Render + lint in a temp file FIRST — never leave a malformed plist
    # installed. HOME path is substituted before the bare username so the
    # /Users/<placeholder> pattern still matches.
    rendered="$(mktemp -t "$name")"
    sed -e "s|/Users/REPLACE_WITH_OPERATOR_USER|$OPERATOR_HOME|g" \
        -e "s/REPLACE_WITH_OPERATOR_USER/$OPERATOR/g" \
        "$LAUNCHD_DIR/$name.plist" > "$rendered"
    plutil -lint -s "$rendered"
    install -m 644 -o root -g wheel "$rendered" "$target"
    rm -f "$rendered"
    # Never bootout here: on a live host that would kill the running Colima
    # VM (and with it the stack). launchd re-reads /Library/LaunchDaemons at
    # boot, so the updated plist simply takes effect on the next reboot.
    if launchctl print "system/$name" >/dev/null 2>&1; then
        echo "installed $target (runs as $OPERATOR) — currently-loaded version keeps running; new plist takes effect on next reboot"
    else
        echo "installed $target (runs as $OPERATOR)"
    fi
done

cat <<EOF

Installed. This node boots from $ROLE_FILE. The daemons activate on the next boot. Reboot
deliberately and verify with the drill in deploy/launchd/README.md, section
"Verify with a deliberate reboot": run its checks before the reboot too.

The backup job, if installed, needs no reboot. Loading it runs nothing until 03:15:
    sudo launchctl bootstrap system /Library/LaunchDaemons/com.hrfunc.backup.plist

One-time host hygiene if not done yet (README §Host settings):
    sudo pmset -a sleep 0 displaysleep 10 autorestart 1
EOF
