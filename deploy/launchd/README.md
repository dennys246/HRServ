# macOS boot chain (launchd) — Colima + Tailscale + HRServ

The macOS equivalent of the Linux boot orchestration
(`deploy/hrserv.service` + `deploy/docker.service.d/wait-for-tailscale.conf`).
Written for the Mac Mini (`big-mac-mini`). The reboot drill below passed there twice in a
row on 2026-12-30, as a primary with a replica attached, though a co-tenant's VM stayed down
after it. A user was logged in at the console during the second run at least; the first
was not recorded. `colima-up.sh` has changed since and has not been through the drill
(`docs/FOLLOWUPS.md`). A boot with nobody logged in and a boot after a power cut are untested on
the current scripts (`docs/FOLLOWUPS.md`).

Design goal, same as Linux: **a cold boot with nobody logged in ends with the
stack healthy**, or fails *visibly and boundedly* — never an infinite silent
hang.

## How the layers map

| Concern | Linux (jib-jab) | macOS (this dir) |
|---|---|---|
| Container runtime at boot | `docker.service` (systemd) | `com.hrfunc.colima.plist` → `bin/colima-up.sh` → `colima start --foreground --activate=false` |
| Wait for tailnet IP first | `ExecStartPre=tailscale wait` drop-in, `TimeoutStartSec=120` | poll loop in `colima-up.sh` for the *specific* `TAILSCALE_IP` from `docker/.env`, 120s bound, launchd retries every 30s |
| Clean stack up on boot | `hrserv.service` (oneshot: `dc down && dc up -d`) | `com.hrfunc.hrserv.plist` → `bin/hrserv-up.sh` (waits for dockerd, then `compose down && up -d`) |
| Runtime crash recovery | compose `restart: unless-stopped` | same for containers (see comments in `hrserv.service`); `colima-up.sh` starts a VM that died again, up to 3 times an hour, and alerts |
| Ordering between units | `After=`/`Requires=` | launchd has no dependency graph — ordering is enforced by the wait loops in the scripts |

Both daemons are **LaunchDaemons** (start at boot, before login — no
auto-login needed) that run **as the operator user** via the `UserName` key,
because Colima's VM state and the docker socket live in the operator's home.

## Key macOS differences you can't skip

