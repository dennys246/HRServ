# HRServ failover runbook

> **STATUS (2026-12-31): there is a replica to promote; the README's "Current status" says
> which machine.** The script is tested against a real primary and standby
> (`tests/test_promote_replica.py`), and this runbook was rehearsed on throwaway machines
> ("History", at the end, says what that left out). No production node has ever been promoted.
>
> **Never point `api.hrfunc.org` at a replica that has not been promoted.** Its `/healthz` is
> green, but it refuses every upload.
>
> **If the replica had stopped streaming before the primary died,** it can still be promoted.
> See "If the replica's copy is old" below before you restore any backup.
>
> **If the replica is lost too:** on another machine, stand up a fresh primary with "Path B" in
> `docs/NEW_NODE_SETUP.md`, steps 1 to 3, and restore the newest nightly backup:
> `docs/BACKUP_RESTORE.md` §"Restore for real". Don't mint a key; the backup brings back
> the one Render already has. The new primary has no backups until you set them up (last step
> there). You need the backup's private key, which is on neither the
> primary nor the peers.
>
> Uploads since 03:15 are not in the backup, so try to recover the old database too. On a
> Mac it is inside Colima's `default` VM: **never run `colima delete`**, which destroys it.
> As a last resort, the frontend's submission notification emails carry a copy of each
> upload's JSON.

When the current primary is unrecoverable, promote the current replica. This is manual on
purpose: promoting at the wrong time leaves two nodes accepting writes (split-brain). The
two databases can't be rejoined, and uploads have to be found and copied by hand (Step 7). Read all the way through before doing anything.

This runbook says "old primary" and "new primary", not machine names, because the roles
can swap.

## The one rule: promotion never changes a node's compose file

Each role file has its **own data volume**:

| Compose file | Data volume |
|---|---|
| `docker-compose.primary.yml` | `hrserv_pg_data_primary` |
| `docker-compose.replica.yml` | `hrserv_pg_data_replica` |

A replica that is promoted **stays on `docker-compose.replica.yml`**. The script makes it a
primary by setting `NODE_ROLE=primary` in `docker/.env`, which survives reboots and pulls.

The compose file follows the data. It changes only when a node is rebuilt with a freshly
copied database (Step 7).

**Never switch a promoted node to `docker-compose.primary.yml`.** Postgres would start on the
other volume, with an old or empty database, and `/healthz` would still say it is a healthy
primary. If that has happened, the promoted data is still in the replica volume: stop the
stack (never `-v`) and start it from the replica file again.

## Pre-flight: is failover actually necessary?

Try these first, in order:

1. **Is the host alive?** `tailscale ping <primary-host>` from the replica.
2. **Is the Postgres container running?** `dc ps` (`docs/OPERATIONS.md` defines the alias)
3. **Is HRServ running?** `curl -sS https://api.hrfunc.org/healthz`
4. **Restart the stack** if the host is alive but the services are wedged:
   `dc restart`. On a Mac, check `type dc` first.
5. **On a Mac, is the VM coming back by itself?** If `colima list` says `default` is
   `Stopped`, read the end of `/opt/hrserv/logs/launchd-colima.log`. After "the VM died",
   give it three minutes. After "needs a person", it will not come back alone.

Failover is only the answer if the current primary is truly gone or so degraded that
restarting it isn't an option. Replication is asynchronous, so an upload that arrived in the
last moments before a crash may exist only on the old primary. Keep its disk.

## If the replica's copy is old

A replica that stopped streaming keeps everything it had received. What matters is whether it
stopped before or after the newest good backup. Take the time from its heartbeat's history, or
from the first error of the current run in `~/.hrserv/replica-check.log` on the replica. The
script's "Last change received" can't tell you: it is also old when nobody has uploaded.

- **It stopped after that backup:** the replica is the fresher copy. Promote it, Steps 1 to 6.
- **It stopped before that backup:** the backup is fresher. Dump the replica's database and keep
  the dump, then do Steps 1 and 2. **Before Step 3,** restore the backup into the promoted node
  (`docs/BACKUP_RESTORE.md` §"Restore for real", from step 2, with `dc stop hrserv` first).
  Uploads made after the backup may still be on the old primary: Step 7 has how to get them.
- **You can't tell:** treat the backup as fresher, but compare first. The script's "Newest
  submission" against the newest one in the decrypted backup shows which has more.

Never delete `hrserv_pg_data_replica` along the way, and don't use "Path B" on the replica's own
machine: it starts the other role file, with another volume.

## macOS/Colima notes: read BEFORE promoting a Mac replica

1. **Always pair the role file with the macOS override** (`-f docker/docker-compose.macos.yml`).
   Without it Postgres fails to start under Colima. Every command also names the engine
   (`docker --context colima ...`, which the `dc` alias carries), because the Mac is shared.
   The promotion script does both itself. Never `docker context use`.
