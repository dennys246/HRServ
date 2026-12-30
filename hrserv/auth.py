"""API key authentication against the api_keys table.

The frontend sends `x-api-key: <plaintext>`. A key is 256 random bits, so it is
stored as a plain SHA-256 and found through a unique index: one cheap query per
request, however many keys exist and whether or not the presented key is real.
A slow password hash would add nothing against a secret nobody can guess, and
would let anyone who can reach the endpoint spend the server's memory and CPU
with wrong keys.

Keys minted before migration 0002 have only an argon2 hash. They are checked
the old way, one request at a time, and the first success records the key's
SHA-256, so each such key takes this path once. When none are left the argon2
code is dead and can be removed with the `key_hash` column.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass

import asyncpg
from argon2 import PasswordHasher
from argon2 import exceptions as argon2_exceptions

from hrserv.db import (
    APIKeyRecord,
    LegacyAPIKeyRecord,
    find_active_api_key,
    list_legacy_api_keys,
    record_api_key_sha256,
)

logger = logging.getLogger("hrserv.auth")

_hasher = PasswordHasher()

# A minted key is 43 characters. Anything far longer is not a key, and is turned
# away before it is hashed or sent to the database.
MAX_KEY_LENGTH = 512


def fingerprint_secret(plaintext: str) -> str:
    """Return the SHA-256 hex digest stored in, and looked up from, api_keys.key_sha256."""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def generate_secret(nbytes: int = 32) -> str:
    """Mint a fresh plaintext API key. Caller persists only its fingerprint."""
    return secrets.token_urlsafe(nbytes)


@dataclass(frozen=True, slots=True)
class AuthenticatedKey:
    """The api_keys row that matched the presented plaintext."""

    id: str
    scopes: tuple[str, ...]


async def authenticate(
    pool: asyncpg.Pool,
    presented: str,
    *,
    required_scope: str,
    legacy_gate: asyncio.Semaphore,
) -> AuthenticatedKey | None:
    """Return the active key matching `presented` if it has `required_scope`, else None.

    `legacy_gate` bounds how many argon2 verifications run at once for keys that
    predate migration 0002; the app keeps one on `app.state`.
    """
    if not presented or len(presented) > MAX_KEY_LENGTH:
        return None

    key_sha256 = fingerprint_secret(presented)
    record = await find_active_api_key(pool, key_sha256)
    if record is None:
        record = await _authenticate_legacy(pool, presented, key_sha256, legacy_gate)
    if record is None:
        return None

    if required_scope not in record.scopes:
        logger.info(
            "API key %s authenticated but lacks required scope %r (has %r)",
            record.id,
            required_scope,
            record.scopes,
        )
        return None

    return AuthenticatedKey(id=record.id, scopes=record.scopes)


async def _authenticate_legacy(
    pool: asyncpg.Pool,
    presented: str,
    key_sha256: str,
    gate: asyncio.Semaphore,
) -> APIKeyRecord | None:
    """Check keys that have only an argon2 hash, and upgrade the one that matches.

    argon2 is CPU-bound and takes 64 MiB per verification, so it runs in a thread
    and behind `gate`: a burst of wrong keys queues instead of multiplying that.
    """
    async with gate:
        # While this request waited, another may have upgraded the very key it carries.
        upgraded = await find_active_api_key(pool, key_sha256)
        if upgraded is not None:
            return upgraded
        candidates = await list_legacy_api_keys(pool)
        if not candidates:
            return None
        matched = await asyncio.to_thread(_verify_legacy, presented, candidates)
        if matched is None:
            return None
        await record_api_key_sha256(pool, key_id=matched.id, key_sha256=key_sha256)
        logger.info("API key %s upgraded from argon2 to SHA-256 lookup", matched.id)
        return APIKeyRecord(id=matched.id, scopes=matched.scopes)


def _verify_legacy(
    presented: str, candidates: list[LegacyAPIKeyRecord]
) -> LegacyAPIKeyRecord | None:
    """Synchronous argon2 loop, intended to run in a thread executor."""
    for record in candidates:
        try:
            _hasher.verify(record.key_hash, presented)
        except argon2_exceptions.VerifyMismatchError:
            continue
        except argon2_exceptions.InvalidHashError:
            logger.warning("Skipping malformed argon2 hash for api_keys.id=%s", record.id)
            continue
        return record
    return None
