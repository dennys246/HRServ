# Adding a new HRServ node

How to bring up an additional HRServ node — as a **test replica**, a
**production replica** (real DR), or a **fresh primary** (see "Path B"
below). Steps are written for both supported OSes; where they differ, each
step carries a Linux and a macOS variant.

**Which machine is primary now?** See the README's "Current status". This guide says
"the current primary" and "the new node" throughout, because roles move between
machines. Node names are machine names, never roles; only `api.hrfunc.org`
encodes "who is production".

## OS quickstart — where the paths diverge

Both OSes follow the same step numbers; this table is the map of every
divergence, each learned the hard way on big-mac-mini (2026-07-15):

| Concern | Linux (Debian reference) | macOS (Apple Silicon reference) |
|---|---|---|
| Container runtime | `curl get.docker.com \| sh` (includes buildx) | `brew install colima docker docker-compose docker-buildx` + wire CLI plugins; **buildx is separate and required** |
| Runtime start | dockerd via systemd | `colima start --activate=false --mount ~:w --mount /opt/hrserv:w ...` — **the repo MUST be mounted into the VM** or bind mounts silently become empty dirs; **never let colima switch the host's Docker context** (shared host) |
| Tailscale | apt package (systemd unit) | Homebrew tailscaled as root LaunchDaemon — **never the GUI app** (needs login) |
| Postgres host bind | `${TAILSCALE_IP}:5432` (role compose files) | `127.0.0.1:15432` via `docker/docker-compose.macos.yml` — **always pass it as a second `-f`**; tailnet IPs don't exist inside the Colima VM |
| Boot orchestration (Step 9.5) | systemd units in `deploy/` | launchd chain in `deploy/launchd/` (`sudo deploy/launchd/install.sh`) |
| Host prereqs | — | **FileVault OFF**, `pmset -a sleep 0 autorestart 1`, auto-update reboots off |
| Serving replication to a peer | pg_hba `<peer-ip>/32` rule (Step 4) | `tailscale serve` + `configure_pg_hba.sh --docker-range` (Step 4) |
| Port pre-flight | `ss -tlnp` | `lsof -iTCP -sTCP:LISTEN` + `docker ps` (co-tenant containers can squat ports) |

Universal rules, any OS: repo lives at `/opt/hrserv`, owned by the operator
(never `sudo git`); `.env` values unquoted; write the node's replication
rule before first boot (Step 9); the deliberate-reboot drill (twice,
hands-free) is the real acceptance test.

## Path B — standing up a fresh PRIMARY

When there is no existing cluster to replicate from — first node ever, DR
after total loss (accepting the data loss), or an empty-dataset cutover
like 2026-07-15 — the flow is shorter:

1. Steps 0–3 (pre-flight, runtime, Tailscale, clone) and Step 7 (`.env`),
   but the compose file everywhere is `docker-compose.primary.yml`
   (macOS: plus the override; write `COMPOSE_ROLE_FILE=docker-compose.primary.yml` to
   `~/.hrserv/node.env` in Step 9.5-mac).
2. Step 8 (tunnel) — and this node DOES get the `api.hrfunc.org` public
   hostname (path `^/(healthz|upload_json)$` → `http://hrserv:8000`) plus its per-node
   `<node>.hrfunc.org` healthz hostname. DNS CNAMEs target the tunnel's
   **UUID** (`<uuid>.cfargotunnel.com`) — a wrong UUID is Cloudflare error
   1016. The path must include `upload_json`: until 2026-12-29 the live route allowed
   only `healthz`, so every upload got a 404 while monitoring stayed green.
3. Step 9 + 9.5 (bring-up + boot chain + reboot drills).
   **Restoring a backup? Stop here** and follow `docs/BACKUP_RESTORE.md` §"Restore for
   real": it brings back the existing key, and would delete one minted now.
