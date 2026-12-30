"""What the operator is told when a key can't be minted."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import asyncpg
import pytest

from hrserv.auth import AuthenticatedKey, authenticate
from hrserv.scripts import mint_key


async def test_label_collision_does_not_tell_the_operator_to_revoke_first(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Revoking before the frontend has a new key takes uploads down."""

    async def taken(label: str, scopes: list[str], expires_at: object = None) -> str:
        raise mint_key.LabelAlreadyExistsError(label)

    monkeypatch.setattr(mint_key, "_mint", taken)

    # main() calls asyncio.run(), which would discard pytest-asyncio's loop if it
    # ran on this thread.
    assert await asyncio.to_thread(mint_key.main, ["--label", "render-frontend"]) == 1

    captured = capsys.readouterr()
    assert captured.out == "", "stdout is reserved for the secret"
    assert "already exists" in captured.err
    assert "render-frontend-YYYY-MM-DD" in captured.err
    assert "Keep the old key active" in captured.err
    assert "UPDATE api_keys" not in captured.err


@pytest.mark.integration
async def test_minted_key_authenticates_and_its_plaintext_is_not_stored(
    pool: asyncpg.Pool, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("NODE_ROLE", "primary")

    secret = await mint_key._mint("render-frontend", ["ingest"])

    matched = await authenticate(pool, secret, required_scope="ingest")
    assert matched == AuthenticatedKey(id="render-frontend", scopes=("ingest",))
    row = await pool.fetchrow("SELECT * FROM api_keys WHERE id = 'render-frontend'")
    assert row is not None
    assert secret not in str(dict(row))


@pytest.mark.integration
async def test_key_can_be_minted_with_an_end_date(
    pool: asyncpg.Pool,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("NODE_ROLE", "primary")

    code = await asyncio.to_thread(
        mint_key.main, ["--label", "visitor", "--expires-at", "2999-01-01T00:00:00+00:00"]
    )

    assert code == 0
    captured = capsys.readouterr()
    assert "stops working at 2999-01-01" in captured.err
    assert await authenticate(pool, captured.out.strip(), required_scope="ingest") is not None
    ends = await pool.fetchval("SELECT expires_at FROM api_keys WHERE id = 'visitor'")
    assert ends == datetime(2999, 1, 1, tzinfo=UTC)


@pytest.mark.integration
async def test_key_minted_without_an_end_date_has_none(
    pool: asyncpg.Pool, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("NODE_ROLE", "primary")
    await mint_key._mint("render-frontend", ["ingest"])
    assert await pool.fetchval("SELECT expires_at FROM api_keys") is None


@pytest.mark.parametrize(
    "moment",
    ["2999-01-01T00:00:00", "2999-01-01", "2000-01-01T00:00:00+00:00", "next week"],
    ids=["no-offset", "date-only", "past", "not-a-date"],
)
def test_unusable_end_date_is_refused_before_anything_is_minted(
    moment: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        mint_key.main(["--label", "visitor", "--expires-at", moment])
    assert stopped.value.code == 2
    assert capsys.readouterr().out == ""
