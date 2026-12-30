"""A stand-in for Cloudflare Access in tests: signing keys, their JWKS, and tokens."""

from __future__ import annotations

import functools
import json
import time
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

TEAM_DOMAIN = "test-team.cloudflareaccess.com"
AUDIENCE = "aud-of-the-upload-application"


@functools.cache
def _rsa_key(index: int) -> rsa.RSAPrivateKey:
    """Generating a key is slow, and tests only need keys that differ from each other."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeAccess:
    """Holds signing keys by key id, serves them as JWKS, and counts how often it is asked."""

    def __init__(self) -> None:
        self.keys: dict[str, rsa.RSAPrivateKey] = {}
        self.fetches = 0
        self.down = False
        self.add_key("key-1")

    def add_key(self, kid: str) -> None:
        self.keys[kid] = _rsa_key(len(self.keys))

    async def jwks(self) -> dict[str, Any]:
        self.fetches += 1
        if self.down:
            raise OSError("cannot reach Cloudflare")
        entries = []
        for kid, key in self.keys.items():
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
            entries.append({**jwk, "kid": kid, "alg": "RS256", "use": "sig"})
        return {"keys": entries, "public_cert": {}, "public_certs": []}

    def claims(self, **overrides: Any) -> dict[str, Any]:
        """Claims of a service-token style Access JWT. Pass a claim as None to leave it out."""
        now = int(time.time())
        payload: dict[str, Any] = {
            "type": "app",
            "aud": [AUDIENCE],
            "iss": f"https://{TEAM_DOMAIN}",
            "iat": now,
            "exp": now + 300,
            "common_name": "0123456789abcdef.access",
            "sub": "",
            **overrides,
        }
        return {name: value for name, value in payload.items() if value is not None}

    def token(self, *, kid: str = "key-1", signing_key: Any = None, **claims: Any) -> str:
        """A token as Cloudflare would sign it, or signed with `signing_key` instead."""
        return jwt.encode(
            self.claims(**claims),
            signing_key or self.keys[kid],
            algorithm="RS256",
            headers={"kid": kid},
        )
