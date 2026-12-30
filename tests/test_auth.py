"""API key authentication: SHA-256 lookup, scope check, revocation."""

from __future__ import annotations

import asyncpg
import pytest

from hrserv.auth import (
    MAX_KEY_LENGTH,
    AuthenticatedKey,
    authenticate,
    fingerprint_secret,
    generate_secret,
)
from hrserv.db import insert_api_key

pytestmark = pytest.mark.integration


async def _mint(pool: asyncpg.Pool, label: str, scopes: tuple[str, ...] = ("ingest",)) -> str:
    secret = generate_secret()
    await insert_api_key(pool, label=label, key_sha256=fingerprint_secret(secret), scopes=scopes)
    return secret


async def test_valid_key_authenticates(pool: asyncpg.Pool) -> None:
    secret = await _mint(pool, "kA")
    matched = await authenticate(pool, secret, required_scope="ingest")
    assert matched == AuthenticatedKey(id="kA", scopes=("ingest",))


async def test_wrong_secret_returns_none(pool: asyncpg.Pool) -> None:
    await _mint(pool, "kA")
    assert await authenticate(pool, "wrong", required_scope="ingest") is None


async def test_empty_secret_returns_none(pool: asyncpg.Pool) -> None:
    await _mint(pool, "kA")
    assert await authenticate(pool, "", required_scope="ingest") is None


async def test_revoked_key_not_returned(pool: asyncpg.Pool) -> None:
    secret = await _mint(pool, "kA")
    await pool.execute("UPDATE api_keys SET revoked_at = now() WHERE id = 'kA'")
    assert await authenticate(pool, secret, required_scope="ingest") is None


async def test_missing_scope_rejected(pool: asyncpg.Pool) -> None:
    secret = await _mint(pool, "kA", scopes=("readonly",))
    assert await authenticate(pool, secret, required_scope="ingest") is None


async def test_correct_key_picked_from_multiple_active(pool: asyncpg.Pool) -> None:
    await _mint(pool, "k1")
    s2 = await _mint(pool, "k2")
    await _mint(pool, "k3")

    matched = await authenticate(pool, s2, required_scope="ingest")
    assert matched is not None
    assert matched.id == "k2"


async def test_overlong_key_is_refused_without_touching_the_database() -> None:
    class NoDatabase:
        def __getattr__(self, name: str) -> None:
            raise AssertionError(f"pool.{name} was used")

    presented = "x" * (MAX_KEY_LENGTH + 1)
    matched = await authenticate(
        NoDatabase(),  # type: ignore[arg-type]
        presented,
        required_scope="ingest",
    )
    assert matched is None


async def test_a_key_row_must_hold_a_hash(pool: asyncpg.Pool) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute("INSERT INTO api_keys (id) VALUES ('no-hash')")


async def test_key_with_only_the_old_argon2_hash_does_not_authenticate(pool: asyncpg.Pool) -> None:
    """Such a row can come back from a dump older than the key's SHA-256. Nothing reads
    `key_hash` any more, so the answer is a clean refusal, and a replacement key."""
    secret = generate_secret()
    await pool.execute(
        "INSERT INTO api_keys (id, key_hash) VALUES ('before-0002', '$argon2id$not-read')"
    )
    assert await authenticate(pool, secret, required_scope="ingest") is None


def test_fingerprint_is_sha256_hex() -> None:
    assert (
        fingerprint_secret("hello")
        == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    )


@pytest.mark.integration
async def test_key_stops_working_at_its_end_date_and_not_before(pool: asyncpg.Pool) -> None:
    for label, secret, ends in [
        ("ended", "secret-ended", "now() - interval '1 second'"),
        ("ending", "secret-ending", "now() + interval '1 hour'"),
        ("open", "secret-open", "NULL"),
    ]:
        await insert_api_key(pool, label=label, key_sha256=fingerprint_secret(secret))
        await pool.execute(f"UPDATE api_keys SET expires_at = {ends} WHERE id = $1", label)

    assert await authenticate(pool, "secret-ended", required_scope="ingest") is None
    assert await authenticate(pool, "secret-ending", required_scope="ingest") is not None
    assert await authenticate(pool, "secret-open", required_scope="ingest") is not None
