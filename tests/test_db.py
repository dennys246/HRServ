"""Direct exercise of db.py helpers without the HTTP layer."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from hrserv.db import (
    StandbyCache,
    SubmissionConflictError,
    SubmissionInsert,
    create_pool,
    create_pool_with_retry,
    find_active_api_key,
    insert_api_key,
    insert_submission,
    is_standby,
)

pytestmark = pytest.mark.integration


async def test_is_standby_false_on_a_primary(pool: asyncpg.Pool) -> None:
    assert await is_standby(pool) is False


async def test_is_standby_none_when_unreachable(pool: asyncpg.Pool) -> None:
    await pool.close()
    assert await is_standby(pool) is None


async def test_find_active_api_key_excludes_revoked(pool: asyncpg.Pool) -> None:
    await insert_api_key(pool, label="active", key_sha256="a" * 64)
    await insert_api_key(pool, label="dead", key_sha256="d" * 64)
    await pool.execute("UPDATE api_keys SET revoked_at = now() WHERE id = 'dead'")

    found = await find_active_api_key(pool, "a" * 64)
    assert found is not None and found.id == "active"
    assert await find_active_api_key(pool, "d" * 64) is None
    assert await find_active_api_key(pool, "0" * 64) is None


MIGRATIONS = Path(__file__).parent.parent / "migrations"


async def test_every_migration_can_be_applied_again_over_existing_rows(pool: asyncpg.Pool) -> None:
    """A restore re-applies them all, in order (docs/BACKUP_RESTORE.md), so none may fail or
    change anything on a database that already has it."""
    await pool.execute(
        """INSERT INTO api_keys (id, key_hash, key_sha256) VALUES
           ('before-0002', 'argon2-hash', NULL), ('current', NULL, 'sha-256')"""
    )
    files = sorted(MIGRATIONS.glob("*.sql"))
    assert [f.name for f in files][:2] == ["0001_init.sql", "0002_api_key_sha256.sql"]

    for _ in range(2):
        for migration in files:
            await pool.execute(migration.read_text())

    rows = await pool.fetch("SELECT id, key_hash, key_sha256 FROM api_keys ORDER BY id")
    assert [tuple(r) for r in rows] == [
        ("before-0002", "argon2-hash", None),
        ("current", None, "sha-256"),
    ]


def _submission(sha256: str, content: dict[str, str]) -> SubmissionInsert:
    return SubmissionInsert(
        stored_filename="same.json",
        original_filename="orig.json",
        submitter_email="a@b.com",
        study=None,
        doi=None,
        api_key_id="kA",
        client_ip="10.0.0.1",
        size_bytes=10,
        content_sha256=sha256,
        content=content,
    )


async def test_insert_submission_same_bytes_again_returns_the_same_id(pool: asyncpg.Pool) -> None:
    await insert_api_key(pool, label="kA", key_sha256="x")

    first_id = await insert_submission(pool, _submission("0" * 64, {"v": "1"}))
    second_id = await insert_submission(pool, _submission("0" * 64, {"v": "1"}))

    assert first_id == second_id
    assert await pool.fetchval("SELECT count(*) FROM hrf_submissions") == 1


async def test_insert_submission_refuses_other_bytes_under_a_taken_name(pool: asyncpg.Pool) -> None:
    """Returning the old id here would report a dropped upload as stored."""
    await insert_api_key(pool, label="kA", key_sha256="x")
    first_id = await insert_submission(pool, _submission("0" * 64, {"v": "1"}))

    with pytest.raises(SubmissionConflictError) as raised:
        await insert_submission(pool, _submission("1" * 64, {"v": "2"}))

    assert raised.value.existing_id == first_id
    rows = await pool.fetch("SELECT id, content_sha256, content FROM hrf_submissions")
    assert [tuple(r) for r in rows] == [(first_id, "0" * 64, {"v": "1"})]


async def test_is_standby_gives_up_when_every_connection_is_busy(pool: asyncpg.Pool) -> None:
    """The fixture's pool holds two connections; with both taken, it must not wait forever."""
    async with pool.acquire(), pool.acquire():
        started = time.monotonic()
        assert await is_standby(pool, timeout=0.2) is None
        assert time.monotonic() - started < 2
    assert await is_standby(pool) is False


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


