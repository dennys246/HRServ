"""What the operator is told when a key can't be minted."""

from __future__ import annotations

import asyncio

import pytest

from hrserv.scripts import mint_key


async def test_label_collision_does_not_tell_the_operator_to_revoke_first(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Revoking before the frontend has a new key takes uploads down."""

    async def taken(label: str, scopes: list[str]) -> str:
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
