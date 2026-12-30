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
tests don't see each other's writes; nothing is rolled back. Only ever point
`DATABASE_URL` at the throwaway database above.

## CI

The GitHub Actions workflow (`.github/workflows/ci.yml`) spins up a Postgres
service container, applies `migrations/0001_init.sql`, then runs the same
`pytest` invocation as local.
