"""Shared pytest fixtures.

Tests run against a real Postgres reached via `DATABASE_URL`. Tables are
truncated between tests rather than relying on transaction-level rollback —
asyncpg pools acquire fresh connections for each request, so transaction-per-test
would need a custom pool wrapper. TRUNCATE is simpler and fast enough at this
scale. `db_guard.py` refuses any database not named `*_test`.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from hrserv.access import AccessVerifier
from hrserv.auth import fingerprint_secret, generate_secret
from hrserv.config import NodeRole, Settings
from hrserv.db import close_pool, create_pool, insert_api_key
from hrserv.main import create_app
from tests.access_tokens import AUDIENCE, TEAM_DOMAIN, FakeAccess
from tests.db_guard import require_database_url, truncate_app_tables

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def database_url() -> str:
    return require_database_url()


@pytest.fixture(scope="session")
def settings_primary(database_url: str) -> Settings:
    """Settings for tests of the primary node — accepts writes."""
    return Settings(
        database_url=database_url,
        node_role=NodeRole.PRIMARY,
        require_cf_access_headers=False,
        max_upload_bytes=5 * 1024 * 1024,
    )


@pytest.fixture(scope="session")
def settings_replica(database_url: str) -> Settings:
    """Settings for tests of the replica node — refuses writes with 503."""
    return Settings(
        database_url=database_url,
        node_role=NodeRole.REPLICA,
        require_cf_access_headers=False,
    )


@pytest.fixture(scope="session")
def settings_with_cf_required(database_url: str) -> Settings:
    """Settings with the Cloudflare Access header check turned on."""
    return Settings(
        database_url=database_url,
        node_role=NodeRole.PRIMARY,
        require_cf_access_headers=True,
        cf_access_team_domain=TEAM_DOMAIN,
        cf_access_aud=AUDIENCE,
    )


@pytest.fixture
def cloudflare() -> FakeAccess:
    """The signing keys the app under test trusts when the Access check is on."""
    return FakeAccess()


@pytest.fixture
async def pool(database_url: str) -> AsyncIterator[asyncpg.Pool]:
    """Per-test asyncpg pool. Truncates app tables before yielding."""
    pool = await create_pool(database_url, min_size=1, max_size=2)
    try:
        async with pool.acquire() as conn:
            await truncate_app_tables(conn)
        yield pool
    finally:
        await close_pool(pool)


@pytest.fixture
async def seeded_key(pool: asyncpg.Pool) -> tuple[str, str]:
    """Insert a fresh API key, return (label, plaintext_secret)."""
    label = "test-frontend"
    secret = generate_secret()
    await insert_api_key(
        pool, label=label, key_sha256=fingerprint_secret(secret), scopes=["ingest"]
    )
    return label, secret


@pytest.fixture
def sample_payload() -> dict[str, Any]:
    """Load the canonical sample HRF JSON for upload tests."""
    return json.loads((FIXTURES_DIR / "sample_hrf.json").read_text())


@pytest.fixture
def sample_payload_bytes(sample_payload: dict[str, Any]) -> bytes:
    return json.dumps(sample_payload).encode("utf-8")


async def _make_client(
    settings: Settings, pool: asyncpg.Pool, cloudflare: FakeAccess | None = None
) -> AsyncIterator[AsyncClient]:
    """Build a FastAPI app wired to the shared pool and a matching async client.

    Bypasses the lifespan handler so tests don't have to spin up/tear down a
    pool per app instance. The route handlers read pool + settings from
    `app.state`, which is what they'd see in production.
    """
    app = create_app(settings=settings)
    app.state.pool = pool
    app.state.settings = settings
    if cloudflare is not None:
        # Same team and application as the settings; only the key source is replaced.
        app.state.access_verifier = AccessVerifier(
            TEAM_DOMAIN, AUDIENCE, fetch_jwks=cloudflare.jwks
        )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
async def client_primary(
    settings_primary: Settings, pool: asyncpg.Pool
) -> AsyncIterator[AsyncClient]:
    async for c in _make_client(settings_primary, pool):
        yield c


@pytest.fixture
async def client_replica(
    settings_replica: Settings, pool: asyncpg.Pool
) -> AsyncIterator[AsyncClient]:
    async for c in _make_client(settings_replica, pool):
        yield c


@pytest.fixture
async def client_cf_required(
    settings_with_cf_required: Settings, pool: asyncpg.Pool, cloudflare: FakeAccess
) -> AsyncIterator[AsyncClient]:
    async for c in _make_client(settings_with_cf_required, pool, cloudflare):
        yield c