2. **Leave `COMPOSE_ROLE_FILE` and the `dc` alias alone.** In `~/.hrserv/node.env` it names
   this node's compose file, and so its data volume. Promotion does not change it.
3. **Serving replication to a peer** needs `tailscale serve` and a rule for Docker's address
   range: `docs/NEW_NODE_SETUP.md` Step 4 has the commands. This is needed for Step 7, not for
   the promotion itself.

## Step 1: fence the old primary

It must stop now **and not come back as a primary on its next boot.**

1. In the Cloudflare dashboard, remove the `api.hrfunc.org` public hostname from the old
   primary's tunnel. Uploads now fail visibly until Step 3.
2. If you can reach the old primary, stop it from starting at boot. Do this before item 3: on
   a Mac, launchd may still be retrying and would start the stack again.
   - Linux: `sudo systemctl disable hrserv`
   - macOS: `sudo launchctl disable system/com.hrfunc.hrserv`, then
     `sudo launchctl bootout system/com.hrfunc.hrserv`. "No such process" from the second is fine.
   - macOS, if `colima list` does not say `Running` for `default`: item 3 can't work, and the
     VM can come back by itself and bring the old containers with it. Do the same two commands
     for `system/com.hrfunc.colima`. When you next start that VM
     (`colima start --activate=false`), do item 3 at once. The VM's heartbeat stops with that
     job, so pause its check in healthchecks.io.
3. Stop its stack: `dc down` (never `-v`). On a Mac, bare `docker compose` may reach a
   co-tenant's engine and leave HRServ running; the alias names the right one. Confirm with
   `dc ps`.
4. If you can't reach it, carry on, but do 2 and 3 as soon as it returns. It starts by itself
   and its `/healthz` says it is a healthy primary. Until then item 1 is what keeps uploads
   away from it.

## Step 2: promote the replica

On the replica, as the user that runs the stack (not with `sudo`):

```bash
cd /opt/hrserv
./scripts/promote_replica.sh           # checks only, changes nothing
./scripts/promote_replica.sh --confirm # promotes
```

Compare the "Newest submission" it prints with the last upload you know of, such as the
newest notification email, before you confirm.

Also check that `docker/.env` on this node has the right `CF_ACCESS_TEAM_DOMAIN` and
`CF_ACCESS_AUD` (`docs/OPERATIONS.md` §"Cloudflare Access token check" says where to find
them). A replica never checks an upload's Access token, so a wrong value shows only after
promotion.

The script refuses to run if the old primary is still sending to this node, or if this node
isn't a replica. Otherwise it promotes Postgres, writes `NODE_ROLE=primary` to `docker/.env`,
recreates `hrserv` and waits until `/healthz` reports `primary`. If it fails partway, fix the
cause and run it again; it continues where it stopped.

After a crash or power loss the old primary can look connected for up to a minute. If the
script says it is still streaming, wait and run it again.

**After `--confirm` there is no way back.** The old primary can only return as a replica
(Step 7).

## Step 3: route uploads to the new primary

1. In the Cloudflare dashboard, on the **new** primary's tunnel, add the public hostname
   `api.hrfunc.org`, path `^/(healthz|upload_json)$`, service `http://hrserv:8000`.
2. Point the `api.hrfunc.org` DNS record at that tunnel, if the dashboard didn't.
3. From outside the network, `curl -sS https://api.hrfunc.org/healthz` must say
   `"node_role":"primary"`.
4. Check that the Access policy still covers `/upload_json`: a `curl -X POST` without the
   service-token headers must be refused by Cloudflare.

## Step 4: test upload

Upload a small test file through the form on hrfunc.org, then check that it arrived:

```bash
dc exec -T postgres psql -U postgres -d hrserv -c \
    "SELECT id, stored_filename, uploaded_at FROM hrf_submissions ORDER BY id DESC LIMIT 3;"
```

If the form answers "Cloudflare Access token is not valid" or "Cannot verify Cloudflare
Access right now", the two `CF_ACCESS_*` values on this node are wrong or it can't reach
Cloudflare: see `docs/OPERATIONS.md` §"Cloudflare Access token check".

Existing API keys came across with the data, so Render needs no change. The new row's id may
skip ahead by up to 32. That is normal after a promotion.

## Step 5: check that the new primary survives a reboot

- **It must boot from the replica file.**
  - Linux: run `systemctl show hrserv -p Environment -p ExecStart`. `Environment` must be
    `COMPOSE_ROLE_FILE=docker-compose.replica.yml`, and `ExecStart` must contain
    `${COMPOSE_ROLE_FILE}`. `systemctl show hrserv -p ExecStartPre` must name
    `configure_pg_hba.sh --check`. Otherwise reinstall the unit: `docs/NEW_NODE_SETUP.md`
    Step 9.5.iii.
  - macOS: `cat ~/.hrserv/node.env` must name `docker-compose.replica.yml`.
