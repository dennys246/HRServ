# HRServ failover runbook

> **STATUS (2026-12-30): the promotion script works, but there is no replica to promote yet.**
> The script and restart behavior are tested against a real primary and standby
> (`tests/test_promote_replica.py`). The full runbook has never been used in production.
>
> **Never point `api.hrfunc.org` at `jib-jab` as it is.** It still runs an old, separate
> database and reports `"node_role":"primary"`, so it looks healthy, but it holds none of the
> submissions since the July move.
>
> **If the primary dies before a replica exists:** stand up a fresh primary with "Path B" in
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
purpose: promoting at the wrong time leaves two nodes accepting writes (split-brain), and
their rows can't be merged afterwards. Read all the way through before doing anything.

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

Failover is only the answer if the current primary is truly gone or so degraded that
restarting it isn't an option. Replication is asynchronous, so an upload that arrived in the
last moments before a crash may exist only on the old primary. Keep its disk.

## macOS/Colima notes: read BEFORE promoting a Mac replica

1. **Always pair the role file with the macOS override** (`-f docker/docker-compose.macos.yml`).
   Without it Postgres fails to start under Colima. Every command also names the engine
   (`docker --context colima ...`, which the `dc` alias carries), because the Mac is shared.
   The promotion script does both itself. Never `docker context use`.
2. **Leave `COMPOSE_ROLE_FILE` and the `dc` alias alone.** In `deploy/launchd/bin/hrserv-up.sh`
   it names this node's compose file, and so its data volume. Promotion does not change it.
   Ignore the comment in that script that says otherwise (`docs/FOLLOWUPS.md`).
3. **Serving replication to a peer requires `tailscale serve` + a pg_hba
   decision.** Postgres binds loopback on macOS; expose 5432 tailnet-only
   with `tailscale serve --bg --tcp 5432 tcp://127.0.0.1:15432` (the host
   bind is 15432 on macOS; peers still dial tailnet port 5432). Proxied
   connections reach Postgres with a Docker-bridge source address, NOT the
   peer's tailnet IP: the `<peer-ip>/32` replication rule never matches, and
   `scripts/configure_pg_hba.sh` cannot express the `172.16.0.0/12` rule
   you'd need (it validates bare IPv4s and appends `/32`). Trade-offs and
   alternatives: `deploy/launchd/README.md` §"Postgres over the tailnet on
   macOS". Afterwards, expect `pg_stat_replication.client_addr` to show the
   bridge address. This is needed for Step 7, not for the promotion itself.

## Step 1: fence the old primary

It must stop now **and not come back as a primary on its next boot.**

1. In the Cloudflare dashboard, remove the `api.hrfunc.org` public hostname from the old
   primary's tunnel. Uploads now fail visibly until Step 3.
2. If you can reach the old primary, stop it from starting at boot. Do this before item 3: on
   a Mac, launchd may still be retrying and would start the stack again.
   - Linux: `sudo systemctl disable hrserv`
   - macOS: `sudo launchctl disable system/com.hrfunc.hrserv`, then
     `sudo launchctl bootout system/com.hrfunc.hrserv`. "No such process" from the second is fine.
3. Stop its stack: `dc down` (never `-v`). On a Mac, bare `docker compose` may reach a
   co-tenant's engine and leave HRServ running; the alias names the right one. Confirm with
   `dc ps`.
4. If you can't reach it, carry on, but do 2 and 3 as soon as it returns. Until then item 1
   is what keeps uploads away from it.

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
    `${COMPOSE_ROLE_FILE}`. Otherwise reinstall the unit: `docs/NEW_NODE_SETUP.md` Step 9.5.iii.
  - macOS: `grep '^COMPOSE_ROLE_FILE' deploy/launchd/bin/hrserv-up.sh` must name
    `docker-compose.replica.yml`.
- **It must boot as the primary:** `grep '^NODE_ROLE=' docker/.env` must print
  `NODE_ROLE=primary`.

Update "Current status" in the README, and check the uptime monitors
(`docs/MONITORING.md`). The upload page's status indicator has one machine's hostname written
into it, so change that in `hrfunc-web`.

## Step 6: move the nightly backup

The backup runs on the primary only, so the new primary has none yet: follow
`docs/BACKUP_RESTORE.md` §"After a failover". An old primary that keeps backing up can hide
that the new one isn't.

## Step 7: rebuild the old primary as a replica

Its database has split from the new primary's and can't rejoin. First check it for uploads
that never reached the new primary, and take a dump of it. Then:

1. **On the new primary,** let the node in and create its replication slot. Slots do not
   survive a promotion, even if the names were used before: `docs/NEW_NODE_SETUP.md` Steps 4
   and 5. If the new primary is a Mac, note 3 above comes first.
2. **On the old primary,** with its stack still down, set it up as a replica:
   - `docker/.env`: delete any `NODE_ROLE` line, and set `PRIMARY_TAILSCALE_IP` to the new
     primary. **A leftover `NODE_ROLE=primary` makes a replica claim to be the primary.**
   - Its boot chain and `dc` alias: `docker-compose.replica.yml`. On Linux that is the drop-in
     in Step 9.5.iii; on macOS it is `COMPOSE_ROLE_FILE` in `hrserv-up.sh`.
3. **Seed it** with `pg_basebackup` into an empty `hrserv_pg_data_replica` volume
   (`docs/NEW_NODE_SETUP.md` Step 6). If the node has been a replica before, that volume holds
   its old database: dump it, then remove that one volume by name.
4. Start it and check it (Steps 9 and 10 there). Its `/healthz` must say `"status":"ok"` and
   `replica`; `degraded` means its role and database don't match (`docs/OPERATIONS.md`).
5. Undo the fence: `sudo systemctl enable hrserv`, or
   `sudo launchctl enable system/com.hrfunc.hrserv`. Then do Step 9.5 or 9.5-mac, including
   the reboot drill.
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

(none yet — keep this section append-only.)
