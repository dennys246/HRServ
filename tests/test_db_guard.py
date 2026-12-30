"""The suite must refuse to run against anything but a throwaway database."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from tests.db_guard import (
    UnsafeTestDatabaseError,
    ensure_test_database,
    require_database_url,
    truncate_app_tables,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _on_postgres_db(dsn: str) -> str:
    """The same server's `postgres` database: real, and not a throwaway one."""
    return urlunsplit(urlsplit(dsn)._replace(path="/postgres"))


@pytest.mark.parametrize("name", ["hrserv", "postgres", "", "hrserv_test_backup", "test"])
def test_other_database_names_are_refused(name: str) -> None:
    with pytest.raises(UnsafeTestDatabaseError):
        ensure_test_database(name)


def test_throwaway_database_name_is_accepted() -> None:
    ensure_test_database("hrserv_test")


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://hrserv:hunter2@postgres:5432/hrserv",
        # Loopback is not proof of safety: the macOS primary listens here.
        "postgresql://hrserv:hunter2@127.0.0.1:15432/hrserv",
        "postgresql://hrserv:hunter2@127.0.0.1:15432",
        "postgresql://hrserv:hunter2@127.0.0.1:15432/hrserv?application_name=hrserv_test",
    ],
)
def test_production_urls_are_refused_without_leaking_the_password(
    monkeypatch: pytest.MonkeyPatch, dsn: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", dsn)
    with pytest.raises(UnsafeTestDatabaseError) as excinfo:
        require_database_url()
    assert "hunter2" not in str(excinfo.value)


def test_test_database_url_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    dsn = "postgresql://postgres:postgres@127.0.0.1:55432/hrserv_test"
    monkeypatch.setenv("DATABASE_URL", dsn)
    assert require_database_url() == dsn


async def test_truncate_asks_the_server_which_database_it_is(database_url: str) -> None:
    """Connect to the server's `postgres` database: refusal must come first.

    The app tables don't exist there, so running the TRUNCATE before the check
    would raise UndefinedTableError instead.
    """
    conn = await asyncpg.connect(_on_postgres_db(database_url))
    try:
        with pytest.raises(UnsafeTestDatabaseError):
            await truncate_app_tables(conn)
    finally:
        await conn.close()


def test_fixtures_actually_use_the_guard(database_url: str) -> None:
    """Run a real database test in a child pytest aimed at a non-test database."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_auth.py"],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": _on_postgres_db(database_url)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert "Refusing to run: database 'postgres'" in result.stdout
    assert "UndefinedTableError" not in result.stdout, "a TRUNCATE was attempted"
