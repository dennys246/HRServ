# HRServ day-to-day operations

Quick reference for what to do regularly, what to check, and what to do
when something looks wrong. Pairs with `docs/ARCHITECTURE.md` (what the
system is) and `docs/FAILOVER.md` (when it's broken).

## Daily / weekly habits

### Quick health check

```bash
# On the primary:
cd /opt/hrserv
dc ps                                          # all three containers Up + (healthy)
curl -fsS http://127.0.0.1:8000/healthz 2>&1   # won't work; no host port
# Use the compose-internal call instead:
dc exec hrserv python -c \
    "import http.client as h; c = h.HTTPConnection('127.0.0.1', 8000); c.request('GET', '/healthz'); print(c.getresponse().read().decode())"
```

From outside the LAN:
```bash
curl -sS https://api.hrfunc.org/healthz
# Expect: {"status":"ok","db":true,"node_role":"primary"}
```

### Spot-check recent submissions

```bash
dc exec postgres psql -U hrserv -d hrserv -c \
    "SELECT id, uploaded_at, study, submitter_email, size_bytes
     FROM hrf_submissions
     ORDER BY id DESC LIMIT 10;"
```

### Tail logs

```bash
dc logs -f hrserv                              # request handling
dc logs --tail 200 postgres                    # if something looks wrong with DB
dc logs --tail 200 cloudflared                 # tunnel health
```

## Useful shell aliases

Every `dc` in these docs is an alias for the node's own compose files. For a
node **set up as a primary**:

```bash
# Linux (~/.bashrc), run from /opt/hrserv:
alias dc='docker compose -f docker/docker-compose.primary.yml'

# macOS (~/.zshrc). The macOS override and the explicit context are both required:
alias dc='docker --context colima compose -f /opt/hrserv/docker/docker-compose.primary.yml -f /opt/hrserv/docker/docker-compose.macos.yml'
```

A node set up as a replica uses `docker-compose.replica.yml` instead, and keeps it when
it is promoted (`docs/FAILOVER.md` §"The one rule"). **Check with `type dc` before
relying on it:** each file has its own data volume, so using the wrong one starts a different
database. Existing rows and keys appear to be gone, but they are still in the other volume.
On macOS the boot chain takes its role from `~/.hrserv/node.env`, separately from the alias:
the two must name the same file, and nothing enforces it.

Recommended additions (not yet committed; consider adding):

```bash
alias dclogs='dc logs -f hrserv'
alias dcstatus='dc ps && echo --- && dc exec hrserv python -c "import http.client as h; c = h.HTTPConnection(\"127.0.0.1\", 8000); c.request(\"GET\", \"/healthz\"); print(c.getresponse().read().decode())"'
alias dclatest='dc exec postgres psql -U hrserv -d hrserv -c "SELECT id, stored_filename, study, uploaded_at FROM hrf_submissions ORDER BY id DESC LIMIT 10;"'
alias dckeys='dc exec postgres psql -U hrserv -d hrserv -c "SELECT id, scopes, created_at, revoked_at FROM api_keys;"'
```

## Common operations

### Mint a new API key

See `docs/KEY_ROTATION.md` for the full procedure. Quick version:

```bash
dc exec hrserv hrserv-mint-key --label <descriptive-label>
# Captures plaintext to stdout EXACTLY ONCE. Save to password manager
# immediately. Its SHA-256 lands in api_keys.
```

### List active API keys

```bash
dc exec postgres psql -U hrserv -d hrserv -c \
    "SELECT id, scopes, created_at, revoked_at, expires_at FROM api_keys ORDER BY created_at DESC;"
```

### Revoke an API key

```bash
dc exec postgres psql -U hrserv -d hrserv -c \
    "UPDATE api_keys SET revoked_at = now() WHERE id = '<label>';"
```

Revocation is immediate — next request with that key will 401. Plaintext
is unrecoverable, so a revoked key is effectively dead.

### Restart a service after a config change

```bash
dc up -d hrserv           # after a docker/.env change or an image rebuild
dc up -d cloudflared      # after a tunnel token change
dc restart postgres       # after a pull that changed docker/postgres/pg_hba.conf
```

`dc restart` restarts the existing container with its old environment and image,
so it does not pick up `.env` changes or a rebuild. `dc up -d` does.

To pull new code from `main`:
```bash
cd /opt/hrserv
git pull --ff-only origin main
ls migrations/            # a new file? apply it now, before the build: see "Re-run a migration"
dc build hrserv           # only if hrserv/ Python code changed
dc up -d                  # compose detects changes and recreates only what's needed
```

On macOS, run the guarded `--print-role` command from `deploy/launchd/README.md` §"This node's
role" before and after the pull: it must name the same file both times. If the pull stops on a
local change to `deploy/launchd/bin/hrserv-up.sh`, don't stash or discard it: that Mac's role is
still an edit of the script, see §"Moving a node whose role is still an edit of the script" there.

Never run `git clean -x`, `git clean -X` or `git stash -a` on a node: they delete `docker/.env` and the node's
replication rule (below), which git ignores. If the pull stops on a local change to
`docker/postgres/pg_hba.conf`, don't commit, stash or discard it. That node's rule may still be
an edit of the file: stop and tell the owner (§"Moving a node whose replication rule is an edit
of `pg_hba.conf`").

Any change to the `postgres` service in the role file (a new version, a mount, its `logging`)
is a config change too: the next `dc up -d` replaces the container, which restarts the
database, and uploads fail for some seconds. `dc up -d hrserv` and `dc up -d cloudflared` can
do the same, since they bring the services they depend on up to date. Run
`scripts/configure_pg_hba.sh --check` first: Postgres will not start on a bad rule file. A
replica reconnects by itself. For a new version, read its release notes first, and update a
replica before its primary. Whenever a pull changes an image tag in the role file, run `dc pull postgres` or
`dc pull cloudflared` straight after `git pull`. A boot stops the stack before it starts it, so a
node that reboots in between has nothing running until the download succeeds: the Mac's boot
job retries, a Linux node's does not and stays down until someone restarts it. A changed tag
replaces that container at the next `dc up -d` even when the image behind it is the same: for
`cloudflared` the tunnel is down for a few seconds.

If the new code needs a value in `docker/.env` that the node doesn't have yet, add it before
`dc up -d`: the old container is replaced either way, and `hrserv` won't start without it. The
first such release is the Access token check, which needs `CF_ACCESS_TEAM_DOMAIN` and
`CF_ACCESS_AUD` (§"Cloudflare Access token check").

### Upgrade cloudflared

Both role files pin one `cloudflare/cloudflared` version. A node never changes version by
itself: the container runs with `--no-autoupdate`, and `dc up -d` does not pull a newer image
for a tag it already has. To upgrade:

1. Read the [release notes](https://github.com/cloudflare/cloudflared/blob/master/RELEASE_NOTES)
   from the pinned version to the new one.
2. Change the tag in both role files and in the table in `docs/ARCHITECTURE.md`, in one pull
   request. `tests/test_deploy_artifacts.py` fails if the three disagree. Merge it only when
   the rollout follows straight away: after the merge, any `dc up -d` on a node upgrades it.
   Once it is merged, and before step 3, open the pull request that puts the old tag back in
   the same three files, from a new branch off `main`, with its checks and reviews done, and
   leave it unmerged.
3. Roll it out on the replica first. Run the `git pull` from "To pull new code" above, with
   the checks that section puts around it, but not its `dc build` or `dc up -d`. Then:

   ```bash
   dc pull cloudflared
   ```

   ```bash
   dc up -d --no-deps cloudflared
   ```

   ```bash
   dc logs --tail 50 cloudflared
   ```

   Want four `Registered tunnel connection` lines that say `protocol=quic`, one
   `Updated to new configuration` line (the routes arrived from Cloudflare), and the replica's
   `/healthz` answering through its own hostname if it has one. Leave the replica on the new
   version for a few hours and read the log again before going on: a tunnel that registers can
   still drop later. `--no-deps` keeps this from also replacing
   `hrserv` or `postgres`.
4. Then the primary, the same way. Its tunnel is down for a few seconds while the container is
   replaced, and uploads fail for that time. Afterwards check `https://api.hrfunc.org/healthz`,
   and have the owner send one upload through the site. It writes a real row, and it is the
   first real test of the new version: every upload depends on the Cloudflare Access header the
   tunnel carries, `/healthz` does not use it, and a replica refuses uploads, so step 3 cannot
   show it working. Then read the primary's tunnel log:

   ```bash
   dc logs --since 10m cloudflared | grep ERR
   ```

   Want nothing. Any line, or an upload that fails, means going back.

   This does not test HRServ's own refusal of an upload over the size limit. The site checks
   the same limit before it forwards a file (the 413 row in §"Render-side ops"), so no
   researcher can reach that refusal, and testing it takes a direct request with the site's
   credentials: the owner's decision. For a body far over the limit HRServ answers and closes
   the connection without reading it, which a new cloudflared could carry differently; the
   last time it was seen working is in `docs/FOLLOWUPS.md`, "Nothing watches for new
   cloudflared releases".

To go back, merge the pull request from step 2 and roll it out with the same commands, on the
primary first: the old version is already proven on both nodes. Until then uploads stay broken
if the new version broke them, which is why it is open before any node is touched. Never check out an older
commit on a node to go back.

### Check a node's replication rule

Who may replicate from a node is one line in `docker/postgres/node/pg_hba.conf`, which git
ignores, `scripts/configure_pg_hba.sh` writes and the tracked `pg_hba.conf` includes. It is
`127.0.0.1` on a replica and on a primary with no replica, the peer's tailnet IP on a Linux
primary, and Docker's range on a macOS primary. One node can let in one peer. Without the
file Postgres refuses to start.

What the node holds, and whether it is sound and in use:

```bash
cd /opt/hrserv
scripts/configure_pg_hba.sh --print
scripts/configure_pg_hba.sh --check
```

To change the rule, run the script with the new value. Then make Postgres read it, and look
at what it read, in one go:

```bash
dc exec -T postgres psql -U postgres -d hrserv -c "SELECT pg_reload_conf()" -c "SELECT pg_sleep(1)" -c "SELECT file_name, address, netmask, error, pg_conf_load_time() AS loaded FROM pg_hba_file_rules WHERE file_name LIKE '%/node/%' OR error IS NOT NULL"
dc logs --since 2m postgres | grep 'was not reloaded'
```

The query must print exactly one row: the address from `--print` (as an address and a
netmask: `/32` is `255.255.255.255`, `/12` is `255.240.0.0`), from
`/etc/postgresql/node/pg_hba.conf`, with nothing under `error`, and a `loaded` time of just
now. The `grep` must print nothing. No restart is needed.

Always reload first. `pg_hba_file_rules` shows the files as they are on disk, not the rules
Postgres is using: without the reload it shows a rule that is not in force yet. A row with
an error, or a line from the `grep`, means Postgres refused the files and kept its old
rules, and that it will not start at its next restart until they are fixed.

The boot scripts run `--check` and report a file that is missing, empty or hand-edited
(`logs/launchd-hrserv.log` on macOS, `systemctl status hrserv` on Linux). They do not stop
Postgres loading it: Docker's restart policy has already started the containers. On macOS
launchd retries every 30 seconds, so repairing the file restarts the stack once. Nothing
checks the file between boots (`docs/FOLLOWUPS.md`). Run `--check` before
`systemctl restart hrserv`: a restart stops the stack first, and with a bad file it stays
down.

The line can hold a real address: never paste it into a PR, issue or commit.

### Moving a node whose replication rule is an edit of `pg_hba.conf`

A node set up before the rule file existed has its rule as an uncommitted edit of the tracked
`docker/postgres/pg_hba.conf`. A pull stops on it. No known node is in this state: big-mac-mini
and jib-jab moved on 2026-12-30. This stays for a checkout that turns up from before the rule
file, and for a move that stopped half way (`--check` says so). Only the owner starts it on a
production node. The order matters: every state below survives a restart or a reboot. On a
node with a running stack it restarts Postgres twice, a few seconds each, and a primary
refuses uploads meanwhile.

1. Record what the node has now. On macOS also run the role check (`deploy/launchd/README.md`
   §"This node's role") here and again at the end:
   ```bash
   cd /opt/hrserv
   grep -E '^host +replication' docker/postgres/pg_hba.conf
   type dc
   git status --short
   git diff docker/postgres/pg_hba.conf
   dc ps
   ```
   The diff must be that one line and nothing else. Note its address. Don't stash or discard
   anything. **If `dc ps` shows no running Postgres** (a node being rebuilt, or one not
   seeded yet), skip steps 5 and 7 entirely: starting the stack there would create an empty
   database in the node's data volume.
2. Fetch, and check `main` has the new mechanism. This touches no file in the checkout:
   ```bash
   git fetch origin main
   git show origin/main:docker/postgres/pg_hba.conf | grep -c '^include node/pg_hba.conf'
   git diff HEAD origin/main --stat -- docker/
   ```
   The grep must print 1. The last command shows what else the restarts below bring in.
3. Take the new script, and the ignore rule that keeps its file out of git. Nothing that
   runs changes:
   ```bash
   git checkout origin/main -- scripts/configure_pg_hba.sh .gitignore
   ```
4. Write the same rule to the node's own file: the address from step 1 without its `/32`,
   or `--docker-range` if it was `172.16.0.0/12`. Nothing reads the file yet:
   ```bash
   scripts/configure_pg_hba.sh <value from step 1>
   diff <(grep -E '^host +replication' docker/postgres/pg_hba.conf) docker/postgres/node/pg_hba.conf
   git status --short
   ```
   The `diff` must print nothing: a different rule here locks a replica out, or lets in a
   peer nobody chose. `git status` must not list `docker/postgres/node/`. If the script says
   it cannot write in that folder, Docker created it first: `sudo rmdir docker/postgres/node`
   and run it again.
5. Take the compose files and recreate Postgres with the new mount (first restart). It
   still reads the edited file:
   ```bash
   git checkout origin/main -- docker/docker-compose.primary.yml docker/docker-compose.replica.yml
   dc up -d
   dc ps
   dc exec -T -u postgres postgres cat /etc/postgresql/node/pg_hba.conf
   ```
   The `cat` must print the rule: it proves Postgres can read the file before anything
   depends on it. On the primary, `curl -sS https://api.hrfunc.org/healthz` must answer `ok`
   within a minute. If the `cat` fails, stop here: the node is running on its old rule. If
   `dc up -d` itself fails, go back with
   `git checkout HEAD -- docker/docker-compose.primary.yml docker/docker-compose.replica.yml`
   and `dc up -d` again.
6. Replace the edited file with the tracked one, which includes the node's file, and bring
   the rest of the checkout up to date:
   ```bash
   git checkout origin/main -- docker/postgres/pg_hba.conf
   git merge --ff-only origin/main
   git status --short
   ```
   `git status` must print nothing. If the merge is refused the node is still safe: sort out
   what it names and run it again. On Linux, install the unit again, since the one systemd
   runs is a copy; this does not start or stop anything:
   ```bash
   sudo cp deploy/hrserv.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```
7. Restart Postgres so it reads the tracked file (second restart), then run the reload and
   query in §"Check a node's replication rule": the rule in use must now come from the
   node's file.
   ```bash
   dc restart postgres
   ```
8. `scripts/configure_pg_hba.sh --check` must now pass. Carry on with the deploy as usual.

### Inspect a specific submission

```bash
dc exec postgres psql -U hrserv -d hrserv -c \
    "SELECT id, stored_filename, submitter_email, study, doi, size_bytes,
            length(content_sha256) AS sha_len, api_key_id, client_ip,
            uploaded_at
     FROM hrf_submissions WHERE id = <ID>;"

# To see the full augmented JSON content:
dc exec postgres psql -U hrserv -d hrserv -c \
    "SELECT content FROM hrf_submissions WHERE id = <ID>;"
```

### Re-run a migration (if a new one lands)

```bash
cd /opt/hrserv
git pull --ff-only origin main
dc exec postgres psql -U hrserv -d hrserv -f /migrations/000N_whatever.sql
```

**Apply the migration before starting code that needs it.** With the new code
running against the old schema, every upload fails with "Internal server error"
while `/healthz` stays green.

Migration 0003 (`api_keys.expires_at`) is such a case: the key lookup reads the new
column, so apply it before deploying the code that came with it. It only adds a column
that older code ignores, so it can be applied ahead of time, even before the pull. If it
stops with "canceling statement due to lock timeout", another session is holding
`api_keys`: close it and run the migration again.

`api_keys.key_hash` is a leftover. Keys minted before migration 0002 stored an
argon2 hash there; nothing reads it any more. The column stays because a restore
re-applies every migration, and 0002 could not run again without it. A key that
has only `key_hash` and no `key_sha256` cannot authenticate: mint a replacement
(`docs/KEY_ROTATION.md`).

Future-Denny note: this assumes the migration is idempotent (uses
`IF NOT EXISTS`, etc.). When we add a real schema-migration framework
post-MVP, this section gets revised.

## Monitoring

See `docs/MONITORING.md`. Two habits it can't replace:

1. **Weekly: did submissions land?** Count recent rows in `hrf_submissions`
   (`WHERE uploaded_at > now() - interval '7 days'`).
2. **Monthly: is last night's backup on both peers?** Every quarter, also restore one. See
   `docs/BACKUP_RESTORE.md`.

## Things that go wrong

> **Can't even SSH to jib-jab?** See [docs/NETWORK_TROUBLESHOOTING.md](NETWORK_TROUBLESHOOTING.md) —
> covers the SSH-hangs / packets-vanish / fail2ban-banned-me class of issues that block you
> from running any of the diagnostics below.

### Triage order

Work through these before suspecting recent PRs. On 2026-05-15 we lost about
20 minutes blaming merged code when the Docker bridge was at fault.

1. **502 or 1033 from Cloudflare after a reboot, move or network change:** the
   containers came up before the network or the tailnet IP was ready.
   `dc ps` typically shows `hrserv` unhealthy while `cloudflared` and `postgres`
   are healthy. If `/healthz` answers with `"db":true`, it is a role mismatch instead: see
   "`/healthz` is 503" below. Otherwise go to "Cloudflare 502 or 503 after a host reboot" below. Linux
   recovery is `dc down && dc up -d` (never `-v`), then
   `sudo systemctl restart docker` if that fails; macOS uses `launchctl`. If it recurs
   on Linux with the wait-for-tailscale drop-in installed, confirm the drop-in ran:
   `journalctl -u docker -b 0 | grep 'tailscale wait'`.
2. **502 or 1033 with no host change:** on a Mac, run `colima list` first. If `default` is not
   `Running`, the whole stack is down. Read the end of `/opt/hrserv/logs/launchd-colima.log`:
   after "the VM died" it is starting by itself, so give it three minutes. Otherwise see
   `deploy/launchd/README.md` §"Restart the Colima VM". Otherwise suspect the tunnel. Check
   `dc logs --tail 30 cloudflared` for registered connections.
3. **"Internal server error" from HRServ itself:** check `dc logs hrserv`. Usually
   Postgres is reachable but a query failed. If the log says a column does not exist, new
   code is running before its migration was applied: see "Re-run a migration".

### Symptom: hrserv-web upload returns "Internal server error"

Most likely cause: HRServ container crashed or Postgres is down.

```bash
dc ps                                # which container is down?
dc logs --tail 100 hrserv            # what was the last thing it said?
dc logs --tail 100 postgres
```

Common fixes:
- Postgres OOM kill → bump memory limits in compose; investigate the query
- hrserv worker crash → uvicorn restarts automatically; check why
- Disk full → with Postgres down, `colima ssh -- df -h /var/lib/docker` on a Mac, or
  `df -h /var/lib/docker` on Linux. Plain `df -h` on a Mac measures the wrong disk:
  `docs/MONITORING.md` §"Disk space on the primary". Then clean up Docker layers: HRServ's
  container logs are capped at 50 MB a service, so they are not the cause. On a Mac the
  engine is shared with a co-tenant, so ask before pruning anything

### Symptom: uploads succeed but `hrf_submissions` doesn't grow

Since 2026-12-30 hrfunc-web reports success only when HRServ answers 200 with
`"ok": true`, and doesn't follow redirects. Older uploads could be reported as stored when
they weren't. Recover those from the submission notification emails, which carry a full
copy (sent only if SMTP was configured).

Otherwise the frontend is probably talking to a different backend or node than
the one you are looking at:

- On Render, `HRFUNC_UPLOAD_URL` must be `https://api.hrfunc.org/upload_json`.
- `https://api.hrfunc.org/healthz` must be answered by the node you are querying.
- Re-uploading the same bytes under the same `stored_filename` returns the existing id and adds
  no row. Different bytes under a name already taken are refused with 409.

### Symptom: `/healthz` is 503 with `"status":"degraded"` and `"db":true`

The database is up, but it doesn't match the node's role. The body says
`"node_role":"replica"` either way, because the node can't take uploads.
`dc logs --tail 50 hrserv` says which way round it is.

**"NODE_ROLE is replica but Postgres is not a standby".** Uploads are refused. **This database may
be the live one, so don't delete or re-seed anything yet.** Find out from the README and the
owner which node is the primary, then:

- **This node is the primary, promoted from a replica:** it lost its setting. Put
  `NODE_ROLE=primary` back in `docker/.env`, then `dc up -d hrserv`. `promote_replica.sh` can't
  help here; it will say "This is not a replica".
- **This node is the primary and was set up as one:** its compose file edit was probably lost.
  Use the steps under the next symptom.
- **A failover is in progress:** this shows briefly while `promote_replica.sh` runs. If it
  lasts, run the script again.
- **Another node is the primary, and it is answering uploads:** this replica runs on an empty or
  detached database. Dump it first, then seed it again (`docs/NEW_NODE_SETUP.md` Step 6).

**"NODE_ROLE is primary but Postgres is a standby".** Uploads fail. A replica has a leftover
`NODE_ROLE=primary`: delete that line from `docker/.env`, then `dc up -d hrserv`. Don't
promote it to clear this.

### Symptom: "Node is not the write primary" (503)

The node answering `api.hrfunc.org` is running as a replica. If it is supposed to be
the primary, its role setting is probably wrong or was lost.

```bash
curl -sS https://api.hrfunc.org/healthz      # node_role says "replica"
cat ~/.hrserv/node.env                       # macOS: which role file does it boot from?
grep -c -- --print-role /opt/hrserv/deploy/launchd/bin/hrserv-up.sh   # macOS: 0 means the file above is not read yet
type dc                                      # which role file does the alias use?
```

Only if the README and the owner agree that this machine is the primary: on a node that was
set up as a primary, set `COMPOSE_ROLE_FILE=docker-compose.primary.yml` in that file. (If the
grep printed 0, the role is still an edit inside the script: see `deploy/launchd/README.md`
§"Moving a node whose role is still an edit of the script".) On
a **promoted replica**, leave the file alone and check that `docker/.env` has
`NODE_ROLE=primary`. Then restart as described under "Cloudflare 502 or 503" below. If another machine
is the primary, the hostname points at the wrong tunnel. **Never make a second
node primary to clear this error.**

### Symptom: tunnel shows "Inactive" in Cloudflare dashboard

The `cloudflared` container is down or can't reach Cloudflare.

```bash
dc ps                                # is cloudflared up?
dc logs --tail 100 cloudflared       # what was the last connection state?
# Look for "Registered tunnel connection" — should see 4 of them.
# If you see "context deadline exceeded" or DNS errors, network is bad.
```

If the container is up but unregistered: rotate the tunnel token via the
Cloudflare dashboard and update `TUNNEL_TOKEN` in `docker/.env`, then
`dc up -d cloudflared`.

### Symptom: Cloudflare 502 or 503 after a host reboot / network change

Recurred on 2026-05-15 after jib-jab was physically relocated. Symptom:
`cloudflared` and `postgres` containers report healthy, but `hrserv` is
`unhealthy`. External requests get Cloudflare 502. If `/healthz` answers with `"db":true`, this is
a role mismatch instead, and a restart won't fix it: see "`/healthz` is 503" above.

> **macOS/Colima node?** The systemd/journalctl commands below have no
> meaning there. **First check the role**, because the recovery command restarts the
> stack in whatever role this file names:
> `cat ~/.hrserv/node.env` (and the `--print-role` grep from "Node is not the write primary"
> above: 0 means the role is still the edit inside the script). On a node set
> up as a primary it must say `docker-compose.primary.yml`; on a promoted replica,
> `docker-compose.replica.yml`. Then: recovery is
> `sudo launchctl kickstart -k system/com.hrfunc.hrserv` (the
> `systemctl restart hrserv` equivalent), escalation is restarting the
> VM and then the stack (`deploy/launchd/README.md` §"Restart the Colima VM";
> a plain `kickstart` without `-k` can do nothing there), and the boot
> logs live in `/opt/hrserv/logs/launchd-*.log`. Full ladder:
> `deploy/launchd/README.md` §Troubleshooting.

**Root cause** (identified after parallel review): docker's restart
manager brings containers up before the host network is fully ready AND
bypasses compose's `depends_on: service_healthy` gate. hrserv's lifespan
tries to dial postgres over a half-ready bridge, `create_pool` raises,
and the container goes unhealthy. `dc restart hrserv` doesn't fix it
because (a) restart doesn't re-trigger depends_on gating and (b) the
broken pool state may persist across the restart.

**Permanent fix** (merged May 2026):
1. `hrserv/main.py` lifespan uses `create_pool_with_retry` (10 attempts
   with 1→30s backoff, ~2 minutes total).
2. `hrserv/db.py` `create_pool` sets `command_timeout=30s` and
   `max_inactive_connection_lifetime=30s` so stale TCP sockets are
   recycled aggressively.
3. Dockerfile healthcheck `--start-period=60s` (was 10s) gives the retry
   loop room to succeed.
4. Dockerfile CMD `--workers 1` (was 2) eliminates uvicorn's
   multi-worker partial-startup edge cases.
5. New `deploy/hrserv.service` systemd unit replaces `restart:
   unless-stopped` as the boot-time controller. Runs `dc down` then
   `dc up -d` after `network-online.target`, so every boot is equivalent
   to the working manual recovery.

**Installing it on a Linux node** — three layers,
ALL needed. Skip any one and the same outage recurs:

```bash
cd /opt/hrserv
git pull --ff-only origin main

# (1) WiFi must auto-connect at boot — install NetworkManager if not present.
# Skip if the node is on Ethernet or already has working network-online.target.
sudo apt install -y network-manager
sudo systemctl enable NetworkManager NetworkManager-wait-online
sudo nmcli device wifi connect "SSID" password "PASSWORD"   # save it as auto-connect

# (2) Make Docker wait for Tailscale to assign the tailnet IP before
# trying to bind it on Postgres' container.
sudo mkdir -p /etc/systemd/system/docker.service.d
sudo cp deploy/docker.service.d/wait-for-tailscale.conf \
    /etc/systemd/system/docker.service.d/
sudo systemctl daemon-reload

# (3) HRServ stack systemd unit (runs `dc down && dc up -d` after the
# network is fully up, replacing reliance on compose's restart policy
# for boot ordering only):
sudo cp deploy/hrserv.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable hrserv
# Don't `systemctl start` yet — that would dc down + up while you're
# in this terminal. The next host reboot picks it up.

# Rebuild the hrserv image to pick up the Dockerfile changes:
dc build hrserv
dc up -d hrserv     # picks up retry + timeouts + workers=1
```

After install, the manual `dc down && dc up -d` recovery should become
rare. If you do still see this symptom, follow the legacy procedure:

```bash
cd /opt/hrserv
dc down          # NO -v flag. Named volumes persist.
sleep 3
dc up -d
sleep 30         # give the retry loop time
dc ps
```

### Symptom: a researcher reports "Upload failed: Invalid API key"

HRServ rejected the frontend's key. Either `HRFUNC_API_KEY` on Render doesn't match
an active row in `api_keys`, or that row was revoked or is past its `expires_at`, or this node has a different
database from the one the key was minted in (keys don't carry over to a fresh
primary). Compare the two with `docs/KEY_ROTATION.md` §"Verifying values match".

### Cloudflare Access token check

Cloudflare Access signs a token for every request it lets through. HRServ verifies it
on each upload: the signature against the team's public keys, and that it was issued
for the upload application. A request that reaches HRServ some other way, or with a
made-up `Cf-Access-*` header, is refused whatever API key it carries.

Two values in `docker/.env` make this work, the same on every node:

- `CF_ACCESS_TEAM_DOMAIN`: Zero Trust dashboard, Settings, the team domain, written as
  `your-team.cloudflareaccess.com` with no `https://`.
- `CF_ACCESS_AUD`: Zero Trust dashboard, Access, Applications, the application that
  covers `/upload_json`, "Application Audience (AUD) Tag".

`hrserv` refuses to start if either is missing, and its log names them:
`dc logs hrserv | grep CF_ACCESS`. Postgres and the tunnel still start, so
`api.hrfunc.org/healthz` answers 502 until it is fixed. After changing them,
`dc up -d hrserv`.

A wrong value is quieter than a missing one: `hrserv` starts, `/healthz` stays green, and
every upload is refused. So after setting or changing either value, check both:

1. The team domain: `dc logs hrserv | grep 'Cloudflare Access keys'` must show
   "Holding N Cloudflare Access keys" from this start, and no "Could not fetch".
2. The AUD tag: send an upload request through Access with the real service token and a
   made-up API key. It writes nothing, because the token is checked before the key:

   ```bash
   curl -sS -X POST https://api.hrfunc.org/upload_json \
     -H "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID" \
     -H "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET" \
     -H "X-API-Key: not-a-real-key"
   ```

   "Invalid API key" means the token check passed. "Cloudflare Access token is not valid"
   means `CF_ACCESS_AUD` is wrong. On a replica this can't be tried, because a replica
   refuses uploads before it looks at the token: compare its two values with the primary's.

HRServ fetches the team's public keys from
`https://<team domain>/cdn-cgi/access/certs` and keeps them in memory, so the `hrserv`
container needs outbound HTTPS. It fetches them at startup and again when they are an
hour old; if Cloudflare can't be reached it goes on using the ones it has. Cloudflare
rotates the keys about every six weeks; a new one is picked up by itself.

| What the frontend shows | Meaning |
|---|---|
| "Cloudflare Access headers missing" | The request reached HRServ without passing through Access: check the tunnel's hostname and the Access application's path |
| "Cloudflare Access token is not valid" | Passed through Access, but for another application or team: `CF_ACCESS_AUD` or `CF_ACCESS_TEAM_DOMAIN` is wrong. `dc logs hrserv \| grep 'token refused'` gives the reason |
| "Cannot verify Cloudflare Access right now" | HRServ doesn't hold the key that signed the token and could not fetch it: check outbound HTTPS from the container, and that the team domain is spelled right. It tries again after ten seconds |

### Symptom: replication lag growing

Check `pg_stat_replication` on the primary
— if `state` is not `streaming`, the replica disconnected. If `state` is
`streaming` but LSN columns are diverging, the replica is slower than the
primary's write rate. Usually means CPU or I/O on the replica is
overloaded; not common at HRF ingest volume.

## Things that go wrong — bigger

For these, follow the dedicated runbook:

- HRServ stack is wedged and a restart doesn't fix it → start with
  `dc down && dc up -d` (preserves named volumes).
- The primary is unreachable / dead → `docs/FAILOVER.md`. Read its status
  banner first; it also covers having no replica to promote.
- Need to restore from backup → `docs/BACKUP_RESTORE.md`.

## Render-side ops

The hrfunc-web service runs on Render:

- **Logs** → `upload forwarded OK` for each success; `backend rejected upload` (with
  status and body) or `upload forward failed` for failures. `upload forward timed out,
  trying once more` means HRServ gave no answer within 10 seconds and the same upload was
  sent again; HRServ may then log that `stored_filename` twice with one id.
- **Environment** → `HRFUNC_UPLOAD_URL`, `HRFUNC_API_KEY`, `HRFUNC_ACCESS_CLIENT_ID`,
  `HRFUNC_ACCESS_CLIENT_SECRET`, plus `SECRET_KEY` and `SMTP_*`.

  What a rejected status means:

  | Status | Likely cause |
  |---|---|
  | 401 `Invalid API key` | `HRFUNC_API_KEY` doesn't match an active key (`docs/KEY_ROTATION.md`) |
  | 401 or 403 from Cloudflare | Access refused the service token; check `HRFUNC_ACCESS_*` |
  | 401 or 503 naming Cloudflare Access, plain text | HRServ's own token check: §"Cloudflare Access token check" |
  | 400 | The JSON was rejected; the body says why |
  | 413 | Over 5 MB once the envelope is added. hrfunc-web checks the same limit before forwarding, so seeing this means the two limits no longer agree |
  | 503 `Server is busy` | HRServ got no database connection within 2 seconds: more uploads at once than it has connections, or Postgres is not answering (then `/healthz` is 503 too). Nothing was stored; a retry is safe. If it keeps happening with no burst of uploads, look for a stuck query: `dc exec -T postgres psql -U postgres -d hrserv -c "SELECT pid, state, now() - query_start AS running, left(query, 60) FROM pg_stat_activity WHERE datname = 'hrserv';"` |
  | 503 `Node is not the write primary` | The node is running as a replica (see that symptom above) |
  | 302 | Cloudflare Access sent the upload to its login page: the `hrserv-upload` app has no Service Auth policy, or stopped accepting the token |
  | 404 | The tunnel's route for `api.hrfunc.org` doesn't cover `/upload_json` (it must be `^/(healthz\|upload_json)$`) |
  | 200 | Something other than HRServ answered: the body had no `"ok": true`. Check `HRFUNC_UPLOAD_URL` |
- **Events** → most recent deploy commit hash and status
- **Shell** (paid plans only) → check that a variable's bytes match, as in
  `docs/KEY_ROTATION.md`
- **Manual Deploy → Deploy latest commit** when env-var changes don't
  auto-trigger a redeploy

## Things to NOT do casually

- **Don't `dc down -v`** — the `-v` flag wipes the named Postgres volume.
  Everything is gone. Use `dc down` (without `-v`) for restarts.
- **Don't revoke the frontend's `api_keys` row** without rotating
  `HRFUNC_API_KEY` on Render first. See `docs/KEY_ROTATION.md`.
- **Don't edit `pg_hba.conf` or `docker/postgres/node/pg_hba.conf` by hand for replication
  peer changes** — use `scripts/configure_pg_hba.sh <new-ip>` (on a macOS primary
  `--docker-range`: a tailnet IP there locks the replica out). Git ignores the node's file, so
  nothing would show a rule added to it by hand; the boot scripts report one but do not
  stop it loading (§"Check a node's replication rule").
- **Don't change passwords in `docker/.env` after Postgres first boot**
  without also running `ALTER ROLE` inside psql. Postgres bakes the
  passwords into role definitions during initdb.
- **Don't push an API key's plaintext (or any secret) into any
  git repo.** Use the password manager + Render env vars + the node's
  `docker/.env` (which is gitignored).

## Where things live

| Thing | Path / location |
|---|---|
| HRServ install, every node | `/opt/hrserv` |
| Postgres data | named volume `hrserv_pg_data_primary` (`hrserv_pg_data_replica` on a node set up as a replica) |
| `.env` (gitignored) | `/opt/hrserv/docker/.env` |
| Safety dump of the unused legacy DB (hrserv-1) | `/var/backups/legacy-hrfuncdb/` |
| Production backups | `~/.hrserv/backups/nightly` on the primary, `~/hrserv-backups/nightly` on each peer |
| Cloudflare tunnel UUID | `4af4fd9c-0510-447d-b1a1-ec9704969988` (hrserv-1) |
| Cloudflare team URL | `maxim-mini.cloudflareaccess.com` |
| Tailscale IP of a node | `tailscale status`; never written here, this repo is public |
| Render service | hrfunc-web |
| Password manager labels | `HRSERV_*` prefix (TUNNEL_TOKEN, ACCESS_*, API_KEY, POSTGRES_PASSWORD, DB_PASSWORD, REPLICATOR_PASSWORD) |
