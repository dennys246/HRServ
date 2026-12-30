"""Verify the Cloudflare Access token on a request.

Cloudflare Access signs a JWT for every request it lets through and passes it to
the origin as `Cf-Access-Jwt-Assertion`. Anyone can send a header with that
name, so its presence proves nothing: what proves the request came through this
team's Access application is a signature made with one of the team's keys over
a token whose audience is that application.

The team's public keys are fetched from Cloudflare and kept in memory. They
rotate about every six weeks; a token signed with a key not seen before triggers
a fresh fetch, at most once a minute, so a caller inventing key ids cannot make
this service hammer Cloudflare.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Any

import jwt

logger = logging.getLogger("hrserv.access")

ALGORITHM = "RS256"

# Real tokens are well under 2 kB. This only stops work on absurd input.
MAX_TOKEN_LENGTH = 8192

FETCH_TIMEOUT_SECONDS = 5.0
MAX_JWKS_BYTES = 256 * 1024

# How often Cloudflare may be asked for keys, whatever the reason.
MIN_REFRESH_SECONDS = 60.0
# Keys are fetched again once they are this old, so a key Cloudflare has retired
# stops being trusted here too.
MAX_KEY_AGE_SECONDS = 3600.0
# Allowance for clock difference between Cloudflare and this host.
LEEWAY_SECONDS = 60

FetchJwks = Callable[[], Awaitable[dict[str, Any]]]


class AccessTokenInvalidError(Exception):
    """The token is missing a valid signature, or is not for this application."""


class AccessKeysUnavailableError(Exception):
    """No signing keys are known and Cloudflare could not be asked for them."""


class AccessVerifier:
    """Checks Access tokens for one team and one application. One per app, on `app.state`."""

    def __init__(
        self,
        team_domain: str,
        audience: str,
        *,
        fetch_jwks: FetchJwks | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._issuer = f"https://{team_domain}"
        self._audience = audience
        self._certs_url = f"https://{team_domain}/cdn-cgi/access/certs"
        self._fetch_jwks = fetch_jwks or self._fetch_from_cloudflare
        self._clock = clock
        self._lock = asyncio.Lock()
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._attempted_at: float | None = None

    async def verify(self, token: str) -> dict[str, Any]:
        """Return the token's claims, or raise one of the two errors above."""
        if len(token) > MAX_TOKEN_LENGTH:
            raise AccessTokenInvalidError("token is too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AccessTokenInvalidError("not a JWT") from exc
        # The algorithm is fixed here and again in decode(): a token must never choose its own.
        if header.get("alg") != ALGORITHM:
            raise AccessTokenInvalidError(f"algorithm is not {ALGORITHM}")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AccessTokenInvalidError("no key id")

        key = await self._key_for(kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                audience=self._audience,
                issuer=self._issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except jwt.PyJWTError as exc:
            raise AccessTokenInvalidError(type(exc).__name__) from exc
        return claims

    async def _key_for(self, kid: str) -> Any:
        if kid not in self._keys or self._older_than(self._fetched_at, MAX_KEY_AGE_SECONDS):
            await self._refresh()
        if kid in self._keys:
            return self._keys[kid]
        if not self._keys:
            raise AccessKeysUnavailableError(self._certs_url)
        raise AccessTokenInvalidError("signed with a key this team does not publish")

    def _older_than(self, moment: float | None, seconds: float) -> bool:
        return moment is None or self._clock() - moment >= seconds

    async def _refresh(self) -> None:
        async with self._lock:
            if not self._older_than(self._attempted_at, MIN_REFRESH_SECONDS):
                return
            self._attempted_at = self._clock()
            try:
                keys = _signing_keys(await self._fetch_jwks())
            except Exception:
                # Keep whatever keys are already held: they are still Cloudflare's.
                logger.exception("Could not fetch Cloudflare Access keys from %s", self._certs_url)
                return
            if not keys:
                logger.error("Cloudflare Access returned no usable keys from %s", self._certs_url)
                return
            self._keys = keys
            self._fetched_at = self._clock()

    async def _fetch_from_cloudflare(self) -> dict[str, Any]:
        return await asyncio.to_thread(_download_json, self._certs_url)


def _download_json(url: str) -> dict[str, Any]:
    """Blocking; run in a thread. The URL is built from a validated team domain, always https."""
    with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
        body = response.read(MAX_JWKS_BYTES + 1)
    if len(body) > MAX_JWKS_BYTES:
        raise ValueError("key document is too large")
    document = json.loads(body)
    if not isinstance(document, dict):
        raise ValueError("key document is not a JSON object")
    return document


def _signing_keys(document: dict[str, Any]) -> dict[str, Any]:
    """Pick the RSA signing keys out of a JWKS document, by key id."""
    keys: dict[str, Any] = {}
    entries = document.get("keys")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("kty") != "RSA":
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        try:
            keys[kid] = jwt.PyJWK.from_dict(entry, algorithm=ALGORITHM).key
        except jwt.PyJWTError:
            logger.warning("Skipping an unreadable Cloudflare Access key (kid=%r)", kid)
    return keys
