"""Verify the Cloudflare Access token on a request.

Cloudflare Access signs a JWT for every request it lets through and passes it to
the origin as `Cf-Access-Jwt-Assertion`. Anyone can send a header with that
name, so its presence proves nothing: what proves the request came through this
team's Access application is a signature made with one of the team's keys over
a token whose audience is that application.

The team's public keys are fetched from Cloudflare and kept in memory. They
rotate about every six weeks; a token signed with a key not seen before triggers
a fresh fetch, at most once a minute while fetches work, so a caller inventing
key ids cannot make this service hammer Cloudflare.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.request
from collections.abc import Awaitable, Callable
from http.client import HTTPMessage
from typing import IO, Any

import jwt

logger = logging.getLogger("hrserv.access")

ALGORITHM = "RS256"

# Real tokens are well under 2 kB. This only stops work on absurd input.
MAX_TOKEN_LENGTH = 8192

# For the whole fetch, however slowly the bytes arrive.
FETCH_TIMEOUT_SECONDS = 5.0
MAX_JWKS_BYTES = 256 * 1024

# How often Cloudflare may be asked for keys after a fetch that worked, whatever
# the reason for asking.
MIN_REFRESH_SECONDS = 60.0
# The same after a fetch that failed: sooner, so one bad moment on the network
# does not refuse uploads for a whole minute.
RETRY_AFTER_FAILURE_SECONDS = 10.0
# Keys are fetched again once they are this old, so a key Cloudflare has retired
# stops being trusted here soon after. While Cloudflare cannot be reached the
# keys already held stay in use.
MAX_KEY_AGE_SECONDS = 3600.0
# Allowance for clock difference between Cloudflare and this host.
LEEWAY_SECONDS = 60

FetchJwks = Callable[[], Awaitable[dict[str, Any]]]


class AccessTokenInvalidError(Exception):
    """The token is missing a valid signature, or is not for this application."""


class AccessKeysUnavailableError(Exception):
    """The token's key is not known here and Cloudflare could not be asked for it."""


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
        self._last_fetch_worked = False
        self._background: asyncio.Task[None] | None = None

    def refresh_in_background(self) -> None:
        """Start fetching the keys without waiting for them. Never raises.

        Called at startup, so a wrong team domain or a blocked network shows in
        the log then and not on a researcher's first upload.
        """
        if self._background is None or self._background.done():
            self._background = asyncio.create_task(self._refresh())

    async def aclose(self) -> None:
        """Stop a fetch that is still running. Call at shutdown."""
        task = self._background
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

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
        if kid in self._keys:
            # A key already held is good to use now. If the set is old, bring it up
            # to date without making this request wait on Cloudflare.
            if self._older_than(self._fetched_at, MAX_KEY_AGE_SECONDS) and self._may_fetch():
                self.refresh_in_background()
            return self._keys[kid]
        await self._refresh()
        if kid in self._keys:
            return self._keys[kid]
        if not self._last_fetch_worked:
            # Cloudflare may well publish this key: we could not find out.
            raise AccessKeysUnavailableError(self._certs_url)
        raise AccessTokenInvalidError("signed with a key this team does not publish")

    def _older_than(self, moment: float | None, seconds: float) -> bool:
        return moment is None or self._clock() - moment >= seconds

    def _may_fetch(self) -> bool:
        wait = MIN_REFRESH_SECONDS if self._last_fetch_worked else RETRY_AFTER_FAILURE_SECONDS
        return self._older_than(self._attempted_at, wait)

    async def _refresh(self) -> None:
        async with self._lock:
            if not self._may_fetch():
                return
            self._attempted_at = self._clock()
            # Counted as failed until it succeeds, so a cancelled fetch is retried soon.
            self._last_fetch_worked = False
            try:
                async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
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
            self._last_fetch_worked = True
            logger.info("Holding %d Cloudflare Access keys from %s", len(keys), self._certs_url)

    async def _fetch_from_cloudflare(self) -> dict[str, Any]:
        return await asyncio.to_thread(_download_json, self._certs_url)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The keys come from the team's own host or not at all."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> None:
        return None


def _download_json(url: str) -> dict[str, Any]:
    """Blocking; run in a thread. Goes straight to the host: no proxy, no redirect."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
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
