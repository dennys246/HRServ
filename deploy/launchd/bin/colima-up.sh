#!/bin/bash
# colima-up.sh — wait for the tailnet IP, then run Colima in the foreground.
#
# macOS equivalent of the `ExecStartPre=tailscale wait` layer in
# deploy/docker.service.d/wait-for-tailscale.conf. Instead of `tailscale wait`
# we poll for the SPECIFIC tailnet IP this node expects (TAILSCALE_IP from
# docker/.env, when present) — a stronger guarantee than "some IP is
# assigned", and it doesn't depend on the `wait` subcommand existing in the
# Homebrew tailscale build.
#
# Why wait at all, given docker-compose.macos.yml binds Postgres to
# 127.0.0.1 (not the tailnet IP)? Because the stack should come up with the
# tailnet already routable: the replica's Postgres dials the primary over
# Tailscale the moment it starts, and `tailscale serve` (when configured for
# 5432) needs tailscaled up. Unlike the Linux port-bind failure this isn't
# fatal — but waiting keeps every boot deterministic instead of "usually
# fine, occasionally 2 minutes of retry noise".
#
# Exit nonzero on timeout so launchd (KeepAlive SuccessfulExit=false,
# ThrottleInterval 30) retries — the launchd analogue of the bounded
# TimeoutStartSec=120 on Linux: a visible failure loop in the log, never an
# invisible infinite hang.
#
# Invoked by com.hrfunc.colima.plist; not intended for interactive use.
set -euo pipefail

TAILSCALE_BIN="${TAILSCALE_BIN:-/opt/homebrew/bin/tailscale}"
COLIMA_BIN="${COLIMA_BIN:-/opt/homebrew/bin/colima}"
LIMACTL_BIN="${LIMACTL_BIN:-/opt/homebrew/bin/limactl}"
HRSERV_DIR="${HRSERV_DIR:-/opt/hrserv}"
TAILSCALE_WAIT_SECS="${TAILSCALE_WAIT_SECS:-120}"

# Colima keeps its Lima state under ~/.colima/_lima, NOT Lima's default
# ~/.lima — without this, limactl sees no instances at all: the stale-state
# probe below silently never fires, and a manual `limactl stop -f colima`
# fails with "open ~/.lima/colima/lima.yaml: no such file".
export LIMA_HOME="${LIMA_HOME:-$HOME/.colima/_lima}"

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S%z') colima-up: $*"; }

# Tolerate the ways operators actually write .env values: quotes, trailing
# whitespace, CRLF. docker compose strips quotes when IT reads .env, so a
# quoted TAILSCALE_IP works everywhere else in the system — this loop must
# not be the one place it breaks (Phase 2b's sharp-edge list is full of
# env-var paste mistakes).
expected_ip=""
if [[ -f "$HRSERV_DIR/docker/.env" ]]; then
    expected_ip="$(sed -n 's/^TAILSCALE_IP=//p' "$HRSERV_DIR/docker/.env" | tail -1 | tr -d "\r\"' \t")"