4. Mint the frontend's key: `dc exec hrserv hrserv-mint-key --label
   render-frontend`, then set `HRFUNC_API_KEY` on Render (hrfunc-web).
5. Smoke-test a real upload through hrfunc.org; unpause/point the
   UptimeRobot production monitor; per-node monitor per
   `docs/MONITORING.md`.

Everything below this line is the replica path (Path A).

For the long-form history of the first Linux node, see
`docs/PHASE_2A_HRSERV1_SETUP.md`.

## Decide upfront: test or production?

| | Test replica | Production replica |
|---|---|---|
| Purpose | Validate replication mechanics before production stakes | Real DR for the current primary |
| Data | Non-canonical; can be wiped + rebuilt freely | Canonical from the moment it catches up |
| Location | Same building as the primary OK | At least one must be in a different building/site |
| Receives backups | Not needed | Yes (Step 12) |
| When deleted | When prod replica arrives | Never (or when retired) |

> **Replicating from a macOS primary?** Its Postgres listens on loopback only, and sees the
> peer as a Docker address. Step 4 has its own commands for that.
>
> **Different processors (ARM and x86)?** Postgres's documentation says a primary and its
> replica must have the same architecture. We replicate across them anyway: tested on
> 2026-12-30 with our schema, in both directions, through two promotions (same checksums,
> clean `amcheck`). The known breakage is in `pg_trgm` indexes, because the two processors
> order some characters differently. **Don't add `pg_trgm`, or any extension with its own
> index type, while the nodes differ.** The nightly dumps don't depend on any of this.
>
> **Re-seeding a machine that used to be primary?** Fence it first: stop its stack
> and remove the `api.hrfunc.org` hostname from its tunnel, so it can't take uploads.

## Prerequisites

Before starting, on the new box:

- **Linux** (x86_64 or arm64) — full procedure including boot-chain orchestration
  (Step 9.5) is supported. Debian 13 (Trixie) is the reference distribution.
- **macOS** — supported via Colima (NOT Docker Desktop — Desktop needs a
  logged-in GUI session, which defeats headless reboot resilience) plus the
  launchd boot chain in `deploy/launchd/` (Step 9.5-mac). One structural
  caveat: Postgres cannot bind the tailnet IP under Colima, so every compose
  command on macOS adds `-f docker/docker-compose.macos.yml` (the Step 3
  alias bakes this in). FileVault must be off.
- Network access to Cloudflare (outbound HTTPS + QUIC on 443) and the
  Tailscale coordination server.
- Disk: at least 40 GB free on the filesystem Docker keeps its data on (Linux), or room on
  the Mac's disk for a 60 GB Colima VM disk (Step 1). The alert threshold is 10 GB free
  (`docs/MONITORING.md` §"Disk space on the primary"), so a node needs room well above it:
  on 2026-12-31 big-mac-mini had 12 GB in use on its VM disk, almost none of it the database.
- An SSH path you (the operator) can reach.

On the current primary, you need:

- Working `dc` alias and the stack running (`dc ps` shows healthy)
- Postgres `REPLICATOR_PASSWORD` from `docker/.env` saved in your password
  manager (will need to type it on the new node)
- The new node's tailnet IP, once Tailscale joins (see Step 2)

## Step 0 — Pre-flight on the new node

```bash
# OS / arch:
uname -a

# Free disk. Want at least 40 GB on Linux. If /var/lib/docker is or will be on its own
# filesystem, measure that one instead:
df -h /

# Anything already on the ports we'll need? (5432, 8000, 80, 443)
sudo ss -tlnp | grep -E ':(5432|8000|80|443)\b' || echo "(clear)"