- **Its replication rule must be sound:** `scripts/configure_pg_hba.sh --check`.
- **It must boot as the primary:** `grep '^NODE_ROLE=' docker/.env` must print
  `NODE_ROLE=primary`.

Update "Current status" in the README, and check the uptime monitors
(`docs/MONITORING.md`). The upload page's status indicator has one machine's hostname written
into it, so change that in `hrfunc-web`.

## Step 6: move the nightly backup

The backup runs on the primary only, so the new primary has none yet: follow
`docs/BACKUP_RESTORE.md` §"After a failover". An old primary that keeps backing up can hide
that the new one isn't.

Also remove the `check_replica.sh` line from the new primary's crontab, and pause its heartbeat
until Step 7 gives you a replica again.

## Step 7: rebuild the old primary as a replica

Its database has split from the new primary's and can't rejoin. First save what only it has.

### Uploads that never reached the new primary

Do this once the old primary is fenced (Step 1, items 2 and 3) and before you change its
compose file. **Compare by `stored_filename`, never by `id`:** after a failover both databases
can hand out the same id for different uploads. The files made here hold submitters' emails, so
they stay in a private folder.

**1. On the old primary,** check `type dc` first: it must name the file this node ran from as
the primary. The other one starts another volume, whose database can look like nothing is
missing. Then start Postgres alone, dump it, and list what it holds:

```bash
cd /opt/hrserv
mkdir -p ~/failover && chmod 700 ~/failover
dc up -d postgres
until dc exec -T postgres pg_isready -U postgres -d hrserv; do sleep 1; done
DUMP=~/failover/old-primary-$(date +%Y%m%dT%H%M%S).dump
dc exec -T postgres pg_dump -U postgres -d hrserv --format=custom > "$DUMP"
dc exec -T postgres pg_restore --list < "$DUMP" | grep 'TABLE DATA'
dc exec -T postgres psql -U postgres -d hrserv -Atc "SELECT stored_filename FROM hrf_submissions" > ~/failover/old-names.txt
wc -l ~/failover/old-names.txt
dc exec -T postgres psql -U postgres -d hrserv -c "SELECT count(*), max(uploaded_at) FROM hrf_submissions"
dc exec -T postgres psql -U postgres -d hrserv -c "SELECT id, created_at, expires_at, revoked_at FROM api_keys ORDER BY id"
```

Stop if any of these is not so: the dump lists both tables, `count` equals the number of lines,
and the newest upload is about as recent as the last one you know of from before the failover.
Otherwise "nothing is
missing" below means nothing.

**2. On the new primary,** do the same. Copy `old-names.txt` into its `~/failover` after the
first two lines:

```bash
cd /opt/hrserv
mkdir -p ~/failover && chmod 700 ~/failover
dc exec -T postgres psql -U postgres -d hrserv -Atc "SELECT stored_filename FROM hrf_submissions" > ~/failover/new-names.txt
wc -l ~/failover/new-names.txt
dc exec -T postgres psql -U postgres -d hrserv -c "SELECT count(*), max(uploaded_at) FROM hrf_submissions"
dc exec -T postgres psql -U postgres -d hrserv -c "SELECT id, created_at, expires_at, revoked_at FROM api_keys ORDER BY id"
LC_ALL=C sort -o ~/failover/old-names.txt ~/failover/old-names.txt
LC_ALL=C sort -o ~/failover/new-names.txt ~/failover/new-names.txt
LC_ALL=C comm -23 ~/failover/old-names.txt ~/failover/new-names.txt
```

Again `count` must equal the number of lines; if an upload arrived in between, run it again. The
last command prints the uploads only the old primary has.

**3. Compare the two lists of API keys.** A key revoked only on the old primary still works on
the new one: revoke it there too (`docs/KEY_ROTATION.md`). A key that exists only on the old
primary must be copied before any upload made with it, or item 4 fails with
`hrf_submissions_api_key_id_fkey`. On the **old primary**, with its label for `<label>`:

```bash
cd /opt/hrserv
dc exec -T postgres psql -U postgres -d hrserv -c "COPY (SELECT * FROM api_keys WHERE id = '<label>') TO STDOUT" > ~/failover/key.copy
```

Copy `key.copy` to the **new primary** and load it. The caller keeps using the same key:

```bash
cd /opt/hrserv
dc exec -T postgres psql -U postgres -d hrserv -c "COPY api_keys FROM STDIN" < ~/failover/key.copy
```

**4. If uploads are missing,** export them on the **old primary**, with the names in place of
`<name>`:

