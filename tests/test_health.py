"""/healthz behavior."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from hrserv.config import NodeRole, Settings
from hrserv.db import create_pool
from hrserv.main import create_app
from tests.postgres_pair import PostgresPair, new_pair_location

pytestmark = pytest.mark.integration


async def test_healthz_returns_200_when_db_up(client_primary: AsyncClient) -> None:
    r = await client_primary.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body == {"status": "ok", "db": True, "node_role": "primary"}


@pytest.fixture(scope="module")
def postgres_pair() -> Iterator[PostgresPair]:
    pair = PostgresPair(*new_pair_location())
    try:
        pair.seed()
        yield pair
    finally:
        pair.remove()


@asynccontextmanager
async def _node(role: NodeRole, dsn: str) -> AsyncIterator[AsyncClient]:
    settings = Settings(database_url=dsn, node_role=role, require_cf_access_headers=False)
    app = create_app(settings=settings)
    app.state.settings = settings
    app.state.pool = await create_pool(dsn, min_size=1, max_size=1)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        await app.state.pool.close()


async def test_healthz_replica_on_a_standby_is_healthy(postgres_pair: PostgresPair) -> None:
    async with _node(NodeRole.REPLICA, postgres_pair.dsn("standby")) as client:
        r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": True, "node_role": "replica"}


async def test_healthz_primary_role_on_a_standby_is_not_healthy(
    postgres_pair: PostgresPair, caplog: pytest.LogCaptureFixture
) -> None:
    """A leftover NODE_ROLE=primary: the database would refuse every upload, so
    nothing may tell a monitor or the upload page that this node is a primary."""
    async with _node(NodeRole.PRIMARY, postgres_pair.dsn("standby")) as client:
        r = await client.get("/healthz")
        head = await client.head("/healthz")
    assert r.status_code == head.status_code == 503
    assert r.json() == {"status": "degraded", "db": True, "node_role": "replica"}
    assert "NODE_ROLE is primary but Postgres is a standby" in caplog.text


async def test_healthz_replica_role_on_a_writable_database_is_not_healthy(
    client_replica: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """A primary that lost its role setting, or a replica on an empty volume. It
    refuses every upload, which used to look healthy."""
    r = await client_replica.get("/healthz")
    assert r.status_code == 503
    assert r.json() == {"status": "degraded", "db": True, "node_role": "replica"}
    assert "NODE_ROLE is replica but Postgres is not a standby" in caplog.text


async def test_healthz_notices_a_promotion_without_a_restart(postgres_pair: PostgresPair) -> None:
    # Last user of the module's pair: it ends the standby for good.
    async with _node(NodeRole.PRIMARY, postgres_pair.dsn("standby")) as client:
        assert (await client.get("/healthz")).status_code == 503
        postgres_pair.sql("standby", "SELECT pg_promote(true, 30)")
        r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": True, "node_role": "primary"}


async def test_healthz_returns_503_when_db_unreachable(
    client_primary: AsyncClient, pool: asyncpg.Pool
) -> None:
    # Close the pool to simulate DB unavailability; is_standby() catches and returns None.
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