fi
if [[ -n "$expected_ip" && ! "$expected_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    log "WARNING: TAILSCALE_IP in docker/.env ('$expected_ip') is not a plain IPv4; waiting for any tailnet IP instead"
    expected_ip=""
fi
log "waiting up to ${TAILSCALE_WAIT_SECS}s for tailnet IP ${expected_ip:-(any)}"

deadline=$((SECONDS + TAILSCALE_WAIT_SECS))
while true; do
    current_ip="$("$TAILSCALE_BIN" ip -4 2>/dev/null | head -1 || true)"
    if [[ -n "$current_ip" ]]; then
        if [[ -z "$expected_ip" || "$current_ip" == "$expected_ip" ]]; then
            break
        fi
        if (( SECONDS >= deadline )); then
            # Unlike Linux, nothing on macOS binds the node's OWN tailnet IP
            # (the compose override binds loopback), so a stale expected IP
            # must not keep the stack down. Proceed loudly.
            log "WARNING: tailnet IP is $current_ip but docker/.env expects $expected_ip — stale TAILSCALE_IP after a key re-auth? Proceeding anyway; fix docker/.env."
            break
        fi
    elif (( SECONDS >= deadline )); then
        log "ERROR: no tailnet IP after ${TAILSCALE_WAIT_SECS}s; exiting so launchd retries (is tailscaled running? key expired?)"
        exit 1
    fi
    sleep 2
done
log "tailnet IP $current_ip assigned; starting colima"

# --- Lima state left by an unclean shutdown ----------------------------------
# After a hard reboot Lima can find a saved PID that macOS has since given to
# another program, call the VM Running or Broken, and refuse to start it
# (2026-07-15, and a co-tenant's VM on 2026-12-30). The cleanup below removes a
# PID file only when that PID provably belongs to something else. It never
# signals a process: `limactl stop -f` would SIGKILL whatever has the PID. In
# any doubt it exits 1, so that a live VM is never started a second time on the
# same disk; launchd retries and the log says why.
VM=colima
LIMA_REAL="$(cd "$LIMA_HOME" 2>/dev/null && pwd -P)" || LIMA_REAL="$LIMA_HOME"
VM_DIR="$LIMA_REAL/$VM"

vm_status() {
    { "$LIMACTL_BIN" list --format '{{.Status}}' "$VM" 2>/dev/null || true; } | head -1 | tr -d '[:space:]'
}
agent_answers() {
    curl -sf --max-time 3 --unix-socket "$VM_DIR/ha.sock" http://lima-hostagent/v1/info >/dev/null 2>&1
}
saved_pid() { tr -dc '0-9' < "$1" 2>/dev/null || true; }
command_of() { ps -ww -o command= -p "$1" 2>/dev/null || true; }

# remove_if_unchanged FILE PID: another start may have just written a new PID.
remove_if_unchanged() {
    local aside="$1.stale.$$"
    mv "$1" "$aside" 2>/dev/null || return 0
    if [[ "$(saved_pid "$aside")" == "$2" ]]; then
        rm -f "$aside"
    else
        mv -n "$aside" "$1"
        log "$1 was rewritten during the cleanup; put back"
    fi
}

status="$(vm_status)"
if [[ -n "$status" && "$status" != "Stopped" ]] && ! agent_answers; then
    log "Lima reports '$status' but the host agent does not answer; checking the saved PIDs"
    for f in "$VM_DIR/vz.pid" "$VM_DIR/ha.pid"; do
        [[ -f "$f" ]] || continue
        pid="$(saved_pid "$f")"
        cmd=""
        [[ -z "$pid" ]] || cmd="$(command_of "$pid")"
        case "$cmd" in
            "")
                # Lima ignores the PID of a dead process by itself.
                if [[ -z "$pid" ]] || kill -0 "$pid" 2>/dev/null; then
                    log "ERROR: cannot tell what PID '$pid' in $f is; leaving everything alone"
                    exit 1
                fi
                ;;
            *"$VM_DIR/ha.pid"*|*"$LIMA_HOME/$VM/ha.pid"*)
                log "ERROR: this VM's host agent (PID $pid) is alive but does not answer; the VM may be running. Leaving it alone, needs a person"
                exit 1
                ;;
            */ha.pid*)
                log "$f names PID $pid, the host agent of another VM; removing the file only"
                remove_if_unchanged "$f" "$pid"
                ;;
            *limactl*|*lima-driver*)
                log "ERROR: PID $pid in $f is a Lima process that names no VM; leaving everything alone"
                exit 1
                ;;
            *)
                log "$f names PID $pid, now another program; removing the file only"
                remove_if_unchanged "$f" "$pid"
                ;;
        esac
    done
    status="$(vm_status)"
    if [[ "$status" != "Stopped" ]] && ! agent_answers; then
        log "ERROR: Lima still reports '$status' (see: colima list); needs a person"
        exit 1
    fi
fi

# A VM process that outlived its host agent still has the disk open.
DATA_DISK="$LIMA_REAL/_disks/$VM/datadisk"
if [[ "$status" == "Stopped" && -e "$DATA_DISK" ]]; then
    holders="$(lsof -t "$DATA_DISK" 2>/dev/null | tr '\n' ' ' || true)"
    if [[ -n "$holders" ]]; then
        log "ERROR: the VM is stopped but PID $holders has its disk open; not starting a second VM on it"
        exit 1
    fi
fi