# Docker + Tailscale present?
docker --version 2>/dev/null || echo "no docker yet"
tailscale --version 2>/dev/null || echo "no tailscale yet"
```

macOS notes: `ss` doesn't exist — use
`sudo lsof -iTCP -sTCP:LISTEN -n -P | grep -E ':(15432|8000|80|443)\b'`
(HRServ's host bind is 15432 on macOS, per `docker/docker-compose.macos.yml` —
a busy 5432 is fine and expected if the box hosts other projects). Also
check for container-side squatters: `docker --context colima ps --format '{{.Names}}\t{{.Ports}}'`.
And `df -h /` measures the Mac's disk, which only has to hold the VM's disk. What bounds
Postgres is the Colima VM disk you'll size in Step 1 (`--disk 60`). It can be grown later
but not shrunk. Once the stack is up, measure it from inside the container, as
`docs/MONITORING.md` §"Disk space on the primary" says: `colima ssh -- df -h /` reports the
VM's small root disk, not the data disk.

If 5432 is occupied by a host-level Postgres, follow `PHASE_2A` Step 0a
(`sudo systemctl stop postgresql && sudo systemctl disable postgresql`)
before continuing.

## Step 1 — Install Docker (skip if present)

Linux one-liner:
```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
newgrp docker
docker version
```

macOS (Colima):
```bash
brew install colima docker docker-compose docker-buildx
# Wire the CLI plugins per `brew info docker-compose` (cliPluginsExtraDirs
# in ~/.docker/config.json — covers buildx too), then:
# The --mount flags are REQUIRED (and replace Colima's defaults, hence ~
# too): without /opt/hrserv mounted in the VM, the postgres config
# bind-mounts silently become empty directories and postgres crash-loops.
# --activate=false is REQUIRED on a shared host: colima otherwise switches
# the host's current Docker context, which co-tenant projects pin (see
# deploy/launchd/README.md "Key macOS differences" item 4). HRServ always
# addresses its engine as `docker --context colima` instead.
colima start --activate=false --cpu 2 --memory 4 --disk 60 --mount ~:w --mount /opt/hrserv:w
docker compose version
docker buildx version   # REQUIRED: the hrserv image build uses BuildKit
                        # (RUN --mount); Homebrew's docker doesn't bundle
                        # buildx the way Linux Docker does
```

## Step 2 — Install Tailscale and join

Linux:
```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
tailscale ip -4
```

macOS — use Homebrew tailscaled as a system daemon, **NOT the GUI app**: the
GUI app only starts after a user logs in, so with it the Step 9.5-mac boot
chain waits forever on every headless reboot. (Everything works
interactively either way, which is exactly why this bites at drill time.)
```bash
brew install tailscale
sudo brew services start tailscale       # root LaunchDaemon (needed for utun)
sudo tailscale up --operator="$USER"     # lets you run the CLI without sudo
tailscale ip -4
```

Record the new node's tailnet IP (e.g., `100.64.x.x`). You'll plug it into
two places: the primary's replication rule (Step 4) and this node's
`.env` (`PRIMARY_TAILSCALE_IP` and `TAILSCALE_IP`).

**Disable key expiry NOW** in https://login.tailscale.com/admin/machines —
otherwise the box drops off the tailnet every 180 days and replication
breaks silently.

## Step 3 — Clone the repo

```bash
sudo mkdir -p /opt/hrserv
sudo chown $USER /opt/hrserv
cd /opt/hrserv
git clone https://github.com/dennys246/HRServ.git .
git checkout main

# The `dc` alias these docs use (docs/OPERATIONS.md), pointing at the REPLICA compose file:
echo "alias dc='docker compose -f docker/docker-compose.replica.yml'" >> ~/.bashrc
source ~/.bashrc
```

On macOS, the alias must also include the Colima port-binding override and
name HRServ's engine explicitly — the host's current Docker context belongs
to whichever co-tenant set it (and lands in `~/.zshrc`):

```bash
echo "alias dc='docker --context colima compose -f /opt/hrserv/docker/docker-compose.replica.yml -f /opt/hrserv/docker/docker-compose.macos.yml'" >> ~/.zshrc
source ~/.zshrc
```

## Step 4 — On the current primary: open replication to this peer

This is the one cross-node coordination step. On the current primary, with the new
node's tailnet IP (from Step 2):

```bash
cd /opt/hrserv

# If the first command fails, stop: its message says what is wrong, and the owner decides.
# (A checkout from before the rule file existed: docs/OPERATIONS.md §"Moving a node whose
# replication rule is an edit of `pg_hba.conf`".)
./scripts/configure_pg_hba.sh --check
./scripts/configure_pg_hba.sh --print

./scripts/configure_pg_hba.sh 100.64.X.Y   # ← new node's tailnet IP
# Expected: host    replication     replicator     100.64.X.Y/32  scram-sha-256

