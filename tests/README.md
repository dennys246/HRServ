# HRServ tests

Tests run against a real Postgres — the schema and JSONB behavior are the
contract HRServ promises, and mocks would diverge over time. The DB connection
is read from `DATABASE_URL`.

## Local

```bash
docker compose -f docker/docker-compose.test.yml up -d
export DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:55432/hrserv_test
uv run pytest
```

**The suite wipes the database it connects to.** The `pool` fixture in
`conftest.py` truncates `hrf_submissions` and `api_keys` before each test so
tests don't see each other's writes; nothing is rolled back. As protection,
`db_guard.py` refuses any database whose name doesn't end in `_test`, so give a
throwaway database such a name and never name a real one that way.

**One run per database at a time.** Two runs sharing a database truncate each
other's rows and fail with deadlocks or missing keys. For parallel runs, create a
second database such as `hrserv_b_test` and apply every file in `migrations/` to it, in order.

**Backup tests** also need `age`, `rsync` and Postgres 16's `pg_dump` and `pg_restore` on
your PATH. Without them they skip locally and fail in CI.

## CI

The GitHub Actions workflow (`.github/workflows/ci.yml`) spins up a Postgres
service container, applies every migration, then runs the same
`pytest` invocation as local.
