"""API key authentication: SHA-256 lookup, scope check, revocation, legacy argon2 keys."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import asyncpg
import pytest
from argon2 import PasswordHasher

from hrserv import auth
from hrserv.auth import (
    MAX_KEY_LENGTH,
    AuthenticatedKey,
    authenticate,
    fingerprint_secret,
    generate_secret,
)
from hrserv.db import insert_api_key

pytestmark = pytest.mark.integration


@pytest.fixture
def gate() -> asyncio.Semaphore:
    return asyncio.Semaphore(1)


async def _mint(pool: asyncpg.Pool, label: str, scopes: tuple[str, ...] = ("ingest",)) -> str:
    secret = generate_secret()
    await insert_api_key(pool, label=label, key_sha256=fingerprint_secret(secret), scopes=scopes)
    return secret


async def _mint_legacy(pool: asyncpg.Pool, label: str) -> str:
    """A key as it was stored before migration 0002: argon2 hash only."""
    secret = generate_secret()
    await insert_api_key(pool, label=label, key_hash=PasswordHasher().hash(secret))
    return secret


async def test_valid_key_authenticates(pool: asyncpg.Pool, gate: asyncio.Semaphore) -> None:
    secret = await _mint(pool, "kA")
    matched = await authenticate(pool, secret, required_scope="ingest", legacy_gate=gate)
    assert matched == AuthenticatedKey(id="kA", scopes=("ingest",))


async def test_wrong_secret_returns_none(pool: asyncpg.Pool, gate: asyncio.Semaphore) -> None:
    await _mint(pool, "kA")
    assert await authenticate(pool, "wrong", required_scope="ingest", legacy_gate=gate) is None


async def test_empty_secret_returns_none(pool: asyncpg.Pool, gate: asyncio.Semaphore) -> None:
    await _mint(pool, "kA")
    assert await authenticate(pool, "", required_scope="ingest", legacy_gate=gate) is None


async def test_revoked_key_not_returned(pool: asyncpg.Pool, gate: asyncio.Semaphore) -> None:
    secret = await _mint(pool, "kA")
    await pool.execute("UPDATE api_keys SET revoked_at = now() WHERE id = 'kA'")
    assert await authenticate(pool, secret, required_scope="ingest", legacy_gate=gate) is None


async def test_missing_scope_rejected(pool: asyncpg.Pool, gate: asyncio.Semaphore) -> None:
    secret = await _mint(pool, "kA", scopes=("readonly",))
    assert await authenticate(pool, secret, required_scope="ingest", legacy_gate=gate) is None


async def test_correct_key_picked_from_multiple_active(
    pool: asyncpg.Pool, gate: asyncio.Semaphore
) -> None:
    await _mint(pool, "k1")
    s2 = await _mint(pool, "k2")
    await _mint(pool, "k3")

    matched = await authenticate(pool, s2, required_scope="ingest", legacy_gate=gate)
    assert matched is not None
    assert matched.id == "k2"


async def test_wrong_key_costs_no_argon2_when_no_legacy_keys_exist(
    pool: asyncpg.Pool, gate: asyncio.Semaphore
) -> None:
    """The point of the SHA-256 lookup: a wrong key must be cheap to refuse."""
    await _mint(pool, "kA")
    with patch.object(auth, "_verify_legacy") as verify:
        assert await authenticate(pool, "wrong", required_scope="ingest", legacy_gate=gate) is None
    verify.assert_not_called()


async def test_overlong_key_is_refused_without_touching_the_database(
    gate: asyncio.Semaphore,
) -> None:
    class NoDatabase:
        def __getattr__(self, name: str) -> None:
            raise AssertionError(f"pool.{name} was used")

    presented = "x" * (MAX_KEY_LENGTH + 1)
    matched = await authenticate(
        NoDatabase(),  # type: ignore[arg-type]
        presented,
        required_scope="ingest",
        legacy_gate=gate,
    )
    assert matched is None


async def test_legacy_argon2_key_still_authenticates_and_is_upgraded(
    pool: asyncpg.Pool, gate: asyncio.Semaphore
) -> None:
    """The key in production was minted before 0002 and must keep working unrotated."""
    secret = await _mint_legacy(pool, "render-frontend")

    matched = await authenticate(pool, secret, required_scope="ingest", legacy_gate=gate)
    assert matched == AuthenticatedKey(id="render-frontend", scopes=("ingest",))
    stored = await pool.fetchval("SELECT key_sha256 FROM api_keys WHERE id = 'render-frontend'")
    assert stored == fingerprint_secret(secret)

    # From now on neither this key nor a wrong one reaches argon2.
    with patch.object(auth, "_verify_legacy") as verify:
        again = await authenticate(pool, secret, required_scope="ingest", legacy_gate=gate)
        wrong = await authenticate(pool, "wrong", required_scope="ingest", legacy_gate=gate)
    assert again == matched
    assert wrong is None
    verify.assert_not_called()


async def test_concurrent_first_use_of_a_legacy_key_all_succeed(
    pool: asyncpg.Pool, gate: asyncio.Semaphore
) -> None:
    """Uploads arriving together right after the deploy must not see 'Invalid API key'."""
    secret = await _mint_legacy(pool, "render-frontend")
    results = await asyncio.gather(
        *(authenticate(pool, secret, required_scope="ingest", legacy_gate=gate) for _ in range(4))
    )
    assert results == [AuthenticatedKey(id="render-frontend", scopes=("ingest",))] * 4


async def test_wrong_secret_does_not_upgrade_a_legacy_key(
    pool: asyncpg.Pool, gate: asyncio.Semaphore
) -> None:
    await _mint_legacy(pool, "old")
    assert await authenticate(pool, "wrong", required_scope="ingest", legacy_gate=gate) is None
    assert await pool.fetchval("SELECT key_sha256 FROM api_keys WHERE id = 'old'") is None


async def test_revoked_legacy_key_not_returned(pool: asyncpg.Pool, gate: asyncio.Semaphore) -> None:
    secret = await _mint_legacy(pool, "old")
    await pool.execute("UPDATE api_keys SET revoked_at = now() WHERE id = 'old'")
    assert await authenticate(pool, secret, required_scope="ingest", legacy_gate=gate) is None


async def test_legacy_verifications_never_overlap(
    pool: asyncpg.Pool, gate: asyncio.Semaphore
) -> None:
    """Each argon2 verification takes 64 MiB; wrong keys must queue, not multiply it."""
    await _mint_legacy(pool, "old")
    running = 0
    most = 0

    def slow_verify(presented: str, candidates: object) -> None:
        nonlocal running, most
        running += 1
        most = max(most, running)
        import time

        time.sleep(0.05)
        running -= 1

    with patch.object(auth, "_verify_legacy", slow_verify):
        results = await asyncio.gather(
            *(
                authenticate(pool, f"wrong-{i}", required_scope="ingest", legacy_gate=gate)
                for i in range(6)
            )
        )
    assert results == [None] * 6
    assert most == 1


async def test_a_row_must_hold_one_of_the_two_hashes(pool: asyncpg.Pool) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await insert_api_key(pool, label="neither")


def test_fingerprint_is_sha256_hex() -> None:
    assert (
        fingerprint_secret("hello")
        == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    )