# BAND-AID (docs/FOLLOWUPS.md, "Lima trusts an old PID for its shared network"):
# Lima up to 2.3.2 believes this file after a reboot, and then the VM cannot
# reach its network and does not start. Every VM under LIMA_HOME shares it, so
# it goes only when its PID is alive and is not that network process.
NET_PID_FILE="$LIMA_REAL/_networks/user-v2/usernet_user-v2.pid"
if [[ -f "$NET_PID_FILE" ]]; then
    pid="$(saved_pid "$NET_PID_FILE")"
    cmd=""
    [[ -z "$pid" ]] || cmd="$(command_of "$pid")"
    case "$cmd" in
        ""|*"usernet -p $NET_PID_FILE"*|*"usernet -p $LIMA_HOME/_networks/"*) ;;
        *)
            log "$NET_PID_FILE names PID $pid, now another program; removing the file only"
            remove_if_unchanged "$NET_PID_FILE" "$pid"
            ;;
    esac
fi

# --- Notice a VM that dies ---------------------------------------------------
# `colima start --foreground` waits for a signal and never looks at the VM, so
# without this launchd reports "running" for as long as the VM is gone
# (2026-12-31). This runs beside colima, not around it: launchd's process, its
# stop signal and its clean shutdown stay colima's own.
#   stopped on purpose -> SIGTERM colima: it exits 0 and launchd leaves it
#   died               -> SIGKILL colima: a failed exit, so launchd starts over
WATCH_SECS="${WATCH_SECS:-15}"
MAX_DEATHS_PER_HOUR="${MAX_DEATHS_PER_HOUR:-3}"
DEATHS_FILE="${DEATHS_FILE:-$HOME/.hrserv/vm-deaths}"
# VM_PING_URL in this file is a healthchecks.io check (docs/MONITORING.md, "Mac VM
# alert"). It gets a heartbeat while the VM runs and a failure when it dies. It
# alerts only on a change, so the heartbeat is also what readies the next alert.
VM_ENV_FILE="${VM_ENV_FILE:-$HOME/.hrserv/vm.env}"
PING_SECS="${PING_SECS:-300}"

# A death that could not be reported: sent before the next heartbeat.
UNSENT_FILE="${UNSENT_FILE:-$HOME/.hrserv/vm-alert-unsent}"

# Read at every use, so that adding the URL needs no restart of the VM. Not
# sourced: a typo in it must not be able to break the boot. A comment is dropped
# and anything but a plain URL counts as none: after a "?" or "#", "/fail" would
# be lost and a death would be reported as a heartbeat.
ping_url() {
    local url
    url="$(sed -n -e 's/#.*//' -e 's/^VM_PING_URL=//p' "$VM_ENV_FILE" 2>/dev/null | tail -1 | tr -d "\r\"' \t")"
    url="${url%/}"
    [[ ! "$url" =~ ^https?://[A-Za-z0-9.:-]+/[A-Za-z0-9._/-]+$ ]] || echo "$url"
}
# send_ping SUFFIX [MESSAGE]: prints why it failed. One short attempt, because a
# dead VM waits for it, and with --retry the server could choose how long.
send_ping() {
    curl -fsS -m 5 -o /dev/null --data-raw "${2:-}" "$(ping_url)$1" 2>&1
}
# report_death MESSAGE: fails, and prints why, if nobody was told.
report_death() {
    [[ -n "$(ping_url)" ]] || { echo "no usable VM_PING_URL in $VM_ENV_FILE"; return 1; }
    touch "$UNSENT_FILE"
    send_ping /fail "$1" && rm -f "$UNSENT_FILE"
}

stopped_on_purpose() {
    local last
    last="$(grep -aoE 'Received SIG[A-Z]+, shutting down the host agent|Driver stopped due to error' \
        "$VM_DIR/ha.stderr.log" 2>/dev/null | tail -1)"
    case "$last" in
        Received*) return 0 ;;
        Driver*) return 1 ;;
    esac
    # Killed without a word. A forced stop also removes Lima's boot record. Lima
    # before 2.2.1 never writes one, so there this never restarts the VM.
    [[ ! -e "$VM_DIR/boot-session.tmp" ]]
}

