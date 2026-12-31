# HRServ — deferred follow-ups

Issues surfaced during the bootstrap pre-push review that we intentionally
shipped instead of fixing immediately. Each one has an explicit "do this
when…" resolution moment so they don't slip.

The AGENTS.md rule is no band-aids without a planned fix moment — this file
*is* the planned-fix-moment record. Anything not listed here should be
fixed-at-root, not deferred.

## The Mac's new boot script has not been through a reboot

**Where:** `deploy/launchd/bin/hrserv-up.sh` and `~/.hrserv/node.env` on big-mac-mini.

**Symptom:** The role moved out of the script into `~/.hrserv/node.env` on 2026-12-30, and
`--print-role` printed the primary file there that day. launchd has not yet run the new script at boot, so
the boot path itself is unproven.

**Why deferred:** A reboot stops uploads for a few minutes and restarts Colima, which a
co-tenant on that host also uses. The owner picks the time.

**Resolve when:** the drill in `deploy/launchd/README.md` §"Verify with a deliberate reboot"
has passed twice in a row. After each reboot, `logs/launchd-hrserv.log` must show a line
dated after it with `role file: docker-compose.primary.yml`, `launchctl print
system/com.hrfunc.hrserv | grep 'last exit code'` must say 0, and `/healthz` must report
`"node_role":"primary"`. The exit code alone proves nothing: it is 0 today, from the last
boot under the old script. Move the node's replication rule first (next entry), so the
drill also proves the boot script's check of it; `scripts/configure_pg_hba.sh --check` must
pass before each reboot. Then delete this entry.

## Nodes whose replication rule is still an edit of `pg_hba.conf`

**Where:** `docker/postgres/pg_hba.conf` as checked out on big-mac-mini and on jib-jab.

**Symptom:** A node's replication rule now lives in `docker/postgres/node/pg_hba.conf`,
which git ignores and the tracked `pg_hba.conf` includes. A node set up before that has the
rule as an uncommitted edit of the tracked file instead. Its next pull stops on that file,
and git suggests committing or stashing it. A commit would publish the node's rule in a
public repository. A stash or discard leaves the node with no rule file at all, and
Postgres then refuses to start at its next restart.

**Why deferred:** Moving the production primary restarts its Postgres twice, a few seconds
each, which the owner does by hand at a quiet time. jib-jab has no running stack, so it
moves without a restart, before it is seeded.

**Resolve when:** before the next pull on either node, and before the first replica is
seeded. Follow `docs/OPERATIONS.md` §"Moving a node whose replication rule is an edit of
`pg_hba.conf`" on each. A node is done when `scripts/configure_pg_hba.sh --check` passes
there and `git status --short docker/postgres/pg_hba.conf` prints nothing. When both are, delete this entry and the
"A node has not moved" part of the rule in `AGENTS.md`.

## Nothing checks a node's replication rule between boots

**Where:** `docker/postgres/node/pg_hba.conf`; `scripts/configure_pg_hba.sh --check`.

**Symptom:** The rule file is ignored by git, so a line added to it by hand shows in no
diff. Postgres loads it at the next reload or restart. `--check` refuses such a file, but
only the boot scripts and the installer run it, and at boot it reports the file without
stopping Postgres loading it: Docker's restart policy starts the containers first. A rule
added by hand can therefore be in force until someone runs the check.

