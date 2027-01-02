# Monitoring HRServ

What to monitor, recommended tools, alerting thresholds. The external `/healthz`
monitors run in UptimeRobot: production, and one per machine. The table in §"Per-node
monitors" says how each must be set. The backup heartbeat and the Mac VM alert are
automatic too; under "Beyond uptime", only the replica heartbeat is.

## The single most important monitor

**An external check on `https://api.hrfunc.org/healthz`.** Without it, if HRServ
goes down at 3am, no one notices until a researcher tries to upload and gets an
error. HRServ is the only receiver, so nothing else catches the upload.

`/healthz` reuses its last database check for up to 2 seconds, so its answer can be that old.
A 503 with `"db": false` means that check failed: the database is down, or every connection
was busy for 3 seconds, in which case uploads are being refused with "Server is busy" too.

`/healthz` answers 503 when the database is down, or when it doesn't match the node's role: a
"primary" on a read-only standby, or a "replica" on a database that isn't one. It is still
green on a healthy replica, which refuses uploads. So the production monitor must alert when
this text is missing, exactly as written:

```
"status":"ok","db":true,"node_role":"primary"
```

`"status":"ok"` alone would pass on a replica, and `"node_role":"primary"` alone on a primary
whose database is down. `tests/test_health.py` pins the text to what the app sends, but can't
see UptimeRobot: if the text has to change, the owner must edit the PROD monitor when the new
code is deployed, or it pages. Changing `"status":"ok"` affects the per-machine monitors too.

Recommended (any of these work; pick whichever you'll actually keep
running):

| Service | Free tier | Setup time |
|---|---|---|
| **UptimeRobot** | 50 monitors @ 5-min interval | 5 min |
| **BetterStack** | 10 monitors @ 3-min interval | 10 min |
| **Cron-poll on a different VPS** | depends on your VPS | 30 min |

Setup (UptimeRobot example):

1. Sign up at uptimerobot.com (free)
2. Add monitor:
   - Type: Keyword
   - URL: `https://api.hrfunc.org/healthz`
   - Interval: 5 minutes
   - Alert when the keyword above is missing, after 2 failed checks in a row
3. Alert contacts: Pushover + email
4. Add a second monitor for `https://hrfunc.org/` (or `www.hrfunc.org/`)
   — covers the frontend's availability too

Result, with checks 5 minutes apart: an outage of 10 minutes or more always alerts, between
5 and 10 minutes after it starts. One shorter than 5 minutes never alerts; one between 5 and
10 alerts only if two checks land in it. Of those, only a Mac VM that dies is covered, by its
own alert (§"Mac VM alert"): the per-node monitors wait for two checks too, and the other
heartbeats watch the replica and the backups. A
primary that fails in short spells, such as a restart loop, alerts only when two checks in a
row happen to fail. Resolves itself at the first check after health returns.

The owner changed it to this on 2026-12-31 from alerting on the first failed check, which
could page for any restart on the primary whose gap a check landed in, and for a single
busy moment (the 503 described above).

This timing is the PROD monitor's setting as the owner reported it on 2026-12-31. No test
can see UptimeRobot: to re-check, open the HRServ PROD monitor's settings there and compare
them with the table in §"Per-node monitors". If they differ, UptimeRobot is right and this
page is wrong.

## The upload route

`/healthz` can also be green while the tunnel blocks uploads: that is what happened until
2026-12-29. Without credentials, `https://api.hrfunc.org/upload_json` must answer **403**
(Cloudflare Access). A 302 means Access has lost its service-token policy. A 403 doesn't
prove the tunnel route works, because Access answers first, so after any change to the
tunnel also send a test upload through hrfunc.org.

`/healthz` also says nothing about HRServ's own Access token check: with a wrong
`CF_ACCESS_AUD`, or no way to fetch Cloudflare's keys, it stays green while uploads are
refused. `docs/OPERATIONS.md` §"Cloudflare Access token check" has the two checks to make
after changing those values.

## Before adding a healthchecks.io check

Connect healthchecks.io to the owner's phone first: in the project that holds the checks, open
Integrations and add Pushover and email. Without an integration a check still turns "down" on
the website, but nobody gets a message. That was the state of the Mac VM check when it was first
set up on 2027-01-01, and it was noticed only because the owner looked for the message of a
drill. Integrations belong to one project, so a check in another project needs its own.

For every check, see that the integrations are on under its Notification Methods, then make it
fail once and wait for the message on the phone. Seeing the event on the website is not enough.
The check must be up first: one that is already down, new or paused can stay silent. Run the
line for that check on the machine that sends its pings:

```bash
(. ~/.hrserv/vm.env; curl -fsS -m 10 -d test "$VM_PING_URL/fail")
(. ~/.hrserv/replica.env; curl -fsS -m 10 -d test "$REPLICA_PING_URL/fail")
(. ~/.hrserv/backup.env; curl -fsS -m 10 -d test "$BACKUP_PING_URL/fail")
```

The VM and replica checks clear at their next ping, within about 5 minutes. The backup check
stays down, and so can't report a missed backup, until the next backup succeeds: run
`/opt/hrserv/scripts/backup.sh` right after the test. Each must then send an "up" message.

## Backup heartbeat

The nightly backup requests `BACKUP_PING_URL` only after every copy is verified. Use a
monitor that alerts when the request does NOT arrive (healthchecks.io, or a "heartbeat"
monitor in BetterStack or UptimeRobot): expect one every 24 hours, with 3 hours' grace, and
send it to the same contacts as PROD (§"Before adding a healthchecks.io check"). The URL works
like a password, so keep it in `backup.env`, not here. Setup: `docs/BACKUP_RESTORE.md`.

## Mac VM alert

On a Mac, `deploy/launchd/bin/colima-up.sh` restarts a Colima VM that dies, usually too
quickly for the monitors above to notice. It reports to a check of its own in healthchecks.io:

- a heartbeat when the VM comes up, then every 5 minutes while Lima reports it running
- a failure as soon as it sees that the VM died, about 45 seconds after the death. If the VM
  dies a fourth time within an hour, it is left down and the message says so. A failure that
  can't be sent goes out later, before the next heartbeat

So "down" followed by "up" a few minutes later means the VM died and came back: read
`logs/vm-death-<time>.log`. "Down" that stays means the VM is still down, or the Mac is off or
offline, or nothing is watching the VM (it was stopped on purpose, or started by hand). "Up"
says only that the VM runs, not that HRServ does: that is the PROD monitor's job.

A normal reboot is over before the check notices. If the VM will be down for more than 15
minutes, stop it first and then pause the check: a heartbeat resumes a paused check. A crash or
power cut of the whole Mac looks like a reboot: if it is back within 15 minutes, this check says
nothing.

Setup: in healthchecks.io add a check with a period of 5 minutes and a grace of 15, and send it
to the same contacts as PROD. Each Mac needs its own. Then on the Mac:

```bash
mkdir -p ~/.hrserv && chmod 700 ~/.hrserv
(umask 077; echo 'VM_PING_URL=<its ping URL>' > ~/.hrserv/vm.env)
```

Put only the URL there, without `?` or anything after it. The dashboard must then show a ping,
within 5 minutes, or on a new Mac after the reboot that starts the boot chain: a mistyped URL
also answers 200, so the log can't tell. Then send one failure by hand, as in §"Before adding a
healthchecks.io check", and wait for both messages on the phone.

No restart is needed if the running `colima-up.sh` is one that has this alert.
Another service works only if adding `/fail` to its heartbeat URL reports a failure. The URL
works like a password, so keep it out of this repository.

## Per-node monitors — added 2026-07-15

The production monitor above watches `api.hrfunc.org`, i.e. **whichever
node currently holds production** — it follows the hostname through a
failover with no edits. To also watch one specific machine, give its tunnel a
monitoring-only hostname named for the machine:

1. Zero Trust dashboard → Networks → Tunnels → **that node's own tunnel** →
   Public Hostname (or "Published applications") → Add: subdomain `<node>` (e.g.
   `hrserv-1`), domain `hrfunc.org`, **path `healthz`**, service `HTTP` →
   `hrserv:8000`. The path restriction 404s everything else at the edge. Leave
   the `api.hrfunc.org` route alone: moving it is a failover action.
   If the tunnel already has the route but the name doesn't resolve, add only the DNS record:
   a proxied CNAME from `<node>` to `<that tunnel's UUID>.cfargotunnel.com`.
2. Verify: `curl -sS https://<node>.hrfunc.org/healthz`. `node_role` should be the role
   that machine currently has.
3. UptimeRobot: Keyword monitor, keyword `"status":"ok"` (alert when
   missing), 5-min interval, 2 consecutive failures before alerting.

`hrserv-2.hrfunc.org` (big-mac-mini) exists, and the upload page's status indicator
polls it too. `hrserv-1.hrfunc.org` (jib-jab) exists too.

Keep alerts distinguishable — a replica blip must not read like production
down at 3am:

| Monitor name | URL | Keyword | Alerts after (5-min interval) | Alert contacts | Severity |
|---|---|---|---|---|---|
| HRServ PROD | `https://api.hrfunc.org/healthz` | the full text above | 2 failed checks in a row | Pushover + email | SEV1 — wake up Denny |
| HRServ big-mac-mini | `https://hrserv-2.hrfunc.org/healthz` | `"status":"ok"` | 2 failed checks in a row | email only | SEV2 — business hours |
| HRServ jib-jab | `https://hrserv-1.hrfunc.org/healthz` | `"status":"ok"` | 2 failed checks in a row | email only | SEV2 — business hours |
| Frontend (recommended) | `https://hrfunc.org/` | none | not recorded here | Pushover + email | SEV1 |

Pushover hookup: use UptimeRobot's native Pushover alert contact if the
plan offers it; otherwise Pushover's email gateway (a `@pomail.net`
alias created in Pushover's settings) as an email contact works on any
tier.

After a failover the monitors need no edits: the PROD monitor
follows the hostname, and per-machine monitors don't encode a role. Check that the new
primary has a per-machine monitor.

**The old primary's monitor stays down until that machine is rebuilt. If it turns green before
`docs/FAILOVER.md` Step 7, the machine has probably come back as a second primary:** do Step 1,
items 2 and 3, at once. No monitor says so directly.

The PROD monitor and the per-node monitors all wait for two failed checks in a row, so
what stops HRServ or Postgres briefly (a reboot drill, a deploy, a restart after a config
change) should not alert: about two minutes for a reboot, seconds for a restart. An alert
means two checks 5 minutes apart both failed: one gap longer than 5 minutes, or two short
ones that each caught a check (two reboots or restarts close together). Don't assume it is
the planned work: check the primary, starting with the triage order in
`docs/OPERATIONS.md`. A PROD alert that has already cleared still means uploads failed for
more than 5 minutes, or twice in a row.

## Beyond uptime — what else to track

### Submission rate

A daily counter of `hrf_submissions` rows added. Drops to zero unexpectedly
= something is wrong upstream (frontend, Cloudflare, DNS).

Implementation today: manual psql query. Future: a tiny scheduled job
that emails a daily summary.

```bash
# Daily count for the past 7 days:
dc exec postgres psql -U hrserv -d hrserv -c \
    "SELECT date_trunc('day', uploaded_at) AS day, count(*)
     FROM hrf_submissions
     WHERE uploaded_at > now() - interval '7 days'
     GROUP BY day ORDER BY day DESC;"
```

### Disk space on the primary

The data dir grows with every submission. With JSONB ~10-50 KB per row
and (rough estimate) ~10 submissions per week, growth is slow — gigabytes
per year. But the docker layer cache also grows, by default on the same disk.

The fastest thing to fill it is neither: while the replica is away, the primary keeps the
changes it has missed, up to 4 GB (`max_slot_wal_keep_size`, `docs/NEW_NODE_SETUP.md` Step 5).
If the disk does fill, Postgres stops and uploads fail; the PROD monitor is then the first
and only alert.

Check monthly, on the node, with the stack up. The first command shows the disk the database is on and how much
of it is free; the second, how much the database uses:

```bash
dc exec -T postgres df -h /var/lib/postgresql/data
```

```bash
dc exec -T postgres du -sh /var/lib/postgresql/data
```

Ask from inside the container, as above: it reports the filesystem the database's volume is
on, whatever the node. On a Mac that is the Colima VM's data disk, whose size is the DISK
column of `colima list` for the `default` profile, so neither of these measures it:

- `df -h /` on the Mac measures the Mac's own disk, which can be nearly empty while the
  VM's is full.
- `colima ssh -- df -h /` measures the VM's root filesystem, a separate and smaller one.

On big-mac-mini on 2026-12-31 the data disk was 59G with 45G free, and the database used
114M of it: the rest is images and whatever else runs in that VM. It is shared with every
other stack there, a co-tenant's included.