async def test_standby_cache_checks_once_for_a_burst_and_again_after_the_ttl(
    pool: asyncpg.Pool,
) -> None:
    clock = _Clock()
    cache = StandbyCache(ttl=2.0, clock=clock)
    with patch("hrserv.db.is_standby", wraps=is_standby) as counted:
        results = await asyncio.gather(*(cache.check(pool) for _ in range(50)))
        assert results == [False] * 50
        assert counted.call_count == 1

        clock.now += 1.9
        assert await cache.check(pool) is False
        assert counted.call_count == 1

        clock.now += 0.2
        assert await cache.check(pool) is False
        assert counted.call_count == 2


async def test_standby_cache_remembers_a_failure_then_notices_recovery(pool: asyncpg.Pool) -> None:
    clock = _Clock()
    cache = StandbyCache(ttl=2.0, clock=clock)
    answers: list[bool | None] = [None, False]

    async def fake_check(_pool: asyncpg.Pool) -> bool | None:
        return answers.pop(0)

    with patch("hrserv.db.is_standby", fake_check):
        assert await cache.check(pool) is None
        assert await cache.check(pool) is None
        assert len(answers) == 1
        clock.now += 2.1
        assert await cache.check(pool) is False


async def test_standby_cache_survives_a_cancelled_check(pool: asyncpg.Pool) -> None:
    """A health request whose caller hangs up mid-check must not leave the cache locked."""
    cache = StandbyCache(ttl=2.0)
    started = asyncio.Event()

    async def hung_check(_pool: asyncpg.Pool) -> bool:
        started.set()
        await asyncio.sleep(60)
        return False

    with patch("hrserv.db.is_standby", hung_check):
        task = asyncio.create_task(cache.check(pool))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert await asyncio.wait_for(cache.check(pool), timeout=5) is False


