# AGENTS.md

Instructions for every coding agent and contributor working on HRServ, whatever the tool. HRServ is a FastAPI
service that accepts HRF JSON uploads from the `hrfunc-web` frontend and stores them in Postgres.

This is the only place for rules. `CLAUDE.md` just imports this file, for Claude Code; never add rules there.

- **Current status** (which machine is primary, what is running): [README.md](README.md). Don't restate it here.
- **Original plan:** [BOOTSTRAP.md](BOOTSTRAP.md). History, not current state.
- **Sibling repos:** [HRFunc](https://github.com/dennys246/hrfunc) is the Python library that writes the JSON.
  `hrfunc-web` is the Flask frontend on Render that adds the `_hrf_submission` envelope and forwards it here. Either
  can change to suit HRServ: raise the need, don't work around it.

## Safety

HRServ is live and holds researchers' submissions.

- **Run pytest only against the throwaway test database.** The `pool` fixture truncates the submissions and API key
  tables. `tests/db_guard.py` refuses any database whose name doesn't end in `_test`: never weaken or work around it, and
  never give a real database such a name.
- **Ask the owner before anything that touches production,** including: SSH to a node, anything in `/opt/hrserv`, the `dc`
  alias or any `docker` command against the production stack, `launchctl` or `systemctl`, `deploy/launchd/install.sh`,
  minting or revoking keys, Render variables, Cloudflare settings, and any POST to `api.hrfunc.org`. A smoke-test
  upload writes a real row.
- **Never run `down -v` on a production stack.** It deletes the database. It is fine for the test stack.
- **Check the production Mac's role before restarting its stack, and before and after any git operation there:**
  `grep -q -- --print-role deploy/launchd/bin/hrserv-up.sh && deploy/launchd/bin/hrserv-up.sh --print-role`.
  While that Mac is a node set up as a primary it must print `docker-compose.primary.yml`; if it prints anything else,
  or nothing, stop and tell the owner. Nothing means the script on disk predates the role file: never run it, it
  ignores its arguments and restarts the stack from the replica file. The other role's file is another database, and the next boot or restart starts whatever is
  named. The role lives in `~/.hrserv/node.env`: never edit or delete it, except while re-seeding the node as a replica.
  Never check out a commit from before `--print-role` existed: that script ignores the file and boots the replica file.
- **Never run `git clean -x`, `git clean -X` or `git stash -a` on a node.** They delete what git ignores there: `docker/.env`
  and `docker/postgres/node/`, the node's secrets and its replication rule. Without the rule Postgres will not start. Never
  check out a commit from before `docker/postgres/node/` existed: its `pg_hba.conf` is a placeholder Postgres will not
  start on. Roll back the image instead.
  - A node has not moved to that rule file while `scripts/configure_pg_hba.sh --check` fails there, or
    `git status --short docker/postgres/pg_hba.conf` prints anything. Its rule may then still be an uncommitted edit of
    `docker/postgres/pg_hba.conf`: never commit, stash, reset or discard it. Stop and tell the owner, who moves the node with
    [docs/OPERATIONS.md](docs/OPERATIONS.md) §"Moving a node whose replication rule is an edit of `pg_hba.conf`".
- **Don't run `scripts/promote_replica.sh --confirm`.** It makes a node accept uploads and can't be undone.
  Only the owner runs it, during a real failover ([docs/FAILOVER.md](docs/FAILOVER.md)).
- **Never switch a node to the other role's compose file,** except while re-seeding it as a replica. Each file has its own
  data volume, so the node would come up healthy on an old or empty database. A promoted replica stays on
  `docker-compose.replica.yml`.
- **This repository is public.** Never commit secrets, `.env` files, real submissions, submitter emails, IP addresses, a
  `pg_hba.conf` with real addresses in it, or anything from the private notes (last section).

## Commands

```bash
uv sync                          # install deps from uv.lock

# Required before calling a change done. CI runs the same four:
uv run ruff check .
uv run ruff format --check .     # `uv run ruff format .` rewrites files to fix this
uv run mypy hrserv
uv run pytest                    # database tests skip without DATABASE_URL; a skip is not a pass
```

Start the test database and point pytest at it:

```bash
docker compose -f docker/docker-compose.test.yml up -d    # on the shared Mac host: docker --context colima compose ...
export DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:55432/hrserv_test
```

## Development standards

The owner set these as hard rules.

1. **Test every promised behavior:** every endpoint contract, auth rule and schema invariant. Re-run the related tests
   when you change code and write new ones when you add behavior. Shipping without tests needs the owner's explicit
   approval and a follow-up issue.
2. **Work in branches and review before pushing.** Never commit to `main`; GitHub does not enforce this. Before pushing,
   get two independent reviews, in parallel if your tool can, otherwise as two separate passes:
   - **Execution:** correctness, edge cases, test adequacy.
   - **Architecture:** system fit, coupling, effects on HRFunc, `hrfunc-web`, the schema and replication.

   Report the findings to the owner, and push only with their go-ahead for that branch.
3. **Fix root causes.** Don't loosen assertions, suppress exceptions or use `--no-verify`. If a band-aid is truly
   needed, say so and record it in [docs/FOLLOWUPS.md](docs/FOLLOWUPS.md) with a "Resolve when".
4. **Stop and ask on uncertain majors.** If you are under 80% confident about an API contract, schema, deployment,
   security or cross-repo decision, ask the owner, batching questions. Decide small things (names, file layout)
   yourself.

## Code conventions

- Python 3.12+, FastAPI, asyncpg, Postgres 16, pydantic-settings. Type hints on every function; mypy is strict.
- **Async on the request path.** CPU-bound work runs in a thread executor.
- **No mutable module-level state.** The app's settings and database pool live on `app.state`, wired in the lifespan handler.
- **Error bodies are shown to users.** The frontend flashes the response text, so use plain reasons ("Invalid API key",
  "Payload too large") and never leak stack traces, table names or paths.
- **Log with** `logging.getLogger("hrserv.<module>")`. Only command-line scripts print.
- **Don't break what others rely on** without checking `hrfunc-web`: the upload contract in [README.md](README.md), and the
  `/healthz` body (`status`, `node_role`) and CORS origins, which the site's status indicator and uptime alerts read.

## Tests

- They use a real Postgres, because the schema's behavior is the contract. Don't mock it.
- The `pool` fixture truncates both tables before each test. There is no transaction rollback.
- Endpoint tests use `httpx.AsyncClient` against the app; no running server is needed.
- Keep `tests/fixtures/sample_hrf.json` small. It tests semantics, not throughput.

## Topology and migrations

- `NODE_ROLE=primary` accepts writes; `replica` answers 503 on `/upload_json`. Both serve `/healthz`, which
  answers 503 if the database is down or doesn't match the role.
- Replication runs over Tailscale, and failover is manual ([docs/FAILOVER.md](docs/FAILOVER.md)).
- On macOS, always pair a role's compose file with `docker/docker-compose.macos.yml`.
- **Never edit a migration that has been applied.** Add the next number and keep it idempotent. There is no migration
  runner: each file is named in `.github/workflows/ci.yml`, `docker/postgres/initdb/01-create-roles.sh` and
  `docker/postgres/test-initdb/01-apply-migrations.sh`, so update all three.
  None of them touches the live database: the owner applies it there before code that needs it is deployed.
- Run DDL on the primary only. It reaches the replica through the WAL.

## Shared Mac host

big-mac-mini also runs other projects. **Nothing here may change the host's current Docker context**; a co-tenant's tools
refuse to run when it moves.

- Never run `docker context use`. Name the engine instead: `DOCKER_HOST=unix://$HOME/.colima/default/docker.sock` in scripts,
  `docker --context colima ...` by hand.
- Every `colima start` passes `--activate=false`, and `~/.colima/default/colima.yaml` keeps `autoActivate: false`.
- Never start, stop or delete a Colima profile HRServ didn't create. HRServ's is `default`. Restarting it also affects a
  co-tenant, so ask first.
- After a reboot, `docker context show` must give the same answer as before it.

Details: [deploy/launchd/README.md](deploy/launchd/README.md).

## Production problems

Check the host and network before suspecting recent PRs. Follow the triage order in
[docs/OPERATIONS.md](docs/OPERATIONS.md). For SSH or network trouble on jib-jab, use
[docs/NETWORK_TROUBLESHOOTING.md](docs/NETWORK_TROUBLESHOOTING.md).

Where a doc disagrees with the README about status, trust the README. BOOTSTRAP, SHADOW_WINDOW and
PHASE_2A_HRSERV1_SETUP are history; don't follow them as current procedure.

## Out of scope for the MVP

- Read, list or search endpoints; a web UI; sending email (the frontend does that after a 200).
- Automated failover, and retries or queues for uploads (the user retries).
- A dependency on the HRFunc library. Validation stays format-agnostic.

## Private notes

The owner's agents share notes in `~/.agents/memory/hrserv/`; start with its `MEMORY.md`. Say in your first reply
whether you could read it. If it is missing or your sandbox blocks it, carry on and don't search for it elsewhere.

- Notes are background and may be stale: check them against the code.
- Record a lasting fact there, not in your tool's own private memory. If every contributor needs it, propose adding it
  to this file instead.
- Never copy a note into this repository without the owner's approval, and never write credentials there.