# Tell Postgres on the primary to read it. No restart is needed
# (check `type dc` first: it must name the file that node runs from, which is
# docker-compose.replica.yml on a promoted replica):
dc exec -T postgres psql -U postgres -d hrserv -c 'SELECT pg_reload_conf()'
```

Then check Postgres took it: `docs/OPERATIONS.md` §"Check a node's replication rule".

**On a macOS primary,** use these instead. The peer's connection arrives from Docker's gateway,
so a rule for its tailnet IP never matches; `--docker-range` allows Docker's addresses. Any
tailnet device, any process on the Mac and possibly a co-tenant's container can then try to log
in as `replicator`, which can copy the whole database, so its password must be long and random.
A tailnet access rule that lets only the replica reach port 5432 narrows this further.

```bash
./scripts/configure_pg_hba.sh --docker-range
dc exec -T postgres psql -U postgres -d hrserv -c 'SELECT pg_reload_conf()'
tailscale serve --bg --tcp 5432 tcp://127.0.0.1:15432   # peers dial tailnet port 5432
tailscale serve status                                  # any other entries belong to co-tenants
```

To undo it: `tailscale serve --tcp=5432 off`, never `tailscale serve reset`, which also removes
the co-tenants' entries.

The rule lives in `docker/postgres/node/pg_hba.conf`, which git ignores: this repo is
public, and the file can hold a real tailnet IP. No pull, checkout or reset touches it;
`git clean -x` and `git stash -a` delete it, so never run those on a node. Record the value
in your password manager or private notes.

## Step 5 — On the current primary: ensure a replication slot exists

A slot makes the primary keep every change until the replica has it. Without one,
`wal_keep_size` keeps only the last 1 GB. `max_slot_wal_keep_size` (4 GB) stops an absent
replica from filling the primary's disk: past that the slot is lost (below). If a replica is
gone for good, drop its slot: `SELECT pg_drop_replication_slot('<name>');`

```bash
# On the current primary:
dc exec postgres \
    psql -U postgres -d hrserv -c \
    "SELECT pg_create_physical_replication_slot('hrserv_2');"

# Verify:
dc exec postgres \
    psql -U postgres -d hrserv -c \
    "SELECT slot_name, slot_type, active, wal_status FROM pg_replication_slots;"
```

Replace `hrserv_2` here and in Step 6 with the new node's machine name (`hrserv_1`
for jib-jab). Slot names use underscores, not hyphens.

### If a slot is lost

`wal_status` says `lost`, and the replica can't catch up. **Never seed onto a lost slot:** it
appears to work and streams, but the slot keeps nothing, so the next short outage breaks the
replica again. Do all of this:

1. On the primary: `SELECT pg_drop_replication_slot('<name>');`, then create it again as above.
2. On the replica: `dc down` (never `-v`). Check that `/healthz` on the primary says `primary`
   and that this machine is not it, then `docker volume rm hrserv_pg_data_replica`, that one only.
3. Step 6, then start it again and repeat Step 10.

## Step 6 — On the new node: bootstrap the data dir via pg_basebackup

This is the one-time copy that seeds the replica from the primary. Run on
the new node:

```bash
cd /opt/hrserv

# Create the docker volume in advance so basebackup can write to it.
docker volume create hrserv_pg_data_replica

# Capture the primary tailnet IP:
PRIMARY_TS_IP=100.64.X.Y     # the CURRENT primary's tailnet IP, from `tailscale status`; never this node's own
read -s -p "REPLICATOR_PASSWORD: " REPLICATOR_PW; echo

# Run pg_basebackup inside a throwaway postgres container that writes into the volume.
docker run --rm \
    -v hrserv_pg_data_replica:/var/lib/postgresql/data \
    -e PGPASSWORD="$REPLICATOR_PW" \
    postgres:16.16-trixie \
    pg_basebackup \
        -h "$PRIMARY_TS_IP" \
        -U replicator \
        -D /var/lib/postgresql/data \
        -X stream \
        -S hrserv_2 \
        -R \
        -P -v