```bash
cd /opt/hrserv
dc exec -T postgres psql -U postgres -d hrserv -c "COPY (
    SELECT stored_filename, original_filename, uploaded_at, submitter_email, study, doi,
           api_key_id, client_ip, size_bytes, content_sha256, content
    FROM hrf_submissions WHERE stored_filename IN ('<name>', '<name>') ORDER BY id
) TO STDOUT" > ~/failover/missing.copy
```

Copy `missing.copy` to the **new primary** and load it. The rows get new ids, which is why `id`
is left out. It loads every row or none, and the `COPY` count must match the number of names:

```bash
cd /opt/hrserv
dc exec -T postgres psql -U postgres -d hrserv -c "COPY hrf_submissions (
    stored_filename, original_filename, uploaded_at, submitter_email, study, doi,
    api_key_id, client_ip, size_bytes, content_sha256, content
) FROM STDIN" < ~/failover/missing.copy
```

**5. In every case, finish up.** Run `dc down` on the old primary (never `-v`). Then on both
machines:

```bash
rm -f ~/failover/old-names.txt ~/failover/new-names.txt ~/failover/key.copy ~/failover/missing.copy
```

Keep every `old-primary-*.dump`, including one from an earlier failover, until the owner agrees
that nothing in it is missing from the current primary: once its volume is gone it is the only
copy.

### Rebuild it

1. **On the new primary,** let the node in and create its replication slot. Slots do not
   survive a promotion, even if the names were used before: `docs/NEW_NODE_SETUP.md` Steps 4
   and 5. If the new primary is a Mac, note 3 above comes first.
2. **On the old primary,** with its stack still down, set it up as a replica:
   - Nobody replicates from it any more: `./scripts/configure_pg_hba.sh 127.0.0.1` (the
     stack is down, so there is nothing to reload). If it is a Mac that served a replica,
     also stop offering its database: `tailscale serve --tcp=5432 off`.
   - `docker/.env`: delete any `NODE_ROLE` line, and set `PRIMARY_TAILSCALE_IP` to the new
     primary. **A leftover `NODE_ROLE=primary` makes a replica claim to be the primary.**
   - Its boot chain and `dc` alias: `docker-compose.replica.yml`. On Linux that is the drop-in
     in Step 9.5.iii; on macOS it is `COMPOSE_ROLE_FILE` in `~/.hrserv/node.env`.
3. **Seed it** with `pg_basebackup` into an empty `hrserv_pg_data_replica` volume
   (`docs/NEW_NODE_SETUP.md` Step 6). If the node has been a replica before, that volume holds
   its old database: dump it, then remove that one volume by name.
4. Start it and check it (Steps 9 and 10 there). Its `/healthz` must say `"status":"ok"` and
   `replica`; `degraded` means its role and database don't match (`docs/OPERATIONS.md`).
5. Undo the fence: `sudo systemctl enable hrserv`, or
   `sudo launchctl enable system/com.hrfunc.hrserv`, and the same for
   `system/com.hrfunc.colima` if Step 1 disabled it. Then do Step 9.5 or 9.5-mac, including
   the reboot drill. A paused VM check resumes at the first heartbeat after it.
6. If it had a `hrserv_pg_data_primary` volume, that is the old database. Keep it until you
   are sure nothing in it is missing from the new primary, then ask the owner before
   deleting it.

## Step 8: post-mortem

Within 24 hours, write up:
- What failed on the old primary
- How long was the read window down (HRServ /healthz outage)
- How long was the write window down (the gap between fencing the old primary and the DNS switch)
- What's the root-cause fix to prevent a repeat
- Whether the manual-failover threshold should change

Append the post-mortem to this file's history section (below) so the next operator has the
context for next time.

## History

Append-only. Real failovers and rehearsals, newest last.

### 2026-12-31: rehearsal on throwaway machines

Passed. Two pairs of simulated Linux machines, each with its own Docker engine, ran the
committed compose files and scripts on made-up data, cut off from the internet.

- **Simulated power loss:** the script refused for 30 to 45 seconds, then promoted in 3. The existing API
  key still worked, and the node came back as the primary, with its data, after two reboots.
- **The old primary's return:** it started by itself and reported a healthy primary until it was
  fenced. The one upload only it had was copied across with the same content and upload time,
  and it was rebuilt as a replica with identical data.
- **Switching back on purpose:** 5 seconds without uploads.
- **"If the replica's copy is old":** dump, promote, stop the app, restore the encrypted backup,
  migrate, start. Every upload in the backup came back. The one made after it stayed on the old
  primary: fetching it was not tried in this case.

The commands in Step 7 §"Uploads that never reached the new primary" were written afterwards and
run as they stand between two throwaway databases.

Not covered: the Cloudflare steps, Tailscale, systemd (its commands were run by hand), a Mac as
either node, and an ARM primary with an x86 replica. Expect a real failover to take much longer,
mostly in Step 3.
