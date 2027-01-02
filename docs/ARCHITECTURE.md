# HRServ architecture

High-level system overview for new operators. Read this first before touching
production. See `BOOTSTRAP.md` for the original design rationale; see
`docs/OPERATIONS.md` for day-to-day work.

## The 30-second picture

```
  Researcher          hrfunc-web                   HRServ (current primary)
  with HRFunc  POST   (Flask on Render)   POST     api.hrfunc.org
  estimates   ─────▶  hrfunc.org         ─────▶    Cloudflare Access + Tunnel
                      adds _hrf_submission           ▼
                                                   hrserv container (FastAPI)
                                                     ▼
                                                   Postgres 16: hrf_submissions
```

A researcher runs `montage.save("study_HRFs.json")` from the HRFunc library
on their machine. They upload that JSON through hrfunc.org's web UI. The
Flask app (`hrfunc-web`) augments the JSON with a `_hrf_submission` envelope
(submitter email, study, DOI, filenames, experimental context) and forwards
the augmented payload to HRServ, which validates and stores it.

HRServ has been the only receiver since the 2026-05-14 cutover. Before that,
hrfunc-web also wrote to a legacy backend (`flask.jib-jab.org`); that code was
removed. `docs/SHADOW_WINDOW.md` is the record of that period.

## The three repos

| Repo | What it is | Where it runs |
|---|---|---|
| **HRFunc** (`pip install hrfunc`) | Python library for estimating hemodynamic response functions from fNIRS data. Produces `montage.save()` JSON files. | Researchers' own machines. |
| **hrfunc-web** | Flask web app — guides/docs site + upload form. Augments uploaded JSON with submitter metadata and forwards it to HRServ. | Render (`hrfunc.org`, `www.hrfunc.org`). |
| **HRServ** (this repo) | FastAPI receiver. Validates + persists augmented uploads in Postgres. Eventually serves read endpoints for the HRtree. | Homelab nodes. The README's "Current status" says which one is primary. |

## Auth — three independent layers

Every write to `/upload_json` must clear all three:

1. **Cloudflare Access service token** at the edge. Validates
   `CF-Access-Client-Id` + `CF-Access-Client-Secret`. Misconfigured request
   never reaches the origin. Configured per-app in the Cloudflare dashboard
   (`hrserv-upload` Access app with `Service Auth` policy). HRServ then
   verifies the token Access signs for the request (signature, issuer,
   audience, expiry), so a request that got round Access, or a forged
   `Cf-Access-*` header, is refused: `docs/OPERATIONS.md` §"Cloudflare Access
   token check".
2. **App-level `x-api-key`** looked up by HRServ in the `api_keys` table by
   its SHA-256. Plaintext is one-time-mint via `scripts/mint_key.py`; only
   the hash ever persists server-side. Scope check requires `ingest`.
3. **Body validation** — JSON parses, root is dict-or-list, NaN/Infinity
   rejected, `_hrf_submission` envelope warn-logged-if-missing, 5 MiB max,
   `stored_filename` extractable for idempotent inserts.

Losing any one layer doesn't compromise the others. This was a live
defense-in-depth proof during Phase 2a debugging: Access policies briefly
shipped with 0 attached policies → all `/healthz` requests 302-redirected
even though HRServ's own auth would have responded 200.

## Topology

Two nodes by design: a primary that takes every write, and a streaming replica at
a different site. The README's "Current status" is the one place that says which
machine has which role, and whether the replica is running.

- `hrserv-1` is `jib-jab` (Linux x86_64).
- `hrserv-2` is `big-mac-mini` (macOS + Colima).

**Node naming convention:** `hrserv-1`, `hrserv-2` are role-agnostic
machine identities. After a failover the names stay put even though roles
swap. Role-specific filenames (`docker-compose.primary.yml`,
`docker-compose.replica.yml`, `primary.conf`, `replica.conf`) keep numbers
OUT — they describe the role a node was set up in, not which physical box.

## Storage

Postgres 16 in a docker container. The named volume depends on the compose file:
`hrserv_pg_data_primary` or `hrserv_pg_data_replica`. A promoted replica keeps its file and
volume; only `NODE_ROLE` in its `docker/.env` changes ([FAILOVER.md](FAILOVER.md)).
Schema (per `migrations/`):