unset REPLICATOR_PW
```

What each flag does:
- `-X stream` — stream WAL during backup (no risk of WAL gap)
- `-S hrserv_2` — use the slot we created in Step 5
- `-R` — write `standby.signal` and a partial `postgresql.auto.conf` with
  `primary_conninfo`. Marks the dir as a standby.
- `-P -v` — progress + verbose; useful for the initial sync

This can take seconds to many minutes depending on DB size.

## Step 7 — Configure `.env` on the new node

```bash
cp .env.example docker/.env
chmod 600 docker/.env
$EDITOR docker/.env
```

Fill in:
```
POSTGRES_PASSWORD=<same as the primary's POSTGRES_PASSWORD>
HRSERV_DB_PASSWORD=<same as the primary's HRSERV_DB_PASSWORD>
REPLICATOR_PASSWORD=<same as the primary's REPLICATOR_PASSWORD>

TAILSCALE_IP=<this node's tailnet IP from Step 2>
PRIMARY_TAILSCALE_IP=<the current primary's tailnet IP>
REPLICA_TAILSCALE_IP=<this node's own IP — nothing reads it; kept for symmetry>

TUNNEL_TOKEN=<new tunnel token from Step 8 below>

CF_ACCESS_TEAM_DOMAIN=<the Zero Trust team domain, e.g. your-team.cloudflareaccess.com>
CF_ACCESS_AUD=<the upload Access application's AUD tag>
```

The last two are the same on every node, and come from the Cloudflare dashboard, so they
can be found even when the primary is gone. `hrserv` will not start without them: see
`docs/OPERATIONS.md` §"Cloudflare Access token check", which also says how to check them.

If this node will serve `/healthz` to a frontend on a hostname other than
`hrfunc.org` / `www.hrfunc.org` (e.g. a staging frontend), also set:
```
CORS_ORIGINS=https://hrfunc.org,https://www.hrfunc.org,https://staging.hrfunc.org
```
Otherwise the default allowlist covers production and you can leave it unset.

Note on password symmetry: the Postgres role passwords (`POSTGRES_PASSWORD`,
`HRSERV_DB_PASSWORD`, `REPLICATOR_PASSWORD`) effectively come from the
primary via streaming replication — the replica's data dir is a copy of
the primary's, so role definitions match by construction. The replica's
`docker-entrypoint.sh` will SKIP its initdb step entirely because the data
dir is already populated by `pg_basebackup`, which means these env values
are not actually used for first-boot role creation on the replica.

In practice you should still set them to match the primary's values, because:
- if you ever wipe the data dir and re-bootstrap, initdb WILL run on the
  fresh dir using these values
- the values appear in error messages and logs, so having them match
  reduces operator confusion
- the `hrserv` app on the replica reads `HRSERV_DB_PASSWORD` to connect to
  Postgres — so this one DOES matter for HRServ-to-Postgres auth even
  during normal operation

## Step 8 — Cloudflare Tunnel for the new node

The new node has its own tunnel + connector. DNS for `api.hrfunc.org`
stays pointed at the current primary's tunnel until manual failover (per
`docs/FAILOVER.md`). The replica's tunnel just sits idle in DNS but is
ready when needed.

1. https://one.dash.cloudflare.com → Networks → Tunnels → Create a tunnel
2. Cloudflared connector → name it `hrserv-2` (or whatever this node is)
3. Docker tab → copy the long token after `--token`
4. Save to password manager as `HRSERV_2_TUNNEL_TOKEN`. Paste into
   `docker/.env` as `TUNNEL_TOKEN`.
5. **Do NOT add `api.hrfunc.org` to this tunnel.** During normal operation
   the replica's tunnel takes no uploads; failover adds that route. Do add
   this node's own `<node>.hrfunc.org`, `/healthz` only, and its monitor:
   `docs/MONITORING.md` §"Per-node monitors".

## Step 9 — Bring up the stack

**First, on any fresh clone:** write this node's replication rule, or Postgres will refuse
to start: the tracked `docker/postgres/pg_hba.conf` includes
`docker/postgres/node/pg_hba.conf`, which only exists once this has run:

```bash
./scripts/configure_pg_hba.sh 127.0.0.1
```

`127.0.0.1` is the parking value: it parses cleanly and authorizes no real
replication peer. The real peer replaces it only when THIS node serves
replication (post-promotion; see Step 4, which differs on macOS).

On a re-clone of a node that already serves a replica, `127.0.0.1` locks the replica out:
use the value recorded for that node.

If Docker got there first (a `dc up` before this step), it created
`docker/postgres/node/` as an empty folder owned by root, and the script cannot write into
it: remove that folder with `sudo rmdir docker/postgres/node` and run the script again.

On macOS, also add `--context colima` and `-f docker/docker-compose.macos.yml`
to every command below (or just use the `dc` alias from Step 3, which
includes both) — the replica file alone tries the tailnet-IP bind that cannot
work under Colima, and the bare `docker` CLI talks to whatever engine the
host's current context points at.

```bash
cd /opt/hrserv
docker compose -f docker/docker-compose.replica.yml up -d
sleep 5
docker compose -f docker/docker-compose.replica.yml ps
docker compose -f docker/docker-compose.replica.yml logs --tail 30 postgres
docker compose -f docker/docker-compose.replica.yml logs --tail 30 hrserv
```

Expected log signals:
- `postgres`: lines about `started streaming WAL from primary at ...`
- `hrserv`: `HRServ 0.1.0 started; node_role=replica db_pool=1-8`
- `cloudflared`: `Registered tunnel connection` (4 entries)

## Step 9.5 — Wire the boot chain for clean reboots (Linux only)

The replica's `docker-compose.replica.yml` also binds Postgres to
`${TAILSCALE_IP}:5432:5432`, so it inherits the exact same boot race that
hit jib-jab on 2026-05-16: Docker starts before tailscaled finishes
assigning the tailnet IP → port allocation fails → containerd kills the
container → manual `systemctl restart` needed to recover.

This step installs the same three-layer boot orchestration that
`PHASE_2A_HRSERV1_SETUP.md` §9a uses on hrserv-1. On macOS, skip to
Step 9.5-mac instead.

### 9.5.i — WiFi auto-connect at boot (Debian)

If this box is on WiFi (not wired), install NetworkManager so the WiFi
profile comes up automatically at boot:

```bash
sudo apt install -y network-manager
sudo nmcli device wifi connect "<SSID>" password "<PWD>"
sudo nmcli connection modify "<SSID>" 802-11-wireless.cloned-mac-address permanent
sudo nmcli connection modify "<SSID>" 802-11-wireless.powersave 2
sudo systemctl mask networking
sudo chmod -x /etc/wpa_supplicant/ifupdown.sh
```

Why all those steps: see `docs/NETWORK_TROUBLESHOOTING.md` — bad WiFi boot
state can mimic dozens of unrelated symptoms.

### 9.5.ii — Make Docker wait for Tailscale

```bash
sudo mkdir -p /etc/systemd/system/docker.service.d
sudo cp /opt/hrserv/deploy/docker.service.d/wait-for-tailscale.conf \
    /etc/systemd/system/docker.service.d/
