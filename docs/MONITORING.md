# Monitoring HRServ

What to monitor, recommended tools, alerting thresholds. The external
`/healthz` monitors (UptimeRobot, alerting through Pushover) were set up
alongside the July 2026 move; the README has the current status. Under "Beyond
uptime", only the replica heartbeat is automatic.

## The single most important monitor

**An external check on `https://api.hrfunc.org/healthz`.** Without it, if HRServ
goes down at 3am, no one notices until a researcher tries to upload and gets an
error. HRServ is the only receiver, so nothing else catches the upload.

`/healthz` reuses its last database check for up to 2 seconds, so its answer can be that old.
A 503 with `"db": false` means that check failed: the database is down, or every connection
was busy for 3 seconds, in which case uploads are being refused with "Server is busy" too.

`/healthz` answers 503 when the database is down, or when it doesn't match the node's role: a
"primary" on a read-only standby, or a "replica" on a database that isn't one. It is still
green on a healthy replica, which refuses uploads. So the production monitor must alert on
**both** a status other than 200 and a missing `"node_role":"primary"`. The keyword alone is
not enough: a primary whose database is down still says `primary`, with a 503.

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
   - Alert when the keyword `"node_role":"primary"` is missing, and on a 503
     (HRServ answers 503 when its database is down or doesn't match its role)
3. Alert contacts: your email + SMS
4. Add a second monitor for `https://hrfunc.org/` (or `www.hrfunc.org/`)
   — covers the frontend's availability too

Result: 5+ minutes of downtime → email/SMS. Resolves itself when health
returns.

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

## Backup heartbeat

The nightly backup requests `BACKUP_PING_URL` only after every copy is verified. Use a
monitor that alerts when the request does NOT arrive (healthchecks.io, or a "heartbeat"
monitor in BetterStack or UptimeRobot): expect one every 24 hours, with 3 hours' grace, and
send it to the same contacts as PROD. The URL works like a password, so keep it in
`backup.env`, not here. Setup: `docs/BACKUP_RESTORE.md`.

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
2. Verify: `curl -sS https://<node>.hrfunc.org/healthz`. `node_role` should be the role
   that machine currently has.
3. UptimeRobot: Keyword monitor, keyword `"status":"ok"` (alert when
   missing), 5-min interval, 2 consecutive failures before alerting.

`hrserv-2.hrfunc.org` (big-mac-mini) exists, and the upload page's status indicator
polls it too. `hrserv-1.hrfunc.org` (jib-jab) does not yet (`docs/FOLLOWUPS.md`).

Keep alerts distinguishable — a replica blip must not read like production
down at 3am:

| Monitor name | URL | Alert contacts | Severity |
|---|---|---|---|
| HRServ PROD | `https://api.hrfunc.org/healthz` | Pushover + email | SEV1 — wake up Denny |
| One per machine | `https://<node>.hrfunc.org/healthz` | email only | SEV2 — business hours |
| Frontend | `https://hrfunc.org/` | Pushover + email | SEV1 |

Pushover hookup: use UptimeRobot's native Pushover alert contact if the
plan offers it; otherwise Pushover's email gateway (a `@pomail.net`
alias created in Pushover's settings) as an email contact works on any
tier.

After a failover the monitors need no edits: the PROD monitor
follows the hostname, and per-machine monitors don't encode a role. Check that the new
primary has a per-machine monitor. Expect reboot drills on a node to trip its
per-node monitor briefly — that's the alert chain working, not an
incident.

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
per year. But the docker layer cache also grows. Check monthly:

```bash
df -h /
du -sh /var/lib/docker/volumes/hrserv_pg_data_*/ 2>/dev/null
```

Alert threshold: < 10 GB free on the data partition.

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
- **HRServ container logs**: only as long as the container runs
  (`dc logs` shows what's currently buffered, not historical)
- **Postgres logs**: inside the container, lost on `dc down`
- **No structured persistent log store** anywhere

Suggested mitigations, in priority order:

1. **Docker logging driver with rotation** — configure
   both role files with:
   ```yaml
   logging:
     driver: json-file
     options:
       max-size: 10m
       max-file: 5
   ```
   on each service. At least keeps recent logs accessible across container
   restarts.

2. **A nightly log archive** — `docker compose logs hrserv > /var/log/hrserv/hrserv-$(date).log`
   via cron, with `logrotate` keeping 30 days. Gives you offline-grepable
   logs.

3. **Render log download** — Render exposes a "Logs → Download" feature
   for time windows. Useful after an incident, before the logs age out.

4. (Future) **Loki + Grafana** or a similar SaaS — overkill for current
   scale.

## Render-side monitoring

Render has its own metrics page per service (CPU, memory, request rate).
Worth knowing about but not the primary signal — the application-level
signals (`upload forwarded OK` lines, `hrf_submissions` rows) are more meaningful for
our use case.

## Alerting thresholds — first draft

Until you've run the system for a while and have a sense of normal:

| Alert | Threshold | Severity |
|---|---|---|
| `/healthz` returns non-200 | 2+ consecutive checks (~10 min) | SEV1 — wake up Denny |
| Tunnel "Inactive" in Cloudflare dashboard | 5 min | SEV2 |
| `hrf_submissions` no new rows | 7+ days during active period | SEV3 — investigate during normal hours |
| Disk on the primary < 5GB free | once | SEV2 |
| Replica heartbeat missing | 15+ min | SEV2 |

Adjust as you learn what "normal" looks like.

## What's NOT worth monitoring (over-alerting trap)

- transient single-request 5xx — happens; investigate only if pattern emerges
- Cloudflare Access "challenged" hits from bots scanning `/upload_json` —
  expected background noise from internet scanners (see hrfunc-web Render
  logs flood for examples)
- Daemon thread count on hrfunc-web — currently unbounded, will be a
  problem under sustained burst; monitor only if a real burst happens
