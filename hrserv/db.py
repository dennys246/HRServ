"""Database access layer: connection pool lifecycle and query helpers.

Every query against Postgres goes through this module so that pool management,
SQL, and type adapters stay in one place. Route handlers never touch asyncpg
directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

logger = logging.getLogger("hrserv.db")

# Backoff schedule for create_pool_with_retry. Total wait if every attempt
# fails is ~2 minutes — long enough to cover the typical Docker-bridge /
# network-online race at boot, short enough that genuine misconfigs (wrong
# password, wrong host) still fail fast on operator timescales.
_RETRY_DELAYS_SECONDS: tuple[int, ...] = (1, 2, 3, 5, 8, 13, 21, 30, 30, 30)


@dataclass(frozen=True, slots=True)
class APIKeyRecord:
    """An active API key, as auth needs it once the key is known to match."""

    id: str
    scopes: tuple[str, ...]


# How long one step of a request waits for a database connection. An upload takes
# two, one to check the key and one to store the row, so it waits 4 s at most:
# well inside the frontend's 10 s, after which the researcher is told the upload
# failed although it might still be stored.
ACQUIRE_TIMEOUT_SECONDS = 2.0


class DatabaseBusyError(Exception):
    """No database connection in time: the pool is full, or Postgres is not answering.

    Nothing was read or written.
    """


class SubmissionConflictError(Exception):
    """A different upload is already stored under this stored_filename."""

    def __init__(self, stored_filename: str, existing_id: int) -> None:
        super().__init__(stored_filename)
        self.stored_filename = stored_filename
        self.existing_id = existing_id


@dataclass(frozen=True, slots=True)
class SubmissionInsert:
    """Inputs required to persist an HRF submission."""

    stored_filename: str
    original_filename: str | None
    submitter_email: str | None
    study: str | None
    doi: str | None
    api_key_id: str
    client_ip: str | None
    size_bytes: int
    content_sha256: str
    content: dict[str, Any] | list[Any]


async def create_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 8,
    command_timeout: float = 30.0,
    max_inactive_connection_lifetime: float = 30.0,
) -> asyncpg.Pool:
    """Open an asyncpg pool. JSONB columns are encoded/decoded as Python objects.

    Per-request work is bounded by `command_timeout` so a hung query can't sit
    on a worker indefinitely (defaults to asyncpg's no-timeout if unset).
    `max_inactive_connection_lifetime` aggressively recycles idle connections
    so brief network blips don't leave stale TCP sockets in the pool past the
    next request (asyncpg's default of 300s is too tolerant for our pattern,
    where bridge-flap-then-recover is the realistic failure mode).
    """

    async def _init(conn: asyncpg.Connection) -> None:
        await conn.set_type_codec(
            "jsonb",
            encoder=json.dumps,
            decoder=json.loads,
            schema="pg_catalog",
        )

    pool = await asyncpg.create_pool(
        dsn=dsn,
        min_size=min_size,
        max_size=max_size,
        command_timeout=command_timeout,
        max_inactive_connection_lifetime=max_inactive_connection_lifetime,
        init=_init,
    )
    if pool is None:  # pragma: no cover — create_pool returns None only on connect-time failure
        raise RuntimeError("Failed to create Postgres connection pool")
    return pool


async def create_pool_with_retry(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 8,
    command_timeout: float = 30.0,
    max_inactive_connection_lifetime: float = 30.0,
    retry_delays: tuple[int, ...] = _RETRY_DELAYS_SECONDS,
) -> asyncpg.Pool:
    """Open a pool, retrying on transient failures with exponential-ish backoff.

    Designed for the boot-time case where the Docker bridge or Postgres may
    not be ready when HRServ's lifespan first runs. Without retry, a single
    `OSError` from asyncpg during the bridge-flapping window would crash the
    FastAPI lifespan and leave the container unhealthy until a manual
    `dc down && dc up -d` (see docs/OPERATIONS.md "Symptom: Cloudflare 502
    after a host reboot").

    Retries on any exception; auth/config errors will still keep failing
    every attempt and surface after ~2 minutes total. That's the correct
    behavior — a wrong password should fail loudly, not silently retry forever.
    """
    last_exc: Exception | None = None
    for attempt, delay in enumerate(retry_delays, start=1):
        try:
            return await create_pool(
                dsn,
                min_size=min_size,
                max_size=max_size,
                command_timeout=command_timeout,
                max_inactive_connection_lifetime=max_inactive_connection_lifetime,
            )
        except Exception as exc:
            # `Exception` only — NOT `BaseException`. That lets
            # `KeyboardInterrupt`, `SystemExit`, and `asyncio.CancelledError`
            # propagate during a shutdown so we don't keep retrying for ~2
            # minutes when uvicorn is trying to cancel the lifespan task.
            last_exc = exc
            if attempt >= len(retry_delays):
                break
            logger.warning(
                "create_pool attempt %d/%d failed (%s); retrying in %ds",
                attempt,
                len(retry_delays),
                type(exc).__name__,
                delay,
            )
            await asyncio.sleep(delay)
    logger.error(
        "create_pool failed after %d attempts; surfacing last exception",
        len(retry_delays),
        exc_info=last_exc,
    )
    if last_exc is None:  # pragma: no cover — unreachable: every iteration raises or returns
        raise RuntimeError(
            "create_pool_with_retry exhausted retries without recording an exception"
        )
    raise last_exc


async def close_pool(pool: asyncpg.Pool) -> None:
    await pool.close()


async def is_standby(pool: asyncpg.Pool, *, timeout: float = 3.0) -> bool | None:
    """Whether Postgres is a read-only standby, or None if it doesn't answer in `timeout` seconds.

    A promotion changes the answer while we run, so don't keep it for long.

    One budget covers waiting for a free connection and the query, so a pool that
    is fully busy, or a database that has stopped answering, reads as unhealthy
    instead of hanging the caller. Against a database that has gone silent the
    answer can take up to twice `timeout`: the connection still has to be handed
    back, and asyncpg bounds that with the timeout given to `acquire`. Without
    that argument the hand-back waits forever.
    """
    try:
        async with asyncio.timeout(timeout), pool.acquire(timeout=timeout) as conn:
            return bool(await conn.fetchval("SELECT pg_is_in_recovery()"))
    except Exception:
        logger.exception("Database check failed")
        return None


class StandbyCache:
    """Answers `is_standby` from a recent check instead of a new one each time.

    /healthz is public and unauthenticated. Without this, every request to it took
    a connection from the same small pool the uploads use, so a flood of health
    checks could keep uploads waiting. With it, health checks use at most one
    connection at a time and at most one check per `ttl` seconds, however many
    arrive. Failures are remembered for the same time, so a database that is down
    is not hammered either.

    One instance lives on `app.state`. `ttl=0` checks on every call.
    """

    def __init__(self, ttl: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = asyncio.Lock()
        self._checked_at: float | None = None
        self._standby: bool | None = None

    def _fresh(self) -> bool:
        return self._checked_at is not None and self._clock() - self._checked_at < self._ttl

    async def check(self, pool: asyncpg.Pool) -> bool | None:
        if self._fresh():
            return self._standby
        async with self._lock:
            # Whoever held the lock may have just checked on behalf of everyone waiting.
            if not self._fresh():
                self._standby = await is_standby(pool)
                self._checked_at = self._clock()
            return self._standby


@asynccontextmanager
async def _connection(pool: asyncpg.Pool) -> AsyncIterator[asyncpg.Connection]:
    """A pooled connection for one request, or DatabaseBusyError if none comes free in time."""
    try:
        conn = await pool.acquire(timeout=ACQUIRE_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise DatabaseBusyError from exc
    try:
        yield conn
    finally:
        await pool.release(conn)


async def find_active_api_key(pool: asyncpg.Pool, key_sha256: str) -> APIKeyRecord | None:
    """Return the key with this SHA-256 if it is neither revoked nor past its end date."""
    async with _connection(pool) as conn:
        row = await conn.fetchrow(
            """
            SELECT id, scopes
            FROM api_keys
            WHERE key_sha256 = $1
              AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > now())
            """,
            key_sha256,
        )
    if row is None:
        return None
    return APIKeyRecord(id=row["id"], scopes=tuple(row["scopes"]))


async def insert_api_key(
    pool: asyncpg.Pool,
    *,
    label: str,
    key_sha256: str,
    scopes: Sequence[str] = ("ingest",),
    expires_at: datetime | None = None,
) -> None:
    """Insert a new API key row. The plaintext never reaches this module.

    A bare SHA-256 is safe only for a secret nobody can guess. Pass the digest of
    a key from `generate_secret`, never of a password someone chose.
    """
    await pool.execute(
        """
        INSERT INTO api_keys (id, key_sha256, scopes, expires_at)
        VALUES ($1, $2, $3, $4)
        """,
        label,
        key_sha256,
        list(scopes),
        expires_at,
    )


async def insert_submission(pool: asyncpg.Pool, sub: SubmissionInsert) -> int:
    """Insert a submission row; return the id.

    Sending the same bytes again under the same stored_filename returns the id of
    the row already there, which makes a retry safe. Different bytes under a name
    already taken raise SubmissionConflictError and leave the stored row alone:
    answering with the old id would tell the sender their upload was stored when
    it was dropped.
    """
    async with _connection(pool) as conn, conn.transaction():
        row = await conn.fetchrow(
            """
            INSERT INTO hrf_submissions (
                stored_filename,
                original_filename,
                submitter_email,
                study,
                doi,
                api_key_id,
                client_ip,
                size_bytes,
                content_sha256,
                content
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
            ON CONFLICT (stored_filename) DO NOTHING
            RETURNING id
            """,
            sub.stored_filename,
            sub.original_filename,
            sub.submitter_email,
            sub.study,
            sub.doi,
            sub.api_key_id,
            sub.client_ip,
            sub.size_bytes,
            sub.content_sha256,
            sub.content,
        )
        if row is not None:
            return int(row["id"])

        existing = await conn.fetchrow(
            "SELECT id, content_sha256 FROM hrf_submissions WHERE stored_filename = $1",
            sub.stored_filename,
        )
        if existing is None:  # pragma: no cover — possible only under racey deletes
            raise RuntimeError(
                f"Submission insert returned no row and no existing row for "
                f"stored_filename={sub.stored_filename!r}"
            )
        if existing["content_sha256"] != sub.content_sha256:
            raise SubmissionConflictError(sub.stored_filename, int(existing["id"]))
        return int(existing["id"])


@asynccontextmanager
async def transaction(pool: asyncpg.Pool) -> AsyncIterator[asyncpg.Connection]:
    """Convenience context manager: yield a connection inside a transaction."""
    async with pool.acquire() as conn, conn.transaction():
        yield conn