sudo systemctl daemon-reload
```

This installs `tailscale wait` as an ExecStartPre on docker.service with
`TimeoutStartSec=120`. Docker won't start until `tailscale0` is bindable,
and if Tailscale stays unhealthy for >2 minutes the unit fails cleanly
rather than hanging boot.

**Precondition before install**: verify `which tailscale` returns
`/usr/bin/tailscale` (apt-installed). If Tailscale is installed via static
binary or another path, edit the drop-in's `ExecStartPre=` line to match
before copying.

### 9.5.iii — Install the HRServ stack systemd unit

```bash
cd /opt/hrserv
sudo cp deploy/hrserv.service /etc/systemd/system/

# Name this node's compose file. Without it the unit fails to start, on purpose: the wrong
# file starts a different database. A "Path B" node uses docker-compose.primary.yml.
sudo mkdir -p /etc/systemd/system/hrserv.service.d
printf '[Service]\nEnvironment=COMPOSE_ROLE_FILE=docker-compose.replica.yml\n' |
    sudo tee /etc/systemd/system/hrserv.service.d/role.conf
sudo systemctl daemon-reload
sudo systemctl enable hrserv
# Don't `systemctl start hrserv` from the same terminal you used
# `dc up -d` from in Step 9 — the unit would `dc down` your running stack.
# The next host reboot picks it up naturally.
```

A promotion does not change this setting; only re-seeding the node as a replica does
(`docs/FAILOVER.md` §"The one rule").

### Verify with a deliberate reboot

```bash
sudo reboot
# Wait ~60-90 seconds, then SSH back in and:
uptime -s                        # it really rebooted
systemctl is-active hrserv       # active; wait while it says activating
cd /opt/hrserv
docker compose -f docker/docker-compose.replica.yml ps   # all three up; postgres and hrserv healthy
docker inspect -f '{{range .Mounts}}{{.Name}} {{end}}' hrserv-postgres-1   # hrserv_pg_data_replica
journalctl -u docker -b 0 | grep 'tailscale wait'        # drop-in fired at boot
```

Touch nothing before you check. `failed` is a failure even if the containers run, because
Docker also restarts them by itself. Don't run `docker inspect` without `-f`: its full output
holds the passwords. Once the replica is set up, also run the `/healthz` call in Step 11 and
`scripts/check_replica.sh`, which must print nothing and exit 0. Do the drill twice in a row:
boot races don't always show the first time. On a Path B node, use the primary file and
expect `hrserv_pg_data_primary`.

If `hrserv.service` is `failed` after reboot, see
`docs/NETWORK_TROUBLESHOOTING.md` "SSH from Mac to jib-jab is hanging" — the
diagnostic ladder there applies to any reboot-clean failure on the boot chain.

## Step 9.5-mac — Wire the boot chain for clean reboots (macOS / Colima)

The launchd equivalent of Step 9.5, using two LaunchDaemons that run before
login (no auto-login needed): `com.hrfunc.colima` (waits for the tailnet IP,
then runs the Colima VM in the foreground) and `com.hrfunc.hrserv` (waits for
dockerd, then a clean `compose down && up -d`). Full design rationale,
host-hygiene checklist (FileVault OFF, `pmset autorestart`, Homebrew
tailscaled as a system daemon instead of the GUI app), and troubleshooting
live in `deploy/launchd/README.md` — read it once before installing.

```bash
# One-time host settings (details in deploy/launchd/README.md):
sudo pmset -a sleep 0 displaysleep 10 autorestart 1
fdesetup status        # must be Off