**Why deferred:** Whoever can edit that file can already read `docker/.env` and the
database, so this is detection, not a boundary. Stopping the stack on a bad file would take
the primary down for a stray blank line (owner's decision, 2026-12-30: report only).

**Resolve when:** a recurring job a person hears from exists to carry it. The nightly
backup and its heartbeat are the obvious one: run `--check` there and fail the heartbeat.

## A Mac replica has no replication heartbeat

**Where:** `scripts/check_replica.sh` runs from cron; macOS nodes use `deploy/launchd/`.

**Symptom:** After a failover from a Mac primary, the Mac comes back as the replica. Nothing
would then alert when its copy stops updating.

**Why deferred:** The first replica runs Linux, and the job can't be tried on a Mac that is the
primary.

**Resolve when:** a Mac is first set up as a replica. Fix: a launchd job like
`com.hrfunc.backup.plist`, every 5 minutes, installed only where `~/.hrserv/replica.env` exists.

## The replica has not been through a reboot

**Where:** `hrserv.service` and its drop-in `hrserv.service.d/role.conf` on jib-jab.

**Symptom:** The unit was installed and enabled on 2026-12-30, after the stack had been started
by hand. It has not yet brought the replica up at boot.

**Why deferred:** A reboot also restarts the other services on that machine, so the owner picks
the time.

**Resolve when:** two reboots in a row (`uptime -s`) have passed all of these, with nobody
touching the node:

- `systemctl is-active hrserv` says `active`; wait while it says `activating`. `failed` counts
  as a failure even if the containers run, because Docker restarts them by itself.
- `dc ps` shows all three containers up, and `postgres` and `hrserv` healthy.
- The `/healthz` call in `docs/NEW_NODE_SETUP.md` Step 11 answers `"status":"ok"` and
  `"node_role":"replica"`.
- `scripts/check_replica.sh` prints nothing and exits 0.
- `docker inspect -f '{{range .Mounts}}{{.Name}} {{end}}' hrserv-postgres-1` names
  `hrserv_pg_data_replica`. (Never without `-f`: the full output holds the passwords.)

Then delete this entry.

## No external monitor on the replica's `/healthz`

**Where:** `hrserv-1.hrfunc.org`; `docs/MONITORING.md` §"Per-node monitors".

**Symptom:** jib-jab's tunnel has a route for that name, but the name has no DNS record, so no
monitor can reach it. The heartbeat covers replication and a dead machine, but not a broken
HRServ app or tunnel there, which would show up only during a failover.

**Why deferred:** It needs the Cloudflare and UptimeRobot dashboards, which the owner uses.

**Resolve when:** a proxied CNAME for `hrserv-1` points at that tunnel's
`<uuid>.cfargotunnel.com`, `curl -sS https://hrserv-1.hrfunc.org/healthz` answers
`"node_role":"replica"`, and an email-only monitor watches it. Then update the sentence in
`docs/MONITORING.md` and the monitoring one in the README, and delete this entry.

## The old primary's volume is still on jib-jab

**Where:** the Docker volume `hrserv_pg_data_primary` on jib-jab.

**Symptom:** It holds the database from before the July 2026 move. Starting
`docker-compose.primary.yml` there would start it as a primary, and it may look healthy.

**Why deferred:** It is the original of data that exists otherwise only in the owner's dumps
from 2026-12-30 (not the older one in `/var/backups/legacy-hrfuncdb/`, which is another
database). It costs almost no disk.

**Resolve when:** the replica has passed its reboots and the owner has confirmed that the dumps,
which restored cleanly in a test, are enough. Then remove that one volume by name, never with
`down -v`, **on jib-jab only: on big-mac-mini the same name is the live database.** Check
`hostname` first. Delete this entry and the warning in `docs/FAILOVER.md`.

## Postgres bridge IP range broadened beyond docker default

**Where:** `docker/postgres/pg_hba.conf`

**Symptom:** The `hrserv` app-user rule allows `172.16.0.0/12`. Docker's
default bridge gateway picks an address in that range, but some custom
networks could land outside it.

**Why deferred:** Narrower rules require knowing the exact compose network
CIDR, which Docker assigns dynamically. Tightening would require pinning the
network CIDR in compose, which constrains hosting flexibility.

**Resolve when:** the compose stack picks an explicit CIDR for production, or
if a real "hrserv app can't reach postgres" incident reveals a different
range. Both are easy to fix in pg_hba.conf after the fact.

---

# Added 2026-05-12 — surfaced by Phase 2b parallel reviews

## External monitoring / alerting on /healthz

**Status:** Per the README, UptimeRobot → Pushover watches `/healthz` since
2026-07-15.

**Still open:** the production monitor should match `"node_role":"primary"`, not just
`"status":"ok"`. A healthy replica answers `ok` while refusing every upload, so the check
would stay green if the hostname ever pointed at one. See `docs/MONITORING.md`.

**Resolve when:** next time anyone opens the UptimeRobot dashboard (5 minutes).

## Tailscale SSH can let the primary into its backup peers

**Where:** both backup peers run Tailscale SSH on port 22 of their tailnet address.

**Symptom:** The write-only backup key limits only the real sshd (port 2222). On port 22,
Tailscale recognizes the primary as one of the owner's machines and offers a full login once
someone approves it in a browser; an approval lasts 12 hours by default. Someone who took over
the primary, and got one approved, could delete the whole backup history on both peers.

**Why deferred:** It needs a compromised primary and a mistaken approval. Neither fix is quick:
Tailscale's SSH rules can't name a single machine, only users, groups and tags, and turning
Tailscale SSH off on a peer locks the owner out until their own key works on its real sshd.

**Resolve when:** the peers are next reconfigured, at the latest when they become replicas.
Either get the owner's key working on port 2222 and run `sudo tailscale set --ssh=false` on each
peer (check first which other projects log in that way), or tag the primary so the SSH rule no
longer covers it. Then confirm from the primary that port 22 is refused.

## Nothing limits how much a primary can send to a backup peer

**Where:** `incoming/` on each peer (`docs/BACKUP_RESTORE.md` §Setup, step 2).

**Symptom:** Someone who took over the primary could fill a peer's disk. The peers also run
other projects, which would go down with it. They could spoil the newest dump too, until the
peer's hourly job files it away.

**Why deferred:** It needs a compromised primary, and dumps are far smaller than the peers'
free space.

**Resolve when:** a peer has less than 100 GB free, or the primary starts running anything
less trusted. Fix sketch: a filesystem quota, or a separate small volume for `incoming/`.

## Render dashboard config drift

**Where:** Cloudflare Access apps + tunnel + DNS records, plus Render
env vars. All live outside the repo.

**Symptom:** Phase 2b debug revealed two specific cases: (a) Access apps
shipped with 0 policies attached → 302-redirect-to-login for all traffic,
(b) the frontend's API key variable on Render contained the wrong value (the CF
Access Client Secret pasted into the wrong slot) → 401 on every shadow
forward. Both invisible until someone uploaded. (Shadow forwarding is gone, so
these now hit real uploads. Both fail them visibly: hrfunc-web reports success only
when HRServ confirms the stored row, and never follows a redirect.)

