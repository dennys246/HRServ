"""Keep the suite away from any database that isn't a throwaway one.

The tests TRUNCATE the submissions and API key tables. Production's database is
named `hrserv` on every node; the throwaway ones (docker-compose.test.yml and
CI) are named `hrserv_test`. So only a database whose name ends in `_test` is
accepted. The host is deliberately not part of the check: production is also
reachable on loopback, both on the macOS node and through an SSH tunnel.
"""

from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit

import asyncpg
import pytest

TEST_DB_SUFFIX = "_test"


class UnsafeTestDatabaseError(Exception):
    """DATABASE_URL points at something the suite must not wipe."""


def ensure_test_database(name: str) -> None:
    """Raise unless `name` marks a throwaway database."""
    if not name.endswith(TEST_DB_SUFFIX):
        raise UnsafeTestDatabaseError(
            f"Refusing to run: database {name!r} does not end in {TEST_DB_SUFFIX!r}, and these "
            "tests TRUNCATE hrf_submissions and api_keys. Use the throwaway database described "
            "in tests/README.md."
        )


def require_database_url() -> str:
    """Return DATABASE_URL; skip if unset, refuse without connecting if unsafe."""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.skip(
            "DATABASE_URL not set. Run "
            "`docker compose -f docker/docker-compose.test.yml up -d` "
            "and export DATABASE_URL.",
            allow_module_level=False,
        )
    ensure_test_database(unquote(urlsplit(dsn).path.removeprefix("/")))
    return dsn


async def truncate_app_tables(conn: asyncpg.Connection) -> None:
    """Empty the app tables, after asking the server which database this is.

    The server's answer is the one that counts: the URL check above could be
    fooled by anything that routes a connection elsewhere.
    """
    ensure_test_database(await conn.fetchval("SELECT current_database()"))
    await conn.execute(
        "TRUNCATE TABLE hrf_submissions RESTART IDENTITY CASCADE;"
        "TRUNCATE TABLE api_keys RESTART IDENTITY CASCADE;"
    )