# If colima is currently under brew services, hand ownership to our daemon:
brew services stop colima 2>/dev/null || true

# This node's role, kept outside the repository so no pull can change it.
mkdir -p ~/.hrserv
# A replica (the usual case). On Path B, a fresh primary, do NOT run this line:
echo 'COMPOSE_ROLE_FILE=docker-compose.replica.yml' > ~/.hrserv/node.env
# Path B only, a node set up as a primary:
#   echo 'COMPOSE_ROLE_FILE=docker-compose.primary.yml' > ~/.hrserv/node.env

sudo /opt/hrserv/deploy/launchd/install.sh
```

The boot script starts the compose file named in `~/.hrserv/node.env` and refuses to start
anything without it (`deploy/launchd/README.md` §"This node's role"). The installer ends by
printing which file the node boots from: check it is the one you meant, and that `type dc`
names the same file.

The installer checks preconditions, renders your username into the plists,
and installs them WITHOUT starting anything — the next reboot activates the
chain.

Then set up the alert for a VM that dies: `docs/MONITORING.md` §"Mac VM alert".

### Verify with a deliberate reboot

Run the drill in `deploy/launchd/README.md` §"Verify with a deliberate reboot", at least
twice in a row: boot races don't always fire on the first try. That section holds the pass
criteria. `last exit code = 0` alone is not one of them.

## Step 10 — Verify replication is healthy

On the current primary:
```bash
dc exec postgres psql -U postgres -d hrserv -c \
    "SELECT client_addr, state, sent_lsn, write_lsn, flush_lsn, replay_lsn, sync_state
     FROM pg_stat_replication;"
```

Expected: one row with the new node's tailnet IP as `client_addr`, `state =
streaming`, all four LSN columns within a few bytes of each other, `sync_state
= async`.

On the new node (the replica):
```bash
dc exec postgres psql -U postgres -d hrserv -c "SELECT pg_is_in_recovery();"
# Expect: t

dc exec postgres psql -U postgres -d hrserv -c \
    "SELECT pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()) AS lag_bytes;"
