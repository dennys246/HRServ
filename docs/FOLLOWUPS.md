# HRServ — deferred follow-ups

Issues surfaced during the bootstrap pre-push review that we intentionally
shipped instead of fixing immediately. Each one has an explicit "do this
when…" resolution moment so they don't slip.

The AGENTS.md rule is no band-aids without a planned fix moment — this file
*is* the planned-fix-moment record. Anything not listed here should be
fixed-at-root, not deferred.

## Short or repeating outages on the primary alert nobody

**Where:** the UptimeRobot monitors in `docs/MONITORING.md`; all of them wait for two failed
checks in a row, 5 minutes apart.

**Symptom:** An outage on the primary shorter than 5 minutes alerts nobody, and one of 5 to
10 minutes alerts only if two checks land in it. A primary that fails in short spells, such
as a restart loop with healthy gaps, alerts only when two checks in a row happen to fail.
The only witness is a researcher whose upload fails. A Mac VM that dies is the exception: it
has its own alert (`docs/MONITORING.md` §"Mac VM alert"), set up on big-mac-mini. A crash of
the whole Mac that is over within 15 minutes does not trigger that one either.

**Why deferred:** The owner's decision, 2026-12-31: alerting on the first failed check could
page for any restart or a single busy moment. Nothing watches the primary's logs yet.

**Resolve when:** log alerting exists (see "Boot-resilience: monitor for "all retries
exhausted" log line" below), or a researcher reports a failed upload that no alert covered.

## The Mac's boot chain is unproven with nobody logged in, and after a power cut

