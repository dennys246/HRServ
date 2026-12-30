"""/healthz behavior."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import asyncpg
import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.integration


async def test_healthz_returns_200_when_db_up(client_primary: AsyncClient) -> None:
    r = await client_primary.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body == {"status": "ok", "db": True, "node_role": "primary"}


async def test_healthz_replica_role_in_body(client_replica: AsyncClient) -> None:
    r = await client_replica.get("/healthz")
    assert r.status_code == 200
    assert r.json()["node_role"] == "replica"


async def test_healthz_returns_503_when_db_unreachable(
    client_primary: AsyncClient, pool: asyncpg.Pool
) -> None:
    # Close the pool to simulate DB unavailability; ping() catches and returns False.
    await pool.close()
    r = await client_primary.get("/healthz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "degraded"
    assert body["db"] is False


async def test_healthz_supports_head_for_monitoring_probes(
    client_primary: AsyncClient,
) -> None:
    """Monitoring tools (UptimeRobot, BetterStack, Pingdom) default to HEAD.
    Without the explicit HEAD route, the GET-only endpoint returns 405 and the
    monitor flaps even though the service is healthy. Verify HEAD works.
    """
    r = await client_primary.head("/healthz")
    assert r.status_code == 200
    # Per RFC 7231 §4.3.2, HEAD MUST NOT send a body. Starlette enforces this
    # automatically for routes that declare both GET and HEAD methods.
    assert r.content == b""


async def test_healthz_head_returns_503_when_db_unreachable(
    client_primary: AsyncClient, pool: asyncpg.Pool
) -> None:
    """HEAD should mirror GET's status semantics, including the 503 path."""
    await pool.close()
    r = await client_primary.head("/healthz")
    assert r.status_code == 503
    assert r.content == b""


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_interactive_docs_and_schema_are_not_served(
    client_primary: AsyncClient, path: str
) -> None:
    """What HRServ exposes must not depend on the tunnel's path rules."""
    r = await client_primary.get(path)
    assert r.status_code == 404


async def test_a_flood_of_health_checks_costs_one_database_check(
    client_primary: AsyncClient,
) -> None:
    """/healthz is public; it must not be able to occupy the pool that uploads need."""
    from hrserv import db

    with patch("hrserv.db.ping", wraps=db.ping) as counted:
        responses = await asyncio.gather(*(client_primary.get("/healthz") for _ in range(40)))
    assert {r.status_code for r in responses} == {200}
    assert counted.call_count == 1


async def test_healthz_answers_while_every_connection_is_busy(
    client_primary: AsyncClient, pool: asyncpg.Pool
) -> None:
    """Once it has a recent answer, a health check needs no connection at all."""
    assert (await client_primary.get("/healthz")).status_code == 200
    async with pool.acquire(), pool.acquire():
        r = await asyncio.wait_for(client_primary.get("/healthz"), timeout=2)
    assert r.status_code == 200


async def test_healthz_cache_setting_reaches_the_app(pool: asyncpg.Pool, database_url: str) -> None:
    """With the cache turned off by its setting, every request checks the database."""
    from httpx import ASGITransport

    from hrserv import db
    from hrserv.config import NodeRole, Settings
    from hrserv.main import create_app

    settings = Settings(
        database_url=database_url,
        node_role=NodeRole.PRIMARY,
        require_cf_access_headers=False,
        healthz_cache_seconds=0,
    )
    app = create_app(settings=settings)
    app.state.pool = pool
    app.state.settings = settings
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch("hrserv.db.ping", wraps=db.ping) as counted:
            await client.get("/healthz")
            await client.get("/healthz")
    assert counted.call_count == 2