If the Postgres container is not running, the commands above fail. Measure the same
filesystem from outside it: on a Mac `colima ssh -- df -h /var/lib/docker`, on Linux
`df -h /var/lib/docker` (Docker's default data directory).

Threshold: less than 10 GB free on that disk. Nothing watches it: this is a check by hand,
and no alert fires (`docs/FOLLOWUPS.md`, "Nothing watches a node's disk").

The same two commands work on a replica, with its own `dc` alias. Run them there too: a full
disk on the replica stops replication (the replica heartbeat then alerts), and jib-jab's disk
also holds a year of backups.

### Postgres replication lag

Check `pg_stat_replication` on the primary:

```bash
dc exec postgres psql -U postgres -d hrserv -c \
    "SELECT client_addr, state,
            pg_wal_lsn_diff(sent_lsn, replay_lsn) AS lag_bytes
     FROM pg_stat_replication;"
```

The alert for this is a heartbeat: `scripts/check_replica.sh` runs on the replica every 5
minutes and reports only while it is connected and applying what it receives, so silence means
that replication stopped or the replica is down. Setup: `docs/NEW_NODE_SETUP.md` Step 10.

### Tailscale connectivity

Both nodes should appear as `online` in `tailscale status` on each other.
Lost tailnet connectivity → replication breaks silently.

```bash
tailscale status | grep -v offline
```

Alert: peer node not shown as online.

### Tailscale key expiry

Node keys expire after 180 days by default, which drops the node off the
tailnet. Every node should show expiry disabled in
https://login.tailscale.com/admin/machines.

### Cloudflare tunnel health

Render dashboard for hrfunc-web won't show this — it's on the Cloudflare
side. Quick check:

```bash
# From any external client:
curl -sS https://api.hrfunc.org/healthz
# 200 + JSON = tunnel + HRServ both healthy
# 530 / 502 = tunnel connector died on the primary
# 522 = tunnel itself is up but origin (cloudflared) can't reach hrserv:8000
```

Status is also visible in the Cloudflare dashboard → Networks → Tunnels.
"Healthy" with 4 connections = good.

## Log retention (or lack thereof)

The biggest observability gap:

- **Render logs**: ~7 days on free tier (varies)
- **HRServ, Postgres and cloudflared container logs**: only as long as the container
  exists, and only its newest 50 MB: both role files cap every service's log at 5 files of
  10 MB. `dc down`, which every boot runs, deletes them. A flood of refused requests can push
  older lines out within hours, and refused attempts are recorded nowhere else
- **No structured persistent log store** anywhere

The log cap is there to protect the disk, not to keep history. It takes effect when a
container is next recreated: the first `dc up -d` after the pull replaces all three
containers, Postgres included, so uploads fail for some seconds (`docs/OPERATIONS.md`
§"Restart a service after a config change"); otherwise at the next boot. `dc restart` does
not apply it.

Suggested mitigations, in priority order:

1. **A nightly log archive** — `docker compose logs hrserv > /var/log/hrserv/hrserv-$(date).log`
   via cron, with `logrotate` keeping 30 days. Gives you offline-grepable
   logs.

2. **Render log download** — Render exposes a "Logs → Download" feature
   for time windows. Useful after an incident, before the logs age out.

3. (Future) **Loki + Grafana** or a similar SaaS — overkill for current
   scale.

## Render-side monitoring

Render has its own metrics page per service (CPU, memory, request rate).
Worth knowing about but not the primary signal — the application-level
signals (`upload forwarded OK` lines, `hrf_submissions` rows) are more meaningful for
our use case.

## Alerting thresholds — first draft

Only the PROD row is a live setting (§"Per-node monitors"). The rest are a first draft,
until you've run the system for a while and have a sense of normal:

| Alert | Threshold | Severity |
|---|---|---|
| PROD keyword missing | 2 failed checks in a row (checks run every 5 min) | SEV1 — wake up Denny |
| Tunnel "Inactive" in Cloudflare dashboard | 5 min | SEV2 |
| `hrf_submissions` no new rows | 7+ days during active period | SEV3 — investigate during normal hours |
| Disk on the primary < 10 GB free (checked by hand; no monitor: `docs/FOLLOWUPS.md` "Nothing watches a node's disk") | once | SEV2 |
| Replica heartbeat missing | 15+ min | SEV2 |
| Mac VM died, or its heartbeat missing | at once, or 15+ min | SEV2; SEV1 on the primary if it stays down |

Adjust as you learn what "normal" looks like.

## What's NOT worth monitoring (over-alerting trap)

- a transient 5xx on a single upload request — happens; investigate only if a pattern
  emerges. A single failed `/healthz` check is the same kind of noise, which is why the
  `/healthz` monitors wait for two
- Cloudflare Access "challenged" hits from bots scanning `/upload_json` —
  expected background noise from internet scanners (see hrfunc-web Render
  logs flood for examples)
- Daemon thread count on hrfunc-web — currently unbounded, will be a
  problem under sustained burst; monitor only if a real burst happens
