"""Cloudflare Access token verification. No database needed."""

from __future__ import annotations

import http.server
import json
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from hrserv import access
from hrserv.access import AccessKeysUnavailableError, AccessTokenInvalidError, AccessVerifier
from tests.access_tokens import AUDIENCE, TEAM_DOMAIN, FakeAccess


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def cloudflare() -> FakeAccess:
    return FakeAccess()


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def verifier(cloudflare: FakeAccess, clock: _Clock) -> AccessVerifier:
    return AccessVerifier(TEAM_DOMAIN, AUDIENCE, fetch_jwks=cloudflare.jwks, clock=clock)


async def test_token_signed_by_the_team_for_this_application_is_accepted(
    verifier: AccessVerifier, cloudflare: FakeAccess
) -> None:
    claims = await verifier.verify(cloudflare.token())
    assert claims["common_name"] == "0123456789abcdef.access"


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": ["some-other-application"]},
        {"aud": None},
        {"iss": "https://another-team.cloudflareaccess.com"},
        {"iss": None},
        {"exp": int(time.time()) - 3600},
        {"exp": None},
        {"iat": None},
        {"nbf": int(time.time()) + 3600},
    ],
    ids=["other-aud", "no-aud", "other-iss", "no-iss", "expired", "no-exp", "no-iat", "not-yet"],
)
async def test_token_with_wrong_claims_is_refused(
    verifier: AccessVerifier, cloudflare: FakeAccess, claims: dict[str, Any]
) -> None:
    with pytest.raises(AccessTokenInvalidError):
        await verifier.verify(cloudflare.token(**claims))


async def test_token_signed_with_someone_elses_key_is_refused(
    verifier: AccessVerifier, cloudflare: FakeAccess
) -> None:
    """Right key id, right claims, wrong signer: the forgery the old presence check let in."""
    attacker = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(AccessTokenInvalidError):
        await verifier.verify(cloudflare.token(signing_key=attacker))


@pytest.mark.parametrize(
    "token",
    ["", "x", "fake.jwt.here", "a.b.c", "e30.e30.", "x" * (access.MAX_TOKEN_LENGTH + 1)],
    ids=["empty", "word", "fake", "abc", "empty-json", "huge"],
)
async def test_garbage_is_refused(verifier: AccessVerifier, token: str) -> None:
    with pytest.raises(AccessTokenInvalidError):
        await verifier.verify(token)


async def test_token_cannot_choose_its_own_algorithm(
    verifier: AccessVerifier, cloudflare: FakeAccess
) -> None:
    """HS256 signed with a secret the caller chose, and the unsigned "none" algorithm."""
    secret = "a-secret-the-attacker-chose-of-32-bytes!"
    hs256 = jwt.encode(cloudflare.claims(), secret, algorithm="HS256", headers={"kid": "key-1"})
    unsigned = jwt.encode(cloudflare.claims(), None, algorithm="none", headers={"kid": "key-1"})
    for token in (hs256, unsigned):
        with pytest.raises(AccessTokenInvalidError):
            await verifier.verify(token)
    assert cloudflare.fetches == 0, "refused before any key was fetched"


async def test_token_without_a_key_id_is_refused(
    verifier: AccessVerifier, cloudflare: FakeAccess
) -> None:
    token = jwt.encode(cloudflare.claims(), cloudflare.keys["key-1"], algorithm="RS256")
    with pytest.raises(AccessTokenInvalidError):
        await verifier.verify(token)


async def test_keys_are_fetched_once_and_reused(
    verifier: AccessVerifier, cloudflare: FakeAccess
) -> None:
    for _ in range(5):
        await verifier.verify(cloudflare.token())
    assert cloudflare.fetches == 1


async def test_invented_key_ids_cannot_make_us_hammer_cloudflare(
    verifier: AccessVerifier, cloudflare: FakeAccess, clock: _Clock
) -> None:
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    await verifier.verify(cloudflare.token())
    for i in range(20):
        with pytest.raises(AccessTokenInvalidError):
            await verifier.verify(cloudflare.token(kid=f"made-up-{i}", signing_key=stranger))
    assert cloudflare.fetches == 1, "the first fetch was under a minute ago"

    clock.now += access.MIN_REFRESH_SECONDS
    with pytest.raises(AccessTokenInvalidError):
        await verifier.verify(cloudflare.token(kid="made-up-again", signing_key=stranger))
    assert cloudflare.fetches == 2