- `api_keys` — `id TEXT PRIMARY KEY` (this column is what the `mint_key --label X` CLI calls the "label" — same thing, different layer), `key_sha256` (what auth looks up), `key_hash` (unused leftover from before migration 0002; see OPERATIONS), `scopes TEXT[]`, `created_at`, `revoked_at`, `expires_at` (optional end date; a key past it is refused like a revoked one).
- `hrf_submissions` — id (BIGSERIAL), stored_filename (UNIQUE), uploaded_at,
  hot-extracted columns (`submitter_email`, `study`, `doi`),
  `api_key_id` FK, `client_ip` (INET), `size_bytes`, `content_sha256`
  (sha256 of the augmented JSON bytes), `content` (JSONB).
- Indexes: `uploaded_at DESC`, `study`, `doi WHERE NOT NULL`,
  `submitter_email`, **GIN on `content jsonb_path_ops`** (for future
  `content @> '{...}'` lookups when read endpoints land).

**JSONB roundtrip caveat:** Postgres reformats JSONB internally — strips
whitespace, sorts keys, deduplicates. So `content_sha256` (sha256 of
incoming bytes) will NOT match `sha256(jsonb_text(content))` after a SELECT.
The hash is "what was uploaded" provenance, not a recomputable checksum.

**GIN opclass caveat:** `jsonb_path_ops` supports `@>` only, not `?` /
`?|` / `?&` / `@@`. Future read endpoints must phrase filters as
`content @> '{"_hrf_submission":{"task":"flanker"}}'` not
`content -> '_hrf_submission' ->> 'task' = 'flanker'`. The latter works
but seq-scans.

## Network

- **Inbound public traffic** to HRServ goes ONLY through Cloudflare Tunnel.
  No host ports are published for the application. The tunnel connector
  (`cloudflared` container) opens an outbound QUIC connection to Cloudflare
  POPs; ingress traffic rides those connections back.
- **Tailscale** is the private network between nodes, for nightly backups and Postgres replication. On
  Linux, Postgres binds the node's tailnet IP. On macOS that address doesn't
  exist inside Colima's VM, so Postgres binds loopback and needs
  `tailscale serve` to accept a peer (`deploy/launchd/README.md`).
- **`pg_hba.conf`** is the same on every node. Who may replicate from a node is one line in
  `docker/postgres/node/pg_hba.conf`, which that file includes, `scripts/configure_pg_hba.sh`
  writes and git ignores. Without it Postgres refuses to start.

## What's running where

| Service | Container | Host port | Notes |
|---|---|---|---|
| `postgres` | postgres:16.16-trixie | Linux: `${TAILSCALE_IP}:5432`; macOS: `127.0.0.1:15432` | Never public |
| `hrserv` | hrserv:local (built locally) | 8000 internal only | uvicorn `--workers 1` |
| `cloudflared` | cloudflare/cloudflared:2026.11.2 | none (outbound only) | Authenticates with `TUNNEL_TOKEN` |

Compose project name is `hrserv` (intentionally role-agnostic — survives
role flips).

## Key dependencies & versions

- Python 3.12 in the HRServ container (3.13 OK locally for tests)
- asyncpg ≥0.30
- pydantic + pydantic-settings ≥2.x
- FastAPI ≥0.115
- Postgres 16, one exact version on every node (named in the compose files)

## Cross-cutting design choices

1. **Idempotent writes.** Same `stored_filename` and same bytes → same `id`
   returned. Lets the frontend retry safely if a forward times out. The same
   name with different bytes is refused with 409 and the stored row is kept.
2. **Plain-text error bodies.** Every 4xx/5xx returns a one-line plain-text
   reason — the frontend does `flash(f"Upload failed: {resp.text}")`.
   `_validation_error_to_plaintext` and `_unhandled_exception_to_plaintext`
   in `hrserv/main.py` enforce this for every error path.
3. **Format-agnostic ingest.** HRServ doesn't depend on the HRFunc library;
   it only checks JSON shape + `_hrf_submission` presence. Library version
   bumps don't force server redeploys.
4. **NODE_ROLE required (no default).** Misconfigured node fails to start
   instead of silently picking the wrong role.

See also:
- `BOOTSTRAP.md` — the original design doc
- `docs/PHASE_2A_HRSERV1_SETUP.md` — first-node standup runbook
- `docs/NEW_NODE_SETUP.md` — adding additional nodes
- `docs/OPERATIONS.md` — day-to-day
- `docs/KEY_ROTATION.md` — API key lifecycle
- `docs/FAILOVER.md` — manual failover (read its status banner first)
- `docs/BACKUP_RESTORE.md` — backups and restore
- `docs/SHADOW_WINDOW.md` — historical: the pre-cutover validation period
- `docs/FOLLOWUPS.md` — deferred items
