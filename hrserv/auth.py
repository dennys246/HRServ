"""API key authentication against the api_keys table.

The frontend sends `x-api-key: <plaintext>`. A key is 256 random bits, so it is
stored as a plain SHA-256 and found through a unique index: one cheap query per
request, however many keys exist and whether or not the presented key is real.
A slow password hash would add nothing against a secret nobody can guess, and
would let anyone who can reach the endpoint spend the server's memory and CPU
with wrong keys.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass

import asyncpg

from hrserv.db import find_active_api_key

logger = logging.getLogger("hrserv.auth")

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
) -> AuthenticatedKey | None:
    """Return the active key matching `presented` if it has `required_scope`, else None."""
    if not presented or len(presented) > MAX_KEY_LENGTH:
        return None

    record = await find_active_api_key(pool, fingerprint_secret(presented))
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
