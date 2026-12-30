# HRServ failover runbook

> **🚨 STATUS (2026-07-15): NOT EXECUTABLE.** Two things are missing: a streaming
> replica, and a promotion script that works (KNOWN ISSUES below).
>
> `big-mac-mini` (macOS, Colima) is the primary. It was stood up fresh, not
> promoted, so this runbook has never been exercised. `jib-jab` (Linux) is up
> but not yet a replica. Once it is re-seeded and streams, the "macOS/Colima notes"
> section applies to the PRIMARY side: serving replication from a Mac needs the
> pg_hba decision in its item 3.
>
> **Never point `api.hrfunc.org` at `jib-jab` as it is.** It still runs an old, separate
> database and reports `"node_role":"primary"`, so it looks healthy, but it holds none of the
> submissions since the July move.
>
> **If the primary dies today:** stand up a fresh primary with "Path B" in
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

> **🐛 KNOWN ISSUES (verified 2026-07-15, unfixed — promotion will NOT work
> as written):** `scripts/promote_replica.sh` has two bugs, platform-independent:
> (a) line 92 runs `pg_ctl promote` via `docker compose exec`, which executes
> as **root** in the postgres image; `pg_ctl` refuses to run as root, so the
> script aborts before promoting (needs `exec -T -u postgres`). (b) line 98's
> `NODE_ROLE=primary docker compose up` is a **no-op**: the compose file
> hardcodes `NODE_ROLE: replica` as a literal, so the env prefix changes
> nothing and hrserv keeps 503ing writes after "successful" promotion.
> Fix + tests tracked in `docs/FOLLOWUPS.md` §"promote_replica.sh cannot
> actually promote" — must land before any real failover.

When the current primary is unrecoverable, promote the current replica. This
is a manual process — the wrong promotion at the wrong time produces
split-brain (two nodes both accepting writes, diverging schemas/rows). Read
all the way through before doing anything.

**Node naming**: at bootstrap, `hrserv-1` is the primary and `hrserv-2` is the
replica, but after a failover those roles can swap. This runbook uses "current
primary" / "current replica" rather than the machine names so it stays correct
across role flips.

## Pre-flight: is failover actually necessary?

Try these first, in order:

1. **Is the host alive?** `tailscale ping <primary-host>` from the replica.
2. **Is the Postgres container running?** `dc ps` (`docs/OPERATIONS.md` defines the alias)
3. **Is HRServ running?** `curl -sS https://api.hrfunc.org/healthz`
4. **Restart the stack** if the host is alive but the services are wedged:
   `dc restart`. On a Mac, check `type dc` first.

Failover is only the answer if the current primary is truly gone or so degraded that
restarting it isn't an option.

## macOS/Colima notes — read BEFORE promoting a Mac replica

On a Mac node the stack runs under Colima (dockerd inside a Lima VM) with the
boot chain in `deploy/launchd/`. Four deltas from a Linux promotion — decide
and prepare these BEFORE a failover window, not during one:

1. **Always pair role files with the macOS override.** Every compose command
   on a Mac adds `-f docker/docker-compose.macos.yml` after the role file.
   Running `docker-compose.primary.yml` alone recreates Postgres with the
   `${TAILSCALE_IP}:5432` bind, which deterministically fails under Colima —
   Postgres down mid-failover. A replica's `dc` alias names the
   replica file; update it at promotion. Every command also names the engine
   (`docker --context colima ...`, which the `dc` alias carries): the Mac is
   shared and its current Docker context may point at a co-tenant's engine.
   `scripts/promote_replica.sh` sets `DOCKER_HOST` to HRServ's Colima socket
   on macOS for the same reason. Never `docker context use`.
2. **Flip the boot chain's role.** After promoting, set
   `COMPOSE_ROLE_FILE="docker-compose.primary.yml"` in
   `deploy/launchd/bin/hrserv-up.sh`. Otherwise the next reboot quietly
   brings the node back up as a replica: every upload 503s while `/healthz`
   stays green, so uptime monitoring never fires. (This file is git-tracked —
   a later `git pull`/checkout can revert the edit. See FOLLOWUPS
   §"Compose-file role coupling".)