watch_vm() {
    set +e
    local colima_pid="$1" me seen=0 stopped=0 st last="" now recent kept why next_ping=0 ping_failed=0
    # bash 3.2 has no BASHPID, and $PPID here is the script's parent.
    me="$(exec sh -c 'echo $PPID')"
    is_our_parent() { [[ "$(ps -o ppid= -p "$me" 2>/dev/null | tr -d ' ')" == "$colima_pid" ]]; }
    [[ -n "$(ping_url)" ]] || log "WARNING: no usable VM_PING_URL in $VM_ENV_FILE, so nobody is told if the VM dies"
    while sleep "$WATCH_SECS"; do
        is_our_parent || return 0
        st="$(vm_status)"
        case "$st" in
            Running)
                seen=1
                stopped=0
                if (( SECONDS >= next_ping )) && [[ -n "$(ping_url)" ]]; then
                    if [[ -e "$UNSENT_FILE" ]] \
                        && why="$(report_death "The VM died earlier and was started again.")"; then
                        ping_failed=0 # the heartbeat follows at the next check
                    elif [[ ! -e "$UNSENT_FILE" ]] && why="$(send_ping "")"; then
                        ping_failed=0
                        next_ping=$((SECONDS + PING_SECS))
                    else
                        (( ping_failed == 1 )) || log "WARNING: the heartbeat was not sent: $why"
                        ping_failed=1
                    fi
                fi
                ;;
            Stopped) stopped=$((stopped + seen)) ;;
            *)
                # Maybe alive: say so, never act on it. Normal while it starts.
                stopped=0
                (( seen == 0 )) || [[ "$st" == "$last" ]] || log "WARNING: Lima reports '$st' for the VM"
                ;;
        esac
        last="$st"
        # Three in a row: colima itself may restart the VM while it starts it.
        (( stopped >= 3 )) || continue
        if stopped_on_purpose; then
            log "the VM was stopped on purpose; ending colima so that launchd knows"
            if [[ "$(vm_status)" == "Stopped" ]] && is_our_parent; then
                kill -TERM "$colima_pid"
                return 0
            fi
            stopped=0
            continue
        fi
        now="$(date +%s)"
        recent="$(awk -v since="$((now - 3600))" '$1 > since' "$DEATHS_FILE" 2>/dev/null)"
        if (( $(printf '%s' "$recent" | grep -c .) >= MAX_DEATHS_PER_HOUR )); then
            log "ERROR: the VM died again, more than $MAX_DEATHS_PER_HOUR times in an hour; leaving it down, needs a person"
            why="$(report_death "The VM died again and is left down. It needs a person.")" \
                || log "WARNING: the alert was not sent: $why"
            return 0
        fi
        # Before colima ends: launchd then kills whatever is left of this job.
        why="$(report_death "The VM died. It is being started again.")" \
            || log "WARNING: the alert was not sent: $why"
        if [[ "$(vm_status)" != "Stopped" ]] || ! is_our_parent; then
            stopped=0
            next_ping=0
            continue
        fi
        # The next start erases this log.
        kept="no log kept"
        { tail -n 500 "$VM_DIR/ha.stderr.log" > "$HRSERV_DIR/logs/vm-death-$now.log"; } 2>/dev/null \
            && kept="log kept in logs/vm-death-$now.log"
        mkdir -p "$(dirname "$DEATHS_FILE")"
        { [[ -z "$recent" ]] || printf '%s\n' "$recent"; echo "$now"; } > "$DEATHS_FILE"
        log "ERROR: the VM died; ending colima so that launchd starts it again ($kept)"
        kill -KILL "$colima_pid"
        return 0
    done
}
watch_vm "$$" &

# Foreground so that launchd's stop signal shuts the VM down cleanly (same
# invocation brew services uses). If the VM is already running, colima exits 0
# and, per SuccessfulExit=false, launchd leaves it alone: nothing watches it then.
#
# --activate=false: this host is shared (AvServ, Reflect, HRServ), and the
# co-tenancy rule since 2026-09-30 is that no project changes the host's
# current Docker context. colima defaults to activating the started
# profile's context, so without this flag every boot silently switched the
# host to `colima` (caught by AvServ's context-pin check during a reboot
# drill). HRServ's own docker commands address the engine explicitly
# (DOCKER_HOST in hrserv-up.sh, `--context colima` interactively) and never
# depend on the current context.
exec "$COLIMA_BIN" start --foreground --activate=false
