"""Mint a new API key: print the plaintext once and store its SHA-256.

The plaintext leaves this process on stdout exactly once — capture it into a
password manager immediately, because it is never recoverable from the database.

Usage:
    uv run hrserv-mint-key --label flask-frontend
    uv run hrserv-mint-key --label monitor --scope healthz
    uv run hrserv-mint-key --label visitor --expires-at 2027-06-30T00:00:00+00:00
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime

import asyncpg

from hrserv.auth import fingerprint_secret, generate_secret
from hrserv.config import load_settings
from hrserv.db import close_pool, create_pool, insert_api_key


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Mint a new HRServ API key and store its hash in the api_keys table."
    )
    parser.add_argument(
        "--label",
        required=True,
        help="Short identifier for the key, e.g. 'flask-frontend'. Becomes api_keys.id.",
    )
    parser.add_argument(
        "--scope",
        action="append",
        default=None,
        dest="scopes",
        help="Scope to grant; repeatable. Defaults to 'ingest'.",
    )
    parser.add_argument(
        "--expires-at",
        type=_moment,
        default=None,
        help="When the key stops working, e.g. 2027-06-30T00:00:00+00:00. Default: never.",
    )
    return parser.parse_args(argv)


def _moment(text: str) -> datetime:
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a date and time: {text!r}") from exc
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError("give a UTC offset, e.g. 2027-06-30T00:00:00+00:00")
    if moment <= datetime.now(UTC):
        raise argparse.ArgumentTypeError("is in the past")
    return moment


class LabelAlreadyExistsError(Exception):
    """Raised when --label collides with an existing api_keys.id."""


async def _mint(label: str, scopes: list[str], expires_at: datetime | None = None) -> str:
    """Insert a fresh key and return the plaintext to print.

    Raises LabelAlreadyExistsError if the label is taken; the caller exits
    cleanly so the operator sees a clear "rotate or pick a new label" message
    instead of an asyncpg traceback.
    """
    settings = load_settings()
    pool = await create_pool(settings.database_url)
    try:
        plaintext = generate_secret()
        try:
            await insert_api_key(
                pool,
                label=label,
                key_sha256=fingerprint_secret(plaintext),
                scopes=scopes,
                expires_at=expires_at,
            )
        except asyncpg.UniqueViolationError as e:
            raise LabelAlreadyExistsError(label) from e
        return plaintext
    finally:
        await close_pool(pool)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    scopes = args.scopes if args.scopes else ["ingest"]

    try:
        plaintext = asyncio.run(_mint(args.label, scopes, args.expires_at))
    except LabelAlreadyExistsError:
        print(
            f"ERROR: an API key labeled {args.label!r} already exists.\n"
            f"Labels are never reused. Re-run with a new one, such as "
            f"{args.label + '-YYYY-MM-DD'!r}.\n"
            f"Keep the old key active until the frontend uses the new one; revoking it "
            f"first breaks uploads. See docs/KEY_ROTATION.md.",
            file=sys.stderr,
        )
        return 1

    print(
        f"\nMinted API key for label={args.label!r} scopes={scopes}.\n"
        f"Copy the secret below into your password manager NOW — it will not be shown again:\n",
        file=sys.stderr,
    )
    if args.expires_at is not None:
        print(f"It stops working at {args.expires_at.isoformat()}.\n", file=sys.stderr)
    print(plaintext)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