3. **Serving replication to the peer requires `tailscale serve` + a pg_hba
   decision.** Postgres binds loopback on macOS; expose 5432 tailnet-only
   with `tailscale serve --bg --tcp 5432 tcp://127.0.0.1:15432` (the host
   bind is 15432 on macOS; peers still dial tailnet port 5432). Proxied
   connections reach Postgres with a Docker-bridge source address, NOT the
   peer's tailnet IP — the `<peer-ip>/32` replication rule never matches, and
   `scripts/configure_pg_hba.sh` cannot express the `172.16.0.0/12` rule
   you'd need (it validates bare IPv4s and appends `/32`). Trade-offs and
   alternatives: `deploy/launchd/README.md` §"Postgres over the tailnet on
   macOS". Afterwards, expect `pg_stat_replication.client_addr` to show the
   bridge address — that's the proxying, not a bug (adjusts Step 5.6's
   verification and NEW_NODE_SETUP Step 10's expected output).
4. **Backups.** The nightly job runs on the primary only, so a failover moves it:
   follow `docs/BACKUP_RESTORE.md` §"After a failover". An old primary that keeps
   backing up can hide that the new one isn't.

## Step 1 — fence the old primary

Before promoting, ensure no client can keep writing to the old primary:

1. In the Cloudflare dashboard, **disable the api.hrfunc.org ingress rule** on the old
   primary's tunnel (or delete the DNS record temporarily — DNS change propagates
   faster than tunnel reconfig).
2. If the old primary is reachable, run `dc down` there (never `-v`). On a Mac, bare
   `docker compose` may reach a co-tenant's engine and leave HRServ running; the alias
   names the right one. Confirm with `dc ps`.
3. Double-check no writes are landing: tail the application logs and watch
   `hrf_submissions` row count for ~30 seconds.

## Step 2 — promote the current replica

On the current replica:

```bash
cd /opt/hrserv
./scripts/promote_replica.sh           # dry run, prints what it would do
./scripts/promote_replica.sh --confirm # actually promote
```

The script:
- verifies `pg_is_in_recovery()` returns `t` (refuses to promote a primary on top of itself)
- runs `pg_ctl promote` inside the postgres container
- restarts the `hrserv` container with `NODE_ROLE=primary`

## Step 3 — switch DNS

In the Cloudflare dashboard:
1. Repoint `api.hrfunc.org` to the new primary's tunnel.
2. Confirm `curl https://api.hrfunc.org/healthz` returns 200 from outside the LAN.
3. Re-enable the Access policy for `/upload_json` if it was disabled during fencing.

## Step 4 — smoke test

Submit a known-good past upload via curl using the service tokens + an active app key:

```bash
curl -sS -X POST https://api.hrfunc.org/upload_json \
    -H "CF-Access-Client-Id: $CF_ID" \
    -H "CF-Access-Client-Secret: $CF_SECRET" \
    -H "x-api-key: $HRSERV_API_KEY" \
    -F "jsonFile=@samples/known-good.json"
```

Expect HTTP 200 and a JSON body with an integer `id`. If the same file was uploaded before,
the response still returns 200 with the existing id — that's the intended idempotency. A 409
means the sample's content was changed while its `stored_filename` was kept, not that the node
is broken.

## Step 5 — re-establish replication

The new primary is now running `docker-compose.primary.yml`; commit that role swap in
infra notes. Then, once the old primary returns:

1. Wipe the old primary's data dir.
2. `pg_basebackup -h <new-primary-tailnet-ip> -U replicator -D /var/lib/postgresql/data -X stream -P`
3. Write `standby.signal` into the data dir.
4. Update `primary_conninfo` in `replica.conf` to point at the new primary's tailnet IP.
5. Bring it up as the new replica (i.e. switch to `docker-compose.replica.yml`).
6. Verify replication: insert a test row on the new primary, confirm it appears on the new replica.
7. **Boot-chain install on the resurrected node.** Run `docs/NEW_NODE_SETUP.md` Step 9.5
   (Linux) or Step 9.5-mac (macOS) on the newly-demoted node so it survives reboots cleanly.
   On Linux the replica's compose file binds `${TAILSCALE_IP}:5432`, so the wait-for-tailscale
   drop-in is required — without it, any reboot reproduces the 2026-05-16 outage. On macOS the
   bind is loopback and the launchd chain handles the ordering.

## Step 6 — post-mortem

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