0. **Colima must mount `/opt/hrserv` into its VM.** Bind-mount sources
   resolve inside the VM, and Colima only shares `$HOME` and `/tmp/colima`
   by default. For any path outside those, Docker silently fabricates an
   empty directory — Postgres then crash-loops with
   `input in flex scanner failed at file "/etc/postgresql/postgresql.conf"`
   (it's reading a directory). In `~/.colima/default/colima.yaml`, listing
   `mounts:` REPLACES the defaults, so include both:
   ```yaml
   mounts:
     - location: "~"     # QUOTED — a bare ~ is YAML's null literal, and a
                         # null location fails colima start with
                         # "overlapping mounts not supported: '' overlaps ..."
       writable: true
     - location: /opt/hrserv
       writable: true
   ```
   then restart the VM (every container in it restarts, co-tenant projects
   included): `colima stop && colima start --activate=false` before the daemons
   are loaded, §"Restart the Colima VM" after. `install.sh` verifies
   this when the VM is running: `colima ssh -- test -f /opt/hrserv/docker/docker-compose.replica.yml`.
1. **Postgres can't bind the tailnet IP under Colima.** dockerd runs inside a
   Lima VM where `${TAILSCALE_IP}` doesn't exist on any interface, so the role
   compose files' `${TAILSCALE_IP}:5432:5432` fails with "cannot assign
   requested address". `docker/docker-compose.macos.yml` overrides the bind to
   `127.0.0.1:15432` — always pass it as a second `-f`. (`TAILSCALE_IP` stays
   required in `docker/.env`; the boot script uses it as the wait target.
   15432 rather than 5432 because the Colima VM is shared with other
   projects' stacks that auto-start at boot — a dedicated port removes the
   reboot race for 5432. Local psql: `psql -h 127.0.0.1 -p 15432`.)
2. **FileVault must be OFF** (`fdesetup status`). With FileVault on, boot
   stops at the disk-unlock screen and nothing below ever runs.
3. **Tailscale via Homebrew as a system daemon**, not the GUI app (which only
   starts after login):
   ```bash
   brew install tailscale
   sudo brew services start tailscale       # root LaunchDaemon; needed for utun
   sudo tailscale up --operator="$USER"     # --operator lets you run the CLI without sudo
   tailscale ip -4
   ```
   Then disable key expiry for this machine in the Tailscale admin console
   (same as NEW_NODE_SETUP Step 2).
4. **Never change the host's current Docker context.** big-mac-mini is shared
   by AvServ, Reflect and HRServ, and since 2026-09-30 no project may switch
   the host's current context; AvServ's tooling refuses to run when it isn't
   AvServ's pin. So:
   - `colima start` always gets `--activate=false` (colima activates the
     profile's context by default — `colima-up.sh` passes the flag at boot),
     and `~/.colima/default/colima.yaml` sets `autoActivate: false` so a
     manual start/restart can't either (`install.sh` refuses without it).
   - HRServ's docker commands name the engine: `DOCKER_HOST` in the scripts,
     `docker --context colima ...` interactively (the `dc` alias includes it).
   - Never run `docker context use`, and never start/stop/delete a Colima
     profile HRServ didn't create — HRServ's is `default` (context `colima`);
     AvServ's is `avserv`, Reflect's lives under `/Volumes/ReflectVault/colima`.
     (AvServ's *dev* stack also runs inside HRServ's `default` VM, which is
     why restarting it is a co-tenant-visible act.)

## Host settings (one-time)

```bash
# Never sleep; auto-restart after power failure:
sudo pmset -a sleep 0 displaysleep 10 autorestart 1
pmset -g | grep -E 'sleep|autorestart'

# FileVault off (see above):
fdesetup status

# System Settings → General → Software Update → turn OFF automatic
# "Install macOS updates" — unattended update reboots are fine only AFTER
# the reboot drill below has passed at least once.
```

## Install

Prereqs: Colima working for the operator (`colima status`), repo at
`/opt/hrserv`, `docker/.env` populated (NEW_NODE_SETUP Step 7).

```bash
sudo /opt/hrserv/deploy/launchd/install.sh
```

The installer renders the operator username into the plists, copies them to
`/Library/LaunchDaemons`, and lints them. It deliberately does **not** start
anything — `com.hrfunc.hrserv` runs `compose down && up -d` the moment it
loads, which would kill a manually-started stack. The next reboot activates
the chain, and that reboot is the verification drill.

Also set up the alert for a VM that dies: `docs/MONITORING.md` §"Mac VM alert".

If Colima is currently managed by `brew services start colima`, stop that
first (`brew services stop colima`) — two owners of the same VM means
double-start races.

## Verify with a deliberate reboot

A co-tenant's stacks restart with Colima. On the primary, uploads fail for about two
minutes. The production monitor and the node's own monitor each wait for two failed checks,
5 minutes apart, so one reboot should not alert. Two reboots about 5 minutes apart can: each
can catch one check. If a monitor alerts, either that happened or the boot ran long: check
the node before deciding which. Do not run it between 03:00 and 04:00 local time on the
primary: the nightly
backup starts at 03:15, and one the reboot interrupts or skips is not retried until the next
night. On a primary with a replica, the replica reconnects by itself: never promote it
during a drill.

Before, run these one at a time.

```bash
cd /opt/hrserv
```

Must print nothing. Do not reboot on an error:

```bash
scripts/configure_pg_hba.sh --check
```

Must print the role file of this node. Keep the `grep`: a script from before `--print-role`
ignores the argument and restarts the stack (§"This node's role"). No output means that
older script: stop.

```bash
grep -q -- --print-role deploy/launchd/bin/hrserv-up.sh && deploy/launchd/bin/hrserv-up.sh --print-role
```

Note every Colima profile that is running, co-tenants' included: each must be running
again afterwards. It lists only profiles in the operator's default Colima home, so a
co-tenant that keeps its VM elsewhere is not shown.

```bash
colima list
```

Note the context (the boot must not change it) and the time (the boot's log line must be
later), then reboot:

```bash
docker context show
```

```bash
date
```

```bash
sudo reboot
```

Wait until you can ssh back in (over Tailscale — that working at all is already half the
test), **and then a full minute more**: checks run sooner catch the boot half way, with the
job still `running`, only Postgres listed and Cloudflare answering `error code: 1033`. If
ssh is not back after 10 minutes, this is no longer a drill: tell the owner. The Mac then
needs someone at its console, and no runbook covers that yet; the triage order in
`docs/OPERATIONS.md` applies once you have a shell. Promoting the replica is the owner's
decision alone (`docs/FAILOVER.md`).

Comment lines below are for reading: zsh without `interactivecomments` (its default) runs
them as commands, which fail harmlessly. Every real command still runs.

```bash
cd /opt/hrserv
launchctl print system/com.hrfunc.colima | grep -E 'state|last exit code'
colima list
# want: state = running, and `default` Running. The first alone is weak: it can stay
# "running" for a minute, or for good after repeated crashes, with the VM down.

launchctl print system/com.hrfunc.hrserv | grep -E 'state|last exit code'
# want: state = not running, last exit code = 0 (oneshot, already exited).
# On its own this is weak: it does not say which role file the script started.

grep 'role file' logs/launchd-hrserv.log | tail -2
# want: a line dated after the time noted above, naming the role file of this node. The
# script checks the replication rule before it logs this, so it also shows that check passed.

tail -40 logs/launchd-colima.log logs/launchd-hrserv.log
# want in colima log:  "tailnet IP 100.x.y.z assigned; starting colima"
# want in hrserv log:  "compose up -d", then "stack is up:" dated after the time noted
# above, and a table of all three containers (hrserv may still say "health: starting")

dc ps
# want: postgres and hrserv healthy, cloudflared up

curl -sS https://api.hrfunc.org/healthz
# primary only: the tunnel reaches the primary. want: "status":"ok" and "node_role":"primary".
# On a replica run the dc exec call under Quick health check in docs/OPERATIONS.md instead
# and want "node_role":"replica".

docker context show
# want: the same context as before the reboot (co-tenancy rule, item 4 above)
```

Two minutes after ssh came back, check that every profile that was running before the
reboot is running again:

```bash
colima list
```

HRServ passing is not enough: on 2026-12-30 it passed this drill while a co-tenant's VM
stayed down. If a profile that was running is not, tell the owner. Don't start or stop it:
HRServ never starts, stops or deletes a profile it didn't create (item 4 above).

On a primary with a replica, also check the replica came back and can still reach it:

```bash
dc exec -T postgres psql -U postgres -d hrserv -c "SELECT application_name, state, sent_lsn, replay_lsn FROM pg_stat_replication"
# want: one row, state = streaming (give it a minute or two)

tailscale serve status
# want: the entry for port 5432, forwarding to tcp://127.0.0.1:15432, is still there
```

Run the drill at least twice in a row — the 2026-05-16 class of bug
(races) doesn't always fire on the first boot. Run it again after any change to the boot
scripts, the plists or the role files' mounts.

## This node's role

Which compose file the node boots from, and so which data volume, is one line in
`~/.hrserv/node.env` in the operator's home:

```
COMPOSE_ROLE_FILE=docker-compose.primary.yml
```

Use `docker-compose.primary.yml` on a node set up as a primary and
`docker-compose.replica.yml` on every other node, a promoted replica included. The file
is outside the repository on purpose: no pull, checkout or reset can change it. It is the
launchd counterpart of the systemd drop-in in `deploy/hrserv.service`.

Two things can still put a node on the wrong database:

- **A checkout older than this mechanism.** The script from before it ignores the file and
  boots the replica file. Never move `/opt/hrserv` back to such a commit; to run older code,
  roll back the image instead (`hrserv:before-NN`). The same holds for a commit from before
  `docker/postgres/node/` existed: its `pg_hba.conf` is a placeholder Postgres refuses to
  start on.
- **The `dc` alias.** It names its compose file separately. `type dc` and
  `~/.hrserv/node.env` must name the same role file; nothing enforces it.

To see which file the node would boot from, without changing anything:

```bash
cd /opt/hrserv
grep -q -- --print-role deploy/launchd/bin/hrserv-up.sh && deploy/launchd/bin/hrserv-up.sh --print-role
```

Always use this guarded form. It prints nothing when the script on disk is the older one,
which ignores its arguments and **restarts the stack** if run.

**There is no default.** Without the file, or with anything else in that line,
`bin/hrserv-up.sh` logs an error to `logs/launchd-hrserv.log` and stops before it touches
Docker, and `install.sh` refuses to install. At boot that means:

- Docker's own restart policy brings back the containers that ran before, on the same
  volume, but without the clean down and up this script exists to provide.
- launchd runs the script again every 30 seconds, logging the error each time. `/healthz`
  usually stays green, so no uptime alert fires:
  `launchctl print system/com.hrfunc.hrserv | grep 'last exit code'` shows it.
- **Writing a valid file while it is retrying restarts the stack within 30 seconds, in the
  role you wrote.** Check which role the node should have before you write it.

### Moving a node whose role is still an edit of the script

A Mac set up before `node.env` existed has its role as an uncommitted edit of
`bin/hrserv-up.sh`. Nothing below restarts the stack, and at no point is the script on
disk without the right role.

1. See what the node runs as now, and what is edited locally:
   ```bash
   cd /opt/hrserv
   grep '^COMPOSE_ROLE_FILE' deploy/launchd/bin/hrserv-up.sh
   type dc
   git status --short
   git diff deploy/launchd/bin/hrserv-up.sh
   ```
   The grep and the alias must name the same role file. The diff must be the role line and
   nothing else; if it holds more, stop and keep a copy of it first. `git status` may also
   show `docker/postgres/pg_hba.conf` (that node's replication rule, from before it moved to
   its own file: `docs/OPERATIONS.md`): leave it alone. Don't stash or
   discard anything.
2. Write that same role where the new script reads it. The old script ignores this file,
   so this changes nothing yet:
   ```bash
   mkdir -p ~/.hrserv
   echo 'COMPOSE_ROLE_FILE=docker-compose.primary.yml' > ~/.hrserv/node.env
   cat ~/.hrserv/node.env
   ```
   (On a node that step 1 showed as a replica, write `docker-compose.replica.yml`.)
3. Fetch, and check that `main` has the new script. This touches no file in the checkout:
   ```bash
   git fetch origin main
   git show origin/main:deploy/launchd/bin/hrserv-up.sh | grep -c -- --print-role
   ```
   If that prints 0, stop: `main` does not have this change yet.
4. Replace the edited script with the new one in a single step, and check it reads the
   role from step 1:
   ```bash
   git checkout origin/main -- deploy/launchd/bin/hrserv-up.sh
   grep -q -- --print-role deploy/launchd/bin/hrserv-up.sh && deploy/launchd/bin/hrserv-up.sh --print-role
   ```
   It must print the role file from step 1. If it prints an error instead, fix
   `~/.hrserv/node.env` now.
5. Bring the rest of the checkout up to date:
   ```bash
   git merge --ff-only origin/main
   git status --short
   ```
   If the merge is refused, the node is still safe: the new script and its role file are
   both in place. Sort out what it names and run it again.
6. Carry on with the deploy as usual (`dc build hrserv`, `dc up -d`).
7. The boot path is only proven by a reboot: run the drill in §Verify when convenient, and
   check `launchctl print system/com.hrfunc.hrserv | grep 'last exit code'` says 0.

Until that drill has passed twice in a row, track it in `docs/FOLLOWUPS.md` (add an entry if
this node has none). This section stays for any Mac still set up the old way.

## Troubleshooting

- **Re-run the stack bringup NOW** (disruptive, kills in-flight requests —
  the `systemctl restart hrserv` analogue). It starts the compose file named in
  `~/.hrserv/node.env`, so check that first with the guarded command in §"This node's
  role": the wrong role file starts another database and refuses every upload. If that
  command prints nothing, the script is the older one: its role is whatever is inside it,
  the replica file unless edited. Stop and tell the owner before restarting.
  `sudo launchctl kickstart -k system/com.hrfunc.hrserv`
- **Restart the Colima VM**, or start it after a `colima stop`. Ask the owner first: every
  container in the VM restarts, a co-tenant's included, and this node is down until its stack
  is back. Check the role, as above, and check that `colima list` does not say `Broken` for
  `default`; if it does, stop and tell the owner.
  ```bash
  launchctl print system/com.hrfunc.colima > /dev/null && colima stop && sudo launchctl kickstart -k system/com.hrfunc.colima
  ```
  If it says the service could not be found, the daemon is not loaded (it is from the first
  reboot after `install.sh`) and nothing was stopped: run
  `colima stop && colima start --activate=false`, then `dc up -d`.

  The `-k` is required. The `colima start --foreground` process that launchd runs stays alive
  for up to a minute after a `colima stop`, and until it ends a plain `kickstart` does nothing
  (uploads were down 7 minutes on 2026-12-31, when it never ended).

  Wait until `/opt/hrserv/logs/launchd-colima.log` ends with a new "keeping Colima in the
  foreground" line; `Running` in `colima list` comes earlier, before Docker is ready. Then
  bring the stack up with the `com.hrfunc.hrserv` command above and check `/healthz` with the
  `dc exec` command in `docs/OPERATIONS.md` §"Quick health check". On the primary the public
  address must answer 200 too, because only that goes through the tunnel. On a replica it says
  nothing: it always reaches the primary.
- **The VM stopped by itself**: `colima-up.sh` checks it every 15 seconds. About 45 seconds
  after it dies, the script ends colima with an error and launchd starts the VM again. The
  containers come back with it, but without the clean `down`/`up` of a boot. That worked in the
  one crash drill so far (`docs/FOLLOWUPS.md`, "The Mac's VM watcher"). Check `/healthz` all the
  same, and if it is not 200, bring the stack up with the `com.hrfunc.hrserv` command above.
  Lima's last log lines are kept in `logs/vm-death-<time>.log`:
  read them, because each death cuts Postgres off mid-write. The owner is alerted each time, if
  `~/.hrserv/vm.env` is set up (`docs/MONITORING.md` §"Mac VM alert"). If it dies a fourth
  time within an hour, the script leaves the VM down and logs "needs a person"; restart it as above once you know why.
  A `colima stop` is not a death: the VM stays down and the job ends. A `colima start` by hand
  is not watched: use the command above instead. With a Lima older than 2.2.1, a VM whose host
  agent was killed also counts as stopped on purpose and stays down.
- **`colima-up.sh` logs "needs a person" or "leaving everything alone"**: Lima's saved state
  disagrees with what is running, and the script could not prove the VM is down. It never
  forces a stop, because that kills whatever program now has the saved PID. Tell the owner.
  Check what each PID in `~/.colima/_lima/colima/vz.pid` and `ha.pid` is
  (`ps -ww -o command= -p PID`) before changing anything. An empty file names nothing: if no
  `limactl hostagent` process names this VM's folder, it can be moved away.
- **`hrserv-up.sh` logs "replication rule is missing or malformed"**: the boot script
  checks `docker/postgres/node/pg_hba.conf` before it touches Docker, and launchd retries
  every 30 seconds. See `docs/OPERATIONS.md` §"Check a node's replication rule". Writing a
  valid rule while it is retrying restarts the stack within 30 seconds.
- **colima daemon flapping**: `tail -f /opt/hrserv/logs/launchd-colima.log`.
  A repeating "waiting for tailnet IP" → exit 1 → 30s retry loop means
  tailscaled isn't assigning the IP: `sudo brew services info tailscale`,
  `tailscale status`. Key expired? (admin console)
- **hrserv oneshot failed** (`last exit code` ≠ 0): the log says whether it
  timed out waiting for dockerd (Colima problem — look one layer down) or
  compose itself failed (look at `dc logs`).
- **Everything up but peers can't reach Postgres**: expected as a replica
  (5432 is loopback-only on macOS). See next section before exposing it.

## Postgres over the tailnet on macOS

A **replica** only dials *out* to the primary — it needs no inbound 5432, so
the loopback bind is complete as-is.

When this node is **promoted to primary** and a peer must replicate *from*
it, expose 5432 tailnet-only via Tailscale's TCP proxy (persists across
reboots in tailscaled state; one-time):

```bash
tailscale serve --bg --tcp 5432 tcp://127.0.0.1:15432
tailscale serve status
```

Proxied traffic reaches Postgres from Docker's gateway address, NOT the peer's tailnet IP, so
the usual `<peer-ip>/32` rule never matches. Run `scripts/configure_pg_hba.sh --docker-range`,
which allows `172.16.0.0/12`, and reload Postgres. Postgres then can't tell which tailnet device is connecting. The
host bind is loopback-only and `tailscale serve` accepts tailnet traffic only, so the tailnet and
the `replicator` password are what protect it. Full steps: `docs/NEW_NODE_SETUP.md` Step 4.

## Files

- `com.hrfunc.colima.plist` / `com.hrfunc.hrserv.plist` — daemon definitions
  (repo copies keep the `REPLACE_WITH_OPERATOR_USER` placeholder; the
  installer renders it)
- `com.hrfunc.backup.plist` — runs `scripts/backup.sh` nightly; installed only where
  `~/.hrserv/backup.env` exists, i.e. on the primary (`docs/BACKUP_RESTORE.md`)
- `bin/colima-up.sh` — tailnet wait + `colima start --foreground --activate=false`
- `bin/hrserv-up.sh` — dockerd wait + clean `compose down && up -d`; the role
  compose file comes from `~/.hrserv/node.env` (§"This node's role").
  Leave it alone after a promotion: the other file has a different data volume
  (`docs/FAILOVER.md` §"The one rule"). Never run a role file on macOS without
  the override
- `install.sh` — precondition checks (incl. a merged compose-config dry run,
  which also pins compose ≥ 2.24 for `!override`) + render + lint + install

Logs under `/opt/hrserv/logs/` grow unbounded by default; if the box runs
for months, add a rotation entry, e.g. `/etc/newsyslog.d/hrserv.conf`:
`/opt/hrserv/logs/*.log <operator>:staff 644 5 1024 * J`

CI validates these statically (`tests/test_deploy_artifacts.py`): plists
parse and reference scripts that exist, scripts pass `bash -n`, the compose
override actually overrides the tailnet bind. The reboot drill is the real
integration test.