async def test_rotated_key_is_picked_up_and_a_retired_one_dropped(
    verifier: AccessVerifier, cloudflare: FakeAccess, clock: _Clock
) -> None:
    old = cloudflare.token()
    await verifier.verify(old)

    cloudflare.add_key("key-2")
    clock.now += access.MIN_REFRESH_SECONDS
    await verifier.verify(cloudflare.token(kid="key-2"))
    await verifier.verify(old)  # Cloudflare still publishes the previous key for a week

    retired = cloudflare.keys.pop("key-1")
    clock.now += access.MAX_KEY_AGE_SECONDS
    await verifier.verify(cloudflare.token(kid="key-2"))
    with pytest.raises(AccessTokenInvalidError):
        await verifier.verify(cloudflare.token(kid="key-1", signing_key=retired))


async def test_no_keys_and_cloudflare_unreachable_is_unavailable_not_invalid(
    verifier: AccessVerifier, cloudflare: FakeAccess, clock: _Clock
) -> None:
    cloudflare.down = True
    with pytest.raises(AccessKeysUnavailableError):
        await verifier.verify(cloudflare.token())
    with pytest.raises(AccessKeysUnavailableError):
        await verifier.verify(cloudflare.token())
    assert cloudflare.fetches == 1, "a failed fetch is not retried within the minute either"

    cloudflare.down = False
    clock.now += access.MIN_REFRESH_SECONDS
    await verifier.verify(cloudflare.token())


async def test_keys_already_held_keep_working_while_cloudflare_is_unreachable(
    verifier: AccessVerifier, cloudflare: FakeAccess, clock: _Clock
) -> None:
    await verifier.verify(cloudflare.token())
    cloudflare.down = True
    clock.now += access.MAX_KEY_AGE_SECONDS
    await verifier.verify(cloudflare.token())


async def test_key_document_without_usable_keys_is_ignored(clock: _Clock) -> None:
    async def junk() -> dict[str, Any]:
        return {
            "keys": [
                {"kty": "EC", "kid": "ec"},
                {"kty": "RSA"},
                "nonsense",
                {"kty": "RSA", "kid": "bad", "n": "!", "e": "!"},
            ]
        }

    verifier = AccessVerifier(TEAM_DOMAIN, AUDIENCE, fetch_jwks=junk, clock=clock)
    with pytest.raises(AccessKeysUnavailableError):
        await verifier.verify(FakeAccess().token())


def test_keys_come_from_the_teams_own_certs_url() -> None:
    verifier = AccessVerifier(TEAM_DOMAIN, AUDIENCE)
    assert verifier._certs_url == f"https://{TEAM_DOMAIN}/cdn-cgi/access/certs"


class _OneDocument(http.server.BaseHTTPRequestHandler):
    body = b"{}"

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def served() -> Iterator[Callable[[bytes], str]]:
    """Serve one document on a local port, standing in for Cloudflare's certs endpoint."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OneDocument)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def serve(body: bytes) -> str:
        _OneDocument.body = body
        return f"http://127.0.0.1:{server.server_address[1]}/cdn-cgi/access/certs"

    try:
        yield serve
    finally:
        server.shutdown()
        server.server_close()


async def test_keys_downloaded_over_http_verify_a_token(
    served: Callable[[bytes], str], cloudflare: FakeAccess
) -> None:
    """The real download path, end to end, against a local server."""
    url = served(json.dumps(await cloudflare.jwks()).encode())
    verifier = AccessVerifier(TEAM_DOMAIN, AUDIENCE)
    verifier._certs_url = url
    await verifier.verify(cloudflare.token())


@pytest.mark.parametrize(
    "body",
    [b"[1, 2]", b"not json", b'{"keys": "' + b"x" * access.MAX_JWKS_BYTES + b'"}'],
    ids=["not-an-object", "not-json", "too-large"],
)
def test_download_refuses_a_document_that_is_not_a_small_json_object(
    served: Callable[[bytes], str], body: bytes
) -> None:
    with pytest.raises(ValueError):
        access._download_json(served(body))