**Why deferred:** No code path can detect dashboard drift directly. The
startup warning in hrfunc-web catches the missing-key case; the rest
requires manual audit.

**Resolve when:** quarterly. Add to operator calendar: open Cloudflare
dashboard, verify both Access apps show "Policies assigned: 1"; verify
tunnel UUID matches; verify Render env vars by name (don't need values).

## A resubmitted upload can be stored twice

**Where:** `hrfunc-web/app.py`, `upload_json` (two 10-second attempts, same name and bytes).

**Symptom:** hrfunc-web sends a timed-out forward once more under the same
`stored_filename`, which HRServ answers with the row it already has. If HRServ stores the
upload but both attempts time out, or the answer is lost another way (a connection reset, a
gateway error, a 503 on the second attempt), the researcher sees a failure and submits again
under a new name, and the submission is stored twice. Not seen in production.

**Why deferred:** It needs HRServ to be slow for 20 seconds or an answer lost in transit, and
a duplicate is easier to repair than a loss.

**Resolve when:** duplicates appear: same study and nearly the same `size_bytes`, minutes
apart. `content_sha256` won't match, because each submission carries its own name and time.

## A burst of uploads larger than the pool is turned away

**Where:** `hrserv/config.py:db_pool_max_size=8`, `hrserv/db.py:ACQUIRE_TIMEOUT_SECONDS`.

**Symptom:** With more than 8 uploads in flight, the ninth waits up to 2 seconds for a
database connection (twice per upload at most) and is then answered 503 "Server is busy".
Nothing is lost, and the researcher retries, but a bulk-upload tool would see many of those.

**Why deferred:** Uploads are sparse today, and failing fast is the right answer to a
burst the frontend would otherwise time out on.

**Resolve when:** before adding any feature that sends uploads in bulk. Fix: raise the
pool size together with the worker count (see "Re-enable multi-worker uvicorn").

## Postgres role over-privileged

**Where:** `docker/postgres/initdb/01-create-roles.sh:19-20`.

**Symptom:** The `hrserv` app role has `ALL PRIVILEGES ON DATABASE` +
`CREATE ON SCHEMA public`, meaning the app could DROP its own tables if
the code ever issued such a statement.

**Why deferred:** No SQL-injection surface today (everything is parameterized
via asyncpg). Principle-of-least-privilege violation but not currently
reachable.

**Resolve when:** before public read endpoints expose any user-controlled
query parameter. Fix: split into `hrserv_owner` (for migrations) and
`hrserv_app` (only `SELECT, INSERT, UPDATE` on specific tables).

## No CSRF token on /upload_json (frontend)

**Where:** `hrfunc-web/templates/hrf_upload.html` + `app.py /upload_json`.

**Symptom:** Any cross-origin page can autosubmit a multipart form to
hrfunc.org's upload endpoint via a victim's browser. Impact is bounded —
the action requires a valid `x-api-key` (server-side env var, not user-
provided) but does NOT require user credentials. So an attacker can
*trigger* an upload with arbitrary content (including spam to
`send_confirmation_email`).

**Why deferred:** Low real impact (upload action is "submit research
data", not "delete account"). 5s session rate-limit mitigates spam.

**Resolve when:** any real abuse is observed, or before the frontend gains
authenticated user accounts. Fix: Flask-WTF CSRFProtect.

## Mac local DNS resolver caches NXDOMAIN aggressively

**Where:** Operator's Mac, not server-side.

**Symptom:** Home router DNS caches the pre-Cloudflare NXDOMAIN for
api.hrfunc.org for ~15-60 minutes. Even after Cloudflare DNS is correct,
`dig api.hrfunc.org` from the Mac returns no answer. Workaround used
during Phase 2a:
`curl --resolve api.hrfunc.org:443:172.67.X.Y https://api.hrfunc.org/...`

**Why deferred:** Operator-side workstation issue, not server. Production
frontend traffic from Render uses public DNS, not affected.

**Resolve when:** Whenever the operator gets annoyed enough to point Mac's
network preferences at 1.1.1.1 instead of the home router. Documented in
`docs/PHASE_2A_HRSERV1_SETUP.md` Step 9 for future operators.

## Legacy host Postgres 17 data dir still present

**Where:** `/var/lib/postgresql/17/` on jib-jab.

**Symptom:** Pre-HRServ Postgres 17 install was stopped + disabled during
Phase 2a Step 0a; data dir left on disk (~tens of MB). Safety dump at
`/var/backups/legacy-hrfuncdb/`. Not blocking but consumes disk.

**Why deferred:** Cheap to leave; protects against an "oh wait we did
need that" moment. Cost is ~30 MB.

**Resolve when:** After Phase 2c is stable and the legacy backend is
genuinely retired. Delete with `sudo apt-get purge postgresql-17` + clear
data dir. Verify safety dump still exists at
`/var/backups/legacy-hrfuncdb/` first.

## Dead `rmdig` nginx upstream block on jib-jab

**Where:** nginx config on jib-jab (currently outside this repo).

**Symptom:** A `proxy_pass http://unix:/run/rmdig/rmdig.sock/` upstream
block exists for a defunct project. Doesn't affect HRServ — purely
janitorial.

**Why deferred:** Cleaning up the nginx config touches the old Flask
service too; safer to wait until cutover when we'd retire the whole
Flask block anyway.

**Resolve when:** Post-cutover when the old Flask service is retired and
nginx config gets cleaned up in one sweep.

---

# Added 2026-05-15 — surfaced by the reboot-resilience root-cause review

## Re-enable multi-worker uvicorn when user count justifies it

**Where:** `docker/Dockerfile` CMD — currently `--workers 1`.

**Symptom (today, none):** We're running a single uvicorn worker per the
reboot-resilience fix. uvicorn's two-worker master had known partial-
startup edge cases (one worker's lifespan succeeds while another's fails
with no clear logs), and HRF upload volume is tiny — sparse academic
submissions, not bursty traffic. Single worker is more deterministic and
easier to debug.

**Why deferred:** Performance is a non-issue at today's load. The point
of `--workers 1` is *startup determinism*, not throughput. We pay the
performance cost only if traffic actually grows beyond one worker's
capacity.

**Resolve when:** ANY of the following triggers fire:

1. **Sustained request rate exceeds ~5/sec** for more than a minute.
   Check via `dc logs hrserv | grep -c "POST /upload_json" && date` over
   a window. At our latency (~200ms per request including the
   Postgres roundtrip), 5 req/sec saturates a single worker.
2. **A bulk-upload feature is introduced** (e.g., a "submit batch of HRFs"
   UI in hrfunc-web, or scripted ingestion from a research collaborator
   processing many sessions). Any feature that could plausibly generate
   parallel uploads is a trigger.
3. **HRServ becomes the entry point for read endpoints** (per
   BOOTSTRAP.md "future read endpoints"). Read traffic patterns are
   typically more concurrent than write; multiple workers become useful.
4. **You observe `slow_request` patterns** in logs where a long-running
   request blocks subsequent ones — that's worker exhaustion, and the
   fix is more workers (or async-only request handling end-to-end).

**Fix sketch when the trigger fires:**

- Update `docker/Dockerfile`: switch `--workers 1` → `--workers 2` (or
  more, but probably no more than `2 * CPU_cores + 1` per gunicorn
  conventions; on jib-jab that's likely 4-8).
- Either pin uvicorn to a version with clean multi-worker lifespan
  semantics, OR switch to gunicorn + uvicorn workers (industry standard
  for prod Python ASGI). Gunicorn handles worker lifecycle more
  predictably.
  - If switching to gunicorn: add `gunicorn` to `pyproject.toml`
    dependencies, change CMD to
    `gunicorn hrserv.main:create_app --factory --bind 0.0.0.0:8000
    --worker-class uvicorn.workers.UvicornWorker --workers 4
    --timeout 60 --graceful-timeout 30`.
- Test under sustained load before merge (locally with `hey` or `wrk`
  against a docker-compose.test setup).
- Make sure the connection pool's `max_size` is bumped proportionally:
  `db_pool_max_size` should be >= `workers * 4` so each worker has
  multiple connections available without contention.
- Re-test the boot-resilience scenario — the multi-worker lifespan race
  could come back. Verify with an intentional Postgres-not-ready start.

**Note on `--reload` and dev:** None of this affects local development.
`uv run uvicorn hrserv.main:create_app --factory --reload` is single-
worker anyway. The change is production-only.

## Boot-resilience: monitor for "all retries exhausted" log line

**Where:** `hrserv/db.py` `create_pool_with_retry`.

**Symptom (today, none):** The retry loop logs WARNING per failed
attempt and ERROR if it exhausts all retries before raising. If the
ERROR ever fires in production, it means create_pool failed for ~2
minutes straight — which is a real outage worth alerting on.

**Why deferred:** No external alerting / log-monitoring beyond
UptimeRobot today. UptimeRobot will catch the symptom (`/healthz` down
for ~2 min) but won't tell us why.

**Resolve when:** Setting up structured log shipping / alerting (Phase
2c or later). Add a specific alert rule for the ERROR log line:
`grep -E "create_pool failed after.*attempts"`.

## Mac Mini (hrserv-2) launchd boot orchestration

**Where:** The Mac Mini (`big-mac-mini`, arrived July 2026, Phase 2c+).

**Status 2026-07-15 (evening):** Live in production — big-mac-mini runs the
boot chain as the PRIMARY after the same-day cutover. Reboot drills passed
in replica role and (post self-heal fix) in primary role; nine distinct
bring-up failures were caught and fixed at the root (buildx, port
co-tenancy, VM mounts, YAML-null tilde, pg_hba placeholder, initdb env +
wiring, stale Lima state, LIMA_HOME). Wanted before closing: one more
consecutive hands-free pass on the final (primary) configuration.

Original draft scope: `deploy/launchd/` (README, two
LaunchDaemon plists, boot scripts, installer) plus
`docker/docker-compose.macos.yml` and `docs/NEW_NODE_SETUP.md` Step 9.5-mac.
Design differs from the original sketch: Colima instead of Docker Desktop
(no GUI login session needed), a poll-for-specific-tailnet-IP loop inside
the colima daemon's wrapper script instead of a separate
wait-for-tailscale plist (launchd has no unit ordering, so a second plist
couldn't gate the first anyway), and a loopback Postgres bind because the
tailnet IP doesn't exist inside Colima's VM.

**Why deferred (original):** The current boot chain is Debian/Linux-specific —
`hrserv.service` (systemd unit), `wait-for-tailscale.conf` (systemd
drop-in), and `chmod -x /etc/wpa_supplicant/ifupdown.sh` (Debian
ifupdown). macOS uses launchd and doesn't have any of those.

**Resolve when:** the reboot drill in `deploy/launchd/README.md` §Verify
passes twice consecutively on the Mac Mini. Until then the draft is
UNVALIDATED on real hardware.

## cloudflared boot race audit

**Where:** `docker/docker-compose.primary.yml` cloudflared container.

**Symptom (today, none observed):** Cloudflared dials out over the
host's default route (not Tailscale), so it doesn't share the
tailscale-IP-not-yet-assigned race. But it `depends_on: hrserv` in
compose, which is up-time-only ordering — if hrserv is slow to come up
and cloudflared starts in parallel, cloudflared retries the upstream
connection until hrserv is healthy. Worth verifying this retry loop is
real and doesn't have an inverse race that would manifest only at boot.

**Why deferred:** No observed failure mode. The wait-for-tailscale fix
on docker.service applies to the daemon, so cloudflared also benefits
from waiting for tailscale before starting — but the question is
specifically about hrserv-becoming-healthy timing for cloudflared.

**Resolve when:** Investigate after the next clean reboot — run
`docker compose logs cloudflared --since 2m` and look for any
"connection refused" / "no such host" lines during boot.

## replica.conf's primary_conninfo env-expansion comment is false

**Where:** `docker/postgres/replica.conf:5-6` and the `primary_conninfo`
line below it.

**Symptom:** The comment claims "Postgres 16 supports environment
expansion" — PostgreSQL does not expand env vars in .conf files, on any
version. The `${PRIMARY_TAILSCALE_IP}`/`${REPLICATOR_PASSWORD}` in that
`primary_conninfo` are literal text. Nothing breaks today: the value is
only consulted in standby mode, and the Phase C bootstrap
(`pg_basebackup -R`, NEW_NODE_SETUP Step 6) writes the real conninfo into
`postgresql.auto.conf`, which is read after postgresql.conf and wins. But
if anyone ever removes auto.conf "to clean up," the standby silently tries
to dial a host literally named `${PRIMARY_TAILSCALE_IP}`.

**Why deferred:** Found 2026-07-15 while diagnosing the Mini's pg_hba
crash-loop; fixing it means deciding the intended mechanism (delete the
misleading line and rely on `-R`'s auto.conf, or template the file at
deploy time), which deserves its own moment — not a drive-by during
boot-chain work.

**Resolve when:** Phase C, when the Mini is seeded via `pg_basebackup -R` —
verify where `primary_conninfo` actually ends up, then delete the false
comment and the dead line (or replace with a pointer to auto.conf).