# Expect: 0 or very small
```

Test write propagation: on the primary, INSERT a sentinel row into a test
table; on the new node, SELECT it within 1–2 seconds. (Or just upload a
fresh HRF through hrfunc.org and check `hrf_submissions` on both.)

On a macOS primary `client_addr` is the Docker gateway, not the new node's tailnet IP.

### Get told when replication stops

`/healthz` on the replica stays green when it loses its primary, so set up a heartbeat. First
do `docs/MONITORING.md` §"Before adding a healthchecks.io check", or its alert reaches nobody.
Then in healthchecks.io (or similar) add a check with a period of 5 minutes and a grace of 15,
and on the replica:

```bash
mkdir -p ~/.hrserv && chmod 700 ~/.hrserv
(umask 077; echo 'REPLICA_PING_URL=<its ping URL>' > ~/.hrserv/replica.env)
/opt/hrserv/scripts/check_replica.sh; echo "exit $?"     # no output and exit 0
# Now check that the dashboard shows the ping: a mistyped URL can also answer 200.
crontab -e
```

```
*/5 * * * * /bin/bash /opt/hrserv/scripts/check_replica.sh >> $HOME/.hrserv/replica-check.log 2>&1
```

The URL works like a password. The script prints only when something is wrong, so the log stays
small. Each replica needs its own check and URL. A Mac replica needs a launchd job for this,
which doesn't exist yet (`docs/FOLLOWUPS.md`).

## Step 11 — Verify HRServ on the new node correctly refuses writes

The replica's HRServ runs with `NODE_ROLE=replica`. It should 503 on
`/upload_json`:

```bash
# From the new node, hit its local hrserv:
docker compose -f docker/docker-compose.replica.yml exec hrserv \
    python -c "
import urllib.request, urllib.error
try:
    urllib.request.urlopen('http://127.0.0.1:8000/upload_json', data=b'', timeout=3)
except urllib.error.HTTPError as e:
    print('status', e.code, e.read().decode()[:200])
"
# Expect: status 503 Node is not the write primary
```

`/healthz` should still respond 200:
```bash
docker compose -f docker/docker-compose.replica.yml exec hrserv \
    python -c "import http.client as h; c = h.HTTPConnection('127.0.0.1', 8000); c.request('GET', '/healthz'); print(c.getresponse().read().decode())"
# Expect: {"status":"ok","db":true,"node_role":"replica"}
# "degraded" with "db":true means the database isn't a standby: docs/OPERATIONS.md
```

## Step 12 — Backups (if this is a production replica)

For a test replica, skip.

Backups run on the primary and are copied to its peers, so a replica only receives them.
To make this node a peer, follow `docs/BACKUP_RESTORE.md` §Setup, step 2, and add it to
`BACKUP_PEERS` on the primary. Its instructions assume Linux: macOS has no `rrsync`.

At least one peer must be at a different site from the primary. Until the restore drill
has passed, backups don't count.

## Step 13 — Update memory + docs

- `docs/PHASE_2A_HRSERV1_SETUP.md`'s "Lessons learned" — append a dated
  entry for what surprised you setting up this node.
- README "Current status", and the owner's private status note (see
  AGENTS.md §"Private notes") — record which machine now has which role.

## Common pitfalls

| Symptom | Likely cause |
|---|---|
| `pg_basebackup: error: connection to server ... failed` | the primary's replication rule not updated or not reloaded (Step 4), or REPLICATOR_PASSWORD wrong, or tailnet route broken |
| `postgres` container on new node crashloops with `could not find primary` | `primary_conninfo` in `postgresql.auto.conf` (written by `pg_basebackup -R`) has wrong host/password |
| Replica's `pg_is_in_recovery()` returns `f` | `standby.signal` missing from data dir |
| Replica lag grows unboundedly | Slot wasn't created on primary, or the `replicator` role can't authenticate so streaming silently dies |
| `Updated to new configuration` for tunnel never logs on the new node | TUNNEL_TOKEN wrong, or the new tunnel was deleted in the dashboard |

When in doubt, check `pg_stat_replication` on the primary first — it tells
you whether the replica is even connected.