**Where:** `deploy/launchd/` on big-mac-mini; `deploy/launchd/README.md` (design goal, "no
auto-login needed", `pmset autorestart 1`).

**Symptom:** Both drills on 2026-12-30 were `sudo reboot`, and after the second one the
login banner gave a console login in the same second the boot script logged its first
line. So two
things the README promises are untested on the current scripts: that the chain needs no
login session, and that the node returns by itself after losing power (auto-restart, then
an unclean Colima shutdown to recover from).

**Why deferred:** The first needs another outage of about two minutes, and the owner's
decision on whether the console login is intended. The second means cutting power to the
production primary, which risks more than it proves.

**Resolve when:** in two parts. (1) Login: the drill has passed once with nobody logged in
(`who | grep console` prints nothing before the checks); or, if the console login is to
stay, the README says so and drops "no auto-login needed". (2) Power: keep this entry, cut
down to this part, until the Mac has come back by itself from a real power loss, or from a
deliberate one while it is a replica. `pmset -g | grep autorestart` showing 1 is a
precondition, not the proof.

## The Mac's VM watcher has not been through a reboot drill

**Where:** `deploy/launchd/bin/colima-up.sh`; the drill in `deploy/launchd/README.md`.

**Symptom:** No Mac has been rebooted since the watcher was added. The crash drill passed on
big-mac-mini on 2027-01-01: the VM's host agent was killed with SIGKILL, the watcher noticed
after 35 seconds, and the public `/healthz` answered 200 after 56 seconds with nobody's help.
Postgres recovered with every row, and the replica was streaming again. healthchecks.io recorded
the failure and the recovery, but had no integration yet, so no message went out; after one was
added, a failure sent by hand and the next heartbeat both reached the owner's phone.

That was one crash, with no upload known to be running. The containers return through
`restart: unless-stopped`, without the clean `down`/`up` that `hrserv-up.sh` does at boot to
avoid a race with the network (`docs/OPERATIONS.md`, "Cloudflare 502 or 503 after a host
reboot"), so one pass does not rule that race out. Giving up at the fourth death in an hour is
tested only with a stand-in for colima. The watcher exists only because `colima start
--foreground` does not notice a dead VM; that is not reported to Colima yet.

**Why deferred:** A reboot also takes down a co-tenant's VM, which did not come back by itself on
2026-12-30. The drills wait until the co-tenant's fix for that is installed on the Mac.

**Resolve when:** in two parts. (1) Reboot: with the new script running, the reboot drill has
passed twice in a row. (2) Crash: keep this entry, cut down to this part, until a real VM death
has ended in a 200 from the public `/healthz` with nobody's help, or the owner accepts the one
drill as enough. Remove the watcher if Colima learns to notice a dead VM.

## A slow VM shutdown during a restart can leave the Mac's VM down

**Where:** the last line of `deploy/launchd/bin/colima-up.sh`; `ExitTimeOut` in its plist.

**Symptom:** If stopping the VM takes longer than 120 seconds, launchd kills colima and runs
the script again while the VM is still stopping. Colima then says "already running", exits 0,
and the VM finishes stopping with nothing left to start it. Found by reading the source, not
seen. It predates the VM watcher, which does not cover it.

**Why deferred:** A stop takes seconds today, and the fix needs the script to tell a VM that
is running from one that is on its way down.

**Resolve when:** a stop ever takes more than a minute, or the script is next changed.

## Lima trusts an old PID for its shared network

**Where:** the `BAND-AID` block in `deploy/launchd/bin/colima-up.sh`.

**Symptom:** Lima up to 2.3.2 believes `_networks/user-v2/usernet_user-v2.pid` after a reboot.
If macOS has given that PID to another program, no VM on the Mac can reach its network, and
none starts. The script removes the file when its PID is provably another program.

**Why deferred:** The real fix is Lima's: write that file with the boot record its other PID
files have had since 2.2.1. Reproduced with 2.2.1 and 2.3.2, and reported as
[lima-vm/lima#6112](https://github.com/lima-vm/lima/issues/6112).

**Resolve when:** a Lima release fixes it and every Mac node runs it. Remove the block and its
tests then.

## A Mac's VM can hang without being noticed on the Mac

**Where:** `watch_vm` in `deploy/launchd/bin/colima-up.sh`.

**Symptom:** The script restarts a VM that Lima reports `Stopped`. A VM that hangs, or that
macOS puts in an error state without ending it, can still be reported `Running`, and nothing
on the Mac acts; the VM's heartbeat goes on too. The UptimeRobot monitor on `/healthz` is what would notice on a primary.

**Why deferred:** Restarting a VM that may be alive could cut off a working Postgres, so it
needs a reliable test of "hung" first. Not seen so far.

**Resolve when:** it happens once, or the script is next changed.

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

## Nothing watches a node's disk

**Where:** `docs/MONITORING.md` §"Disk space on the primary"; the "Disk on the primary" row of
its thresholds table.

**Symptom:** The threshold (less than 10 GB free on the disk the database is on) is checked
by hand, monthly, and nothing reminds anyone to do it. A disk that fills between checks stops
Postgres: uploads fail, and the PROD monitor is the first alert. On big-mac-mini that disk is
the Colima VM's, shared with a co-tenant's stack, so it can fill for reasons outside HRServ.
HRServ's own container logs are capped at 50 MB a service (150 MB a node) once its containers
have been recreated from the current role files; a co-tenant's are not HRServ's to cap.

**Why deferred:** Growth is slow (gigabytes a year), a missing replica can hold at most 4 GB
of changes (`max_slot_wal_keep_size`), and no job that a person hears from runs on the
primary except the nightly backup.

**Resolve when:** the nightly backup script next changes. Fix sketch: `scripts/backup.sh`
already runs commands in the Postgres container; have it run `df` on the data directory
there and fail, without the heartbeat, below the threshold. The replica needs the same in
`scripts/check_replica.sh`, since the backup refuses to run on a replica. Do it together
with "Nothing checks a node's replication rule between boots", which waits on the same job.

## Nothing watches for new cloudflared releases

**Where:** the `cloudflared` service in `docker/docker-compose.primary.yml` and
`docker/docker-compose.replica.yml`.

**Symptom:** Both files pin 2026.11.2, released 2026-11-23. A node stays on it until someone
raises the pin, and nothing reminds anyone to. Cloudflare's documentation says it supports
versions "within one year of the most recent release" and that breaking changes may affect
older ones. Three releases are already newer: 2026.12.0, 2026.12.1 and 2026.12.2. The last
two change how the tunnel starts, and each of the three updates at least one dependency for a
vulnerability.

**Why deferred:** The pin was raised from 2026.6.1 on 2027-01-01 to stay inside the supported
year and to pick up five months of dependency updates. It stops at 2026.11.2 because the
December startup changes were two weeks old. The fixes filed as vulnerabilities in between
change little here: the two for request paths are switched off by default and act only on
Access rules kept in cloudflared, which HRServ does not use, and the third limits the metrics
server's debug pages, on a port HRServ does not publish.

An upgrade no longer tests HRServ's size refusal through the tunnel, because the site now
refuses such a file first. It was last seen working on 2027-01-02, on 2026.11.2, while the
site still ran a version that forwarded the file: HRServ answered 413 and the site showed its
"Payload too large (limit 5242880 bytes)" reason, with no error in the tunnel's log. Only a
caller holding the site's credentials can reach that refusal.

**Resolve when:** before 2027-11-23, or sooner when a release fixes something that matters
here; the December releases are worth a look from February 2027. Follow `docs/OPERATIONS.md`
§"Upgrade cloudflared". To close this entry for good, something has to tell the owner when
the pin is more than a few months old, for example Dependabot on the compose files.

## A Mac replica has no replication heartbeat

**Where:** `scripts/check_replica.sh` runs from cron; macOS nodes use `deploy/launchd/`.

**Symptom:** After a failover from a Mac primary, the Mac comes back as the replica. Nothing
would then alert when its copy stops updating.

**Why deferred:** The first replica runs Linux, and the job can't be tried on a Mac that is the
primary.

**Resolve when:** a Mac is first set up as a replica. Fix: a launchd job like
`com.hrfunc.backup.plist`, every 5 minutes, installed only where `~/.hrserv/replica.env` exists.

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
UptimeRobot today. UptimeRobot misses one such failure: its monitors alert only after
two failed checks 5 minutes apart, and `/healthz` is down for about 2 minutes. If the
failure repeats until the outage passes 5 to 10 minutes it does alert, but won't tell us why.

**Resolve when:** Setting up structured log shipping / alerting (Phase
2c or later). Add a specific alert rule for the ERROR log line:
`grep -E "create_pool failed after.*attempts"`.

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