class _StallableProxy:
    """A TCP relay to the test database that can stop passing bytes, like a dead network."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self.stalled = False
        self._tasks: set[asyncio.Task[None]] = set()

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                while self.stalled:
                    await asyncio.sleep(0.02)
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection(*self._target)
        for pipe in (self._pipe(reader, upstream_writer), self._pipe(upstream_reader, writer)):
            task = asyncio.create_task(pipe)
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def stop(self) -> None:
        for task in self._tasks:
            task.cancel()


async def test_is_standby_gives_up_on_a_database_that_stops_answering(database_url: str) -> None:
    """The realistic outage: connections stay open and nothing comes back. Bounded at twice
    the timeout, because the stalled connection still has to be handed back to the pool."""
    target = urlsplit(database_url)
    assert target.hostname and target.port
    proxy = _StallableProxy(target.hostname, target.port)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    # The database keeps its _test name, which is all db_guard looks at; nothing is truncated.
    via_proxy = urlunsplit(
        target._replace(netloc=f"{target.username}:{target.password}@127.0.0.1:{port}")
    )
    proxied = await create_pool(via_proxy, min_size=1, max_size=2)
    try:
        assert await is_standby(proxied, timeout=0.5) is False

        proxy.stalled = True
        started = time.monotonic()
        assert await asyncio.wait_for(is_standby(proxied, timeout=0.5), timeout=10) is None
        assert time.monotonic() - started < 2

        proxy.stalled = False
        assert await asyncio.wait_for(is_standby(proxied, timeout=2), timeout=10) is False
    finally:
        proxied.terminate()
        proxy.stop()
        server.close()


async def test_standby_cache_with_zero_ttl_checks_every_time(pool: asyncpg.Pool) -> None:
    cache = StandbyCache(ttl=0)
    with patch("hrserv.db.is_standby", wraps=is_standby) as counted:
        await cache.check(pool)
        await cache.check(pool)
    assert counted.call_count == 2


async def test_insert_submission_persists_array_content(pool: asyncpg.Pool) -> None:
    await insert_api_key(pool, label="kA", key_sha256="x")
    sub = SubmissionInsert(
        stored_filename="arr.json",
        original_filename=None,
        submitter_email=None,
        study=None,
        doi=None,
        api_key_id="kA",
        client_ip=None,
        size_bytes=2,
        content_sha256="0" * 64,
        content=[1, 2, 3],
    )
    sid = await insert_submission(pool, sub)
    row = await pool.fetchrow("SELECT content FROM hrf_submissions WHERE id = $1", sid)
    assert row is not None
    assert row["content"] == [1, 2, 3]


# ---------------------------------------------------------------------------
# create_pool_with_retry — the lifespan resilience contract
# ---------------------------------------------------------------------------


async def test_create_pool_with_retry_succeeds_on_first_attempt(database_url: str) -> None:
    """Happy path: Postgres is reachable, no retries needed, pool works."""
    pool = await create_pool_with_retry(database_url, retry_delays=(0,))
    try:
        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT 1") == 1
    finally:
        await pool.close()


async def test_create_pool_with_retry_retries_on_transient_failure(database_url: str) -> None:
    """If the first attempt fails with a transient error, we retry and succeed.

    This is the boot-time scenario: bridge briefly flapping, Postgres briefly
    unreachable. Without this retry behavior, the FastAPI lifespan would
    crash on the first OSError and the container would go unhealthy until
    manual recovery. Mocked via a side_effect that fails the first two calls
    then delegates to the real implementation.
    """
    real_create_pool = __import__("hrserv.db", fromlist=["create_pool"]).create_pool
    call_count = {"n": 0}

    async def flaky_create_pool(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] <= 2:
            raise OSError("simulated bridge-not-ready")
        return await real_create_pool(*args, **kwargs)

    with patch("hrserv.db.create_pool", side_effect=flaky_create_pool):
        # Short delays so the test doesn't actually wait 6+ seconds.
        pool = await create_pool_with_retry(database_url, retry_delays=(0, 0, 0, 0))
        try:
            assert call_count["n"] == 3  # failed twice, succeeded on third attempt
            async with pool.acquire() as conn:
                assert await conn.fetchval("SELECT 1") == 1
        finally:
            await pool.close()


async def test_create_pool_with_retry_raises_after_exhausting_attempts(
    database_url: str,
) -> None:
    """If every attempt fails, the last exception bubbles up.

    Wrong-password / wrong-host configurations should NOT silently retry
    forever — they should fail loudly so the operator sees the misconfig.
    """

    async def always_fails(*args, **kwargs):
        raise OSError("simulated persistent failure")

    with (
        patch("hrserv.db.create_pool", side_effect=always_fails),
        pytest.raises(OSError, match="simulated persistent failure"),
    ):
        await create_pool_with_retry(database_url, retry_delays=(0, 0, 0))


@pytest.mark.integration
async def test_insert_gives_up_when_no_connection_comes_free_and_stores_nothing(
    pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hrserv import db

    await insert_api_key(pool, label="kA", key_sha256="a" * 64)
    monkeypatch.setattr(db, "ACQUIRE_TIMEOUT_SECONDS", 0.2)
    held = [await pool.acquire() for _ in range(pool.get_max_size())]
    try:
        with pytest.raises(db.DatabaseBusyError):
            await insert_submission(pool, _submission("b" * 64, {"a": "1"}))
        with pytest.raises(db.DatabaseBusyError):
            await find_active_api_key(pool, "a" * 64)
    finally:
        for conn in held:
            await pool.release(conn)
    assert await pool.fetchval("SELECT count(*) FROM hrf_submissions") == 0
