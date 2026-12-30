"""POST /upload_json — the trust boundary. Cover every contract clause."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import asyncpg
import pytest
from httpx import AsyncClient

from tests.access_tokens import FakeAccess

pytestmark = pytest.mark.integration


def _multipart(
    body: bytes, filename: str = "study_HRFs_2026-05-11_10-00-00_a1b2c3d4.json"
) -> dict[str, Any]:
    return {"jsonFile": (filename, body, "application/json")}


async def test_happy_path(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
    pool: asyncpg.Pool,
) -> None:
    label, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret, "CF-Connecting-IP": "203.0.113.5"},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert isinstance(body["id"], int) and body["id"] > 0
    assert body["stored_filename"].endswith(".json")

    row = await pool.fetchrow("SELECT * FROM hrf_submissions WHERE id = $1", body["id"])
    assert row is not None
    assert row["submitter_email"] == "researcher@example.edu"
    assert row["study"] == "flanker-pilot"
    assert row["doi"] == "10.1000/abcd.1234"
    assert row["api_key_id"] == label
    assert str(row["client_ip"]) == "203.0.113.5"
    assert row["size_bytes"] == len(sample_payload_bytes)
    assert len(row["content_sha256"]) == 64
    # The asyncpg JSONB codec decodes content for us — it's already a dict.
    assert row["content"]["_hrf_submission"]["study"] == "flanker-pilot"


async def test_missing_api_key_returns_401(
    client_primary: AsyncClient, sample_payload_bytes: bytes
) -> None:
    r = await client_primary.post("/upload_json", files=_multipart(sample_payload_bytes))
    assert r.status_code == 401
    assert "x-api-key" in r.text.lower()


async def test_invalid_api_key_returns_401(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
) -> None:
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": "not-a-real-secret"},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 401
    assert "invalid" in r.text.lower()


async def test_replica_role_returns_503(
    client_replica: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
) -> None:
    _, secret = seeded_key
    r = await client_replica.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 503
    assert "primary" in r.text.lower()


async def test_missing_cf_access_headers_returns_401_when_required(
    client_cf_required: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
) -> None:
    _, secret = seeded_key
    r = await client_cf_required.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 401
    assert "cloudflare" in r.text.lower() or "access" in r.text.lower()


async def test_valid_cf_access_token_passes_defense_in_depth(
    client_cf_required: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
    cloudflare: FakeAccess,
) -> None:
    _, secret = seeded_key
    r = await client_cf_required.post(
        "/upload_json",
        headers={"x-api-key": secret, "Cf-Access-Jwt-Assertion": cloudflare.token()},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    "access_headers",
    [
        {"Cf-Access-Jwt-Assertion": "fake.jwt.here"},
        {"Cf-Access-Authenticated-User-Email": "frontend@example.com"},
        {
            "Cf-Access-Authenticated-User-Email": "frontend@example.com",
            "Cf-Access-Jwt-Assertion": "fake.jwt.here",
        },
    ],
    ids=["fake-token", "email-only", "both"],
)
async def test_made_up_cf_access_headers_are_refused_even_with_a_valid_api_key(
    client_cf_required: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
    pool: asyncpg.Pool,
    access_headers: dict[str, str],
) -> None:
    """Anyone can send these header names. This exact request used to be accepted."""
    _, secret = seeded_key
    r = await client_cf_required.post(
        "/upload_json",
        headers={"x-api-key": secret, **access_headers},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("text/plain")
    assert "cloudflare access" in r.text.lower()
    assert await pool.fetchval("SELECT count(*) FROM hrf_submissions") == 0


async def test_cf_access_token_for_another_application_is_refused(
    client_cf_required: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
    cloudflare: FakeAccess,
) -> None:
    """Signed by the right team, but for a different Access application."""
    _, secret = seeded_key
    token = cloudflare.token(aud=["some-other-application"])
    r = await client_cf_required.post(
        "/upload_json",
        headers={"x-api-key": secret, "Cf-Access-Jwt-Assertion": token},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 401
    assert r.text == "Cloudflare Access token is not valid"


async def test_cf_access_is_checked_before_the_api_key(
    client_cf_required: AsyncClient, sample_payload_bytes: bytes
) -> None:
    """Without a valid token, a caller learns nothing about API keys."""
    r = await client_cf_required.post(
        "/upload_json",
        headers={"x-api-key": "not-a-real-secret", "Cf-Access-Jwt-Assertion": "fake.jwt.here"},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 401
    assert "api key" not in r.text.lower()


async def test_upload_is_refused_with_503_while_access_keys_cannot_be_fetched(
    client_cf_required: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
    cloudflare: FakeAccess,
) -> None:
    """Not knowing is not the same as the token being bad: say so, and let it in next time."""
    _, secret = seeded_key
    cloudflare.down = True
    headers = {"x-api-key": secret, "Cf-Access-Jwt-Assertion": cloudflare.token()}
    r = await client_cf_required.post(
        "/upload_json", headers=headers, files=_multipart(sample_payload_bytes)
    )
    assert r.status_code == 503
    assert r.headers["content-type"].startswith("text/plain")
    assert "try again" in r.text.lower()


async def test_oversize_content_length_returns_413(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
) -> None:
    _, secret = seeded_key
    # An oversized Content-Length alone is refused, whatever the body holds.
    huge = 10 * 1024 * 1024
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret, "Content-Length": str(huge)},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 413


async def test_oversize_body_returns_413(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
) -> None:
    _, secret = seeded_key
    # Synthesize a payload larger than the 5 MiB default limit. Use a dict with
    # a single huge string value so it's valid JSON.
    big = json.dumps({"_hrf_submission": {}, "blob": "x" * (6 * 1024 * 1024)}).encode()
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(big),
    )
    assert r.status_code == 413


async def test_invalid_json_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(b"{this is not json"),
    )
    assert r.status_code == 400
    assert "json" in r.text.lower()


async def test_scalar_json_root_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(b'"a bare string is not an HRF"'),
    )
    assert r.status_code == 400
    assert "object" in r.text.lower() or "array" in r.text.lower()


async def test_array_root_accepted(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    pool: asyncpg.Pool,
) -> None:
    _, secret = seeded_key
    body = json.dumps([{"some": "hrf-like content"}]).encode()
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(body, filename="array_root.json"),
    )
    assert r.status_code == 200
    row = await pool.fetchrow(
        "SELECT submitter_email, study, doi FROM hrf_submissions WHERE id = $1",
        r.json()["id"],
    )
    assert row is not None
    # Array root: no _hrf_submission envelope is possible, so hot fields stay NULL.
    assert row["submitter_email"] is None
    assert row["study"] is None


async def test_idempotent_retry_returns_same_id(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
) -> None:
    _, secret = seeded_key

    def post() -> Any:
        return client_primary.post(
            "/upload_json",
            headers={"x-api-key": secret},
            files=_multipart(sample_payload_bytes),
        )

    first = await post()
    second = await post()
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert first.json()["stored_filename"] == second.json()["stored_filename"]


async def test_different_content_under_a_stored_name_returns_409_and_keeps_the_first(
    client_primary: AsyncClient, seeded_key: tuple[str, str], pool: asyncpg.Pool
) -> None:
    """Answering 200 with the old id would tell the second researcher a lost upload was stored."""
    _, secret = seeded_key

    def body(value: int) -> bytes:
        payload = {"_hrf_submission": {"stored_filename": "taken.json"}, "data": value}
        return json.dumps(payload).encode()

    first = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret}, files=_multipart(body(1))
    )
    second = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret}, files=_multipart(body(2))
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 409
    assert second.headers["content-type"].startswith("text/plain")
    assert "already stored" in second.text
    assert "taken.json" not in second.text
    rows = await pool.fetch("SELECT id, content FROM hrf_submissions")
    assert [(r["id"], r["content"]["data"]) for r in rows] == [(first.json()["id"], 1)]


async def test_uploads_racing_for_one_name_store_exactly_one_and_say_so_honestly(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    pool: asyncpg.Pool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Whoever loses the race must hear 409, and a twin of the winner must get its id."""
    label, secret = seeded_key

    def post(value: int) -> Any:
        payload = {"_hrf_submission": {"stored_filename": "race.json"}, "data": value}
        return client_primary.post(
            "/upload_json",
            headers={"x-api-key": secret},
            files=_multipart(json.dumps(payload).encode()),
        )

    with caplog.at_level("WARNING", logger="hrserv.ingest"):
        responses = await asyncio.gather(*(post(v) for v in (1, 1, 2, 2, 3, 3)))

    [row] = await pool.fetch("SELECT id, content FROM hrf_submissions")
    winner = row["content"]["data"]
    for value, r in zip((1, 1, 2, 2, 3, 3), responses, strict=True):
        if value == winner:
            assert (r.status_code, r.json()["id"]) == (200, row["id"])
        else:
            assert r.status_code == 409
    refusals = [m for m in caplog.messages if "Refused upload" in m]
    assert len(refusals) == 4
    assert f"id={row['id']}" in refusals[0] and label in refusals[0]


async def test_stored_filename_falls_back_to_multipart_filename(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    pool: asyncpg.Pool,
) -> None:
    """If _hrf_submission lacks stored_filename, fall back to the upload's filename."""
    _, secret = seeded_key
    payload = {"_hrf_submission": {"email": "x@y"}, "data": [1, 2, 3]}
    body = json.dumps(payload).encode()
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(body, filename="fallback-name.json"),
    )
    assert r.status_code == 200
    assert r.json()["stored_filename"] == "fallback-name.json"


async def test_malformed_multipart_returns_plain_text_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    """A multipart upload without a real file gets a plain-text 400, so the
    frontend's flash() shows something human-readable instead of JSON.
    """
    _, secret = seeded_key
    body = json.dumps({"just": "an object"}).encode()
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files={"jsonFile": ("", body, "application/json")},
    )
    assert r.status_code == 400
    # Plain text, not JSON — flash()-friendly.
    assert r.headers["content-type"].startswith("text/plain")
    assert "{" not in r.text  # not a JSON body


async def test_malformed_cf_connecting_ip_is_dropped_not_error(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload_bytes: bytes,
    pool: asyncpg.Pool,
) -> None:
    """A garbled CF-Connecting-IP gets dropped, not propagated to Postgres.

    Without the boundary validation in ingest._validate_client_ip, the INET cast
    would raise asyncpg.InvalidTextRepresentationError mid-insert and return a
    500 with the raw error leaking — violating the safe-to-flash contract.
    """
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret, "CF-Connecting-IP": "not-an-ip-address!!!"},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 200, r.text
    row = await pool.fetchrow("SELECT client_ip FROM hrf_submissions WHERE id = $1", r.json()["id"])
    assert row is not None
    assert row["client_ip"] is None


async def test_api_key_without_ingest_scope_returns_401(
    client_primary: AsyncClient,
    pool: asyncpg.Pool,
    sample_payload_bytes: bytes,
) -> None:
    """An otherwise-valid key whose scopes don't include 'ingest' must be rejected."""
    from hrserv.auth import fingerprint_secret, generate_secret
    from hrserv.db import insert_api_key

    secret = generate_secret()
    await insert_api_key(
        pool, label="readonly-key", key_sha256=fingerprint_secret(secret), scopes=["readonly"]
    )

    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("text/plain")


async def test_nan_or_infinity_in_payload_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    """JSON's NaN/Infinity extensions aren't valid JSON and Postgres JSONB rejects them.

    Reject at the parse step (via parse_constant) rather than letting the DB
    raise a 500 mid-insert.
    """
    _, secret = seeded_key
    body = b'{"_hrf_submission": {"stored_filename": "x.json"}, "value": NaN}'
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(body),
    )
    assert r.status_code == 400
    assert r.headers["content-type"].startswith("text/plain")
    assert "nan" in r.text.lower()


async def test_infinity_in_payload_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    _, secret = seeded_key
    body = b'{"_hrf_submission": {"stored_filename": "x.json"}, "v": Infinity}'
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(body),
    )
    assert r.status_code == 400
    assert "infinity" in r.text.lower()


async def test_content_persisted_verbatim_with_envelope(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    sample_payload: dict[str, Any],
    sample_payload_bytes: bytes,
    pool: asyncpg.Pool,
) -> None:
    """The stored `content` column round-trips the original JSON intact."""
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 200
    row = await pool.fetchrow("SELECT content FROM hrf_submissions WHERE id = $1", r.json()["id"])
    assert row is not None
    assert row["content"] == sample_payload


# --- Nothing is buffered before the key and the size limit have been checked ---


class _CountingBody:
    """A chunked multipart body that records how much of it the server pulled."""

    boundary = "hrserv-test-boundary"

    def __init__(self, file_bytes: int, chunk: int = 64 * 1024) -> None:
        self.headers = {"Content-Type": f"multipart/form-data; boundary={self.boundary}"}
        head = (
            f'--{self.boundary}\r\nContent-Disposition: form-data; name="jsonFile"; '
            f'filename="big.json"\r\nContent-Type: application/json\r\n\r\n'
        ).encode()
        payload = b'{"blob": "' + b"x" * file_bytes + b'"}'
        self.body = head + payload + f"\r\n--{self.boundary}--\r\n".encode()
        self.chunk = chunk
        self.sent = 0

    async def __aiter__(self) -> Any:
        for start in range(0, len(self.body), self.chunk):
            piece = self.body[start : start + self.chunk]
            self.sent += len(piece)
            yield piece


async def test_wrong_key_with_a_legal_size_body_is_answered_after_the_body_is_received(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    """Refusing mid-upload can reach the frontend as a proxy error instead of this 401."""
    body = _CountingBody(file_bytes=1024 * 1024)
    r = await client_primary.post(
        "/upload_json",
        headers={**body.headers, "x-api-key": "not-a-real-secret"},
        content=body,
    )
    assert r.status_code == 401
    assert "invalid" in r.text.lower()
    assert body.sent == len(body.body)
    assert "connection" not in r.headers


@pytest.mark.parametrize("key", ["not-a-real-secret", None], ids=["wrong-key", "no-key"])
async def test_refusal_stops_receiving_an_oversize_body_and_closes(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    settings_primary: Any,
    key: str | None,
) -> None:
    """Without the close, the server would go on receiving whatever the caller sends."""
    limit = settings_primary.max_upload_bytes
    body = _CountingBody(file_bytes=4 * limit)
    headers = {**body.headers, **({"x-api-key": key} if key else {})}
    r = await client_primary.post("/upload_json", headers=headers, content=body)
    assert r.status_code == 401
    assert r.headers["connection"] == "close"
    assert body.sent <= limit + 64 * 1024 + body.chunk


async def test_replica_discards_the_body_before_refusing(
    client_replica: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    body = _CountingBody(file_bytes=1024)
    r = await client_replica.post("/upload_json", headers=body.headers, content=body)
    assert r.status_code == 503
    assert body.sent == len(body.body)


async def test_declared_oversize_body_is_refused_without_reading_it(
    client_primary: AsyncClient, seeded_key: tuple[str, str], settings_primary: Any
) -> None:
    _, secret = seeded_key
    body = _CountingBody(file_bytes=2 * settings_primary.max_upload_bytes)
    for key in (secret, "not-a-real-secret"):
        r = await client_primary.post(
            "/upload_json",
            headers={**body.headers, "x-api-key": key, "Content-Length": str(len(body.body))},
            content=body,
        )
        assert r.status_code == (413 if key == secret else 401)
        assert r.headers["connection"] == "close"
    assert body.sent == 0


async def test_invalid_content_length_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str], sample_payload_bytes: bytes
) -> None:
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret, "Content-Length": "lots"},
        files=_multipart(sample_payload_bytes),
    )
    assert r.status_code == 400
    assert "content-length" in r.text.lower()


async def test_caller_hanging_up_mid_upload_is_not_a_server_error(
    settings_primary: Any, pool: asyncpg.Pool, seeded_key: tuple[str, str]
) -> None:
    from hrserv.main import create_app

    _, secret = seeded_key
    app = create_app(settings=settings_primary)
    app.state.pool = pool
    app.state.settings = settings_primary
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/upload_json",
        "raw_path": b"/upload_json",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"x-api-key", secret.encode()),
            (b"content-type", b"multipart/form-data; boundary=b"),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    events: list[dict[str, Any]] = [
        {"type": "http.request", "body": b"--b\r\n", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return events.pop(0)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    assert sent[0]["status"] == 400


async def test_oversize_body_without_content_length_stops_being_read_at_the_limit(
    client_primary: AsyncClient, seeded_key: tuple[str, str], settings_primary: Any
) -> None:
    """A chunked upload declares no size, so only counting what arrives can stop it."""
    _, secret = seeded_key
    limit = settings_primary.max_upload_bytes
    body = _CountingBody(file_bytes=4 * limit)
    r = await client_primary.post(
        "/upload_json", headers={**body.headers, "x-api-key": secret}, content=body
    )
    assert r.status_code == 413
    assert r.headers["connection"] == "close"
    assert "content-length" not in {k.lower() for k in r.request.headers}
    assert body.sent <= limit + 64 * 1024 + body.chunk
    assert body.sent < len(body.body)


async def test_file_of_exactly_the_limit_is_accepted(
    client_primary: AsyncClient, seeded_key: tuple[str, str], settings_primary: Any
) -> None:
    """The limit is on the JSON file; the multipart wrapping must not eat into it."""
    _, secret = seeded_key
    limit = settings_primary.max_upload_bytes
    frame = len(b'{"blob": ""}')
    body = b'{"blob": "' + b"x" * (limit - frame) + b'"}'
    assert len(body) == limit
    r = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret}, files=_multipart(body)
    )
    assert r.status_code == 200, r.text

    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(body[:-2] + b'x"}', filename="one-byte-over.json"),
    )
    assert r.status_code == 413


async def test_non_multipart_body_returns_plain_text_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret, "Content-Type": "application/json"},
        content=b'{"a": 1}',
    )
    assert r.status_code == 400
    assert r.headers["content-type"].startswith("text/plain")
    assert "jsonFile" in r.text


_PART = b'Content-Disposition: form-data; name="jsonFile"; filename="a.json"\r\n\r\n{}'


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("multipart/form-data", b"no boundary anywhere"),
        ("multipart/form-data; boundary=bnd", b"garbage"),
        ("multipart/form-data; boundary=bnd", b"--other\r\n" + _PART + b"\r\n--other--\r\n"),
        ("multipart/form-data; boundary=bnd", b"--bnd\r\nContent Disposition: x\r\n\r\n{}"),
        ("multipart/form-data; boundary=bnd", b"--bnd\n" + _PART.replace(b"\r\n", b"\n")),
        ("multipart/form-data; boundary=", b"--\r\n" + _PART),
        ('multipart/form-data; boundary="', b"--\r\n" + _PART),
    ],
    ids=["no-boundary", "garbage", "other-boundary", "bad-header", "lf-only", "empty", "quote"],
)
async def test_broken_multipart_returns_plain_text_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str], content_type: str, body: bytes
) -> None:
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret, "Content-Type": content_type}, content=body
    )
    assert r.status_code == 400, r.text
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text.startswith("Malformed request")


async def test_second_file_in_the_upload_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str], sample_payload_bytes: bytes
) -> None:
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=[
            ("jsonFile", ("a.json", sample_payload_bytes, "application/json")),
            ("extra", ("b.json", b"{}", "application/json")),
        ],
    )
    assert r.status_code == 400
    assert r.text.startswith("Malformed request")


def _raw_upload(filename_param: bytes, payload: bytes) -> tuple[dict[str, str], bytes]:
    """A multipart body whose filename parameter is written byte for byte."""
    body = (
        b'--bnd\r\nContent-Disposition: form-data; name="jsonFile"; '
        + filename_param
        + b"\r\nContent-Type: application/json\r\n\r\n"
        + payload
        + b"\r\n--bnd--\r\n"
    )
    return {"Content-Type": "multipart/form-data; boundary=bnd"}, body


@pytest.mark.parametrize(
    "filename_param",
    [b'filename="a\x00b.json"', b"filename*=utf-8''a%00b.json", b'filename="' + b"n" * 600 + b'"'],
    ids=["nul", "encoded-nul", "600-chars"],
)
async def test_unstorable_multipart_filename_is_left_out_not_a_500(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    pool: asyncpg.Pool,
    filename_param: bytes,
) -> None:
    """The envelope names the file; a bad multipart filename is only the spare copy."""
    _, secret = seeded_key
    headers, body = _raw_upload(
        filename_param, b'{"_hrf_submission": {"stored_filename": "kept.json"}}'
    )
    r = await client_primary.post(
        "/upload_json", headers={**headers, "x-api-key": secret}, content=body
    )
    assert r.status_code == 200, r.text
    row = await pool.fetchrow("SELECT * FROM hrf_submissions WHERE id = $1", r.json()["id"])
    assert row is not None
    assert row["stored_filename"] == "kept.json"
    assert row["original_filename"] is None


async def test_unstorable_filename_with_nothing_else_to_use_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    _, secret = seeded_key
    headers, body = _raw_upload(b"filename*=utf-8''a%00b.json", b'{"data": 1}')
    r = await client_primary.post(
        "/upload_json", headers={**headers, "x-api-key": secret}, content=body
    )
    assert r.status_code == 400, r.text
    assert "file name" in r.text.lower()


# --- Inputs that used to reach Postgres and come back as a 500 ---


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"v": 1e999}', "too large"),
        (b'{"v": -1e999}', "too large"),
        (b'{"v": "a\\u0000b"}', "NUL"),
        (b'{"a\\u0000b": 1}', "NUL"),
        (b'[[{"deep": ["\\u0000"]}]]', "NUL"),
        (b'{"v": "\\ud800"}', "surrogate"),
        (b"[" * 100_000 + b"]" * 100_000, "nested too deeply"),
        (b'{"v": ' + b"9" * 5000 + b"}", "JSON parse error"),
    ],
    ids=["1e999", "-1e999", "nul-value", "nul-key", "nul-nested", "surrogate", "deep", "long-int"],
)
async def test_unstorable_json_returns_400_not_500(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    pool: asyncpg.Pool,
    body: bytes,
    expected: str,
) -> None:
    _, secret = seeded_key
    r = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret}, files=_multipart(body)
    )
    assert r.status_code == 400, r.text
    assert r.headers["content-type"].startswith("text/plain")
    assert expected.lower() in r.text.lower()
    assert await pool.fetchval("SELECT count(*) FROM hrf_submissions") == 0


async def test_escapes_that_only_look_unstorable_are_stored(
    client_primary: AsyncClient, seeded_key: tuple[str, str], pool: asyncpg.Pool
) -> None:
    """A literal backslash-u-0000 and a properly paired surrogate are ordinary text."""
    _, secret = seeded_key
    body = b'{"literal": "\\\\u0000", "emoji": "\\ud83d\\ude00"}'
    r = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret}, files=_multipart(body)
    )
    assert r.status_code == 200, r.text
    content = await pool.fetchval(
        "SELECT content FROM hrf_submissions WHERE id = $1", r.json()["id"]
    )
    assert content == {"literal": "\\u0000", "emoji": "\U0001f600"}


async def test_envelope_fields_of_the_wrong_type_do_not_cost_the_upload(
    client_primary: AsyncClient, seeded_key: tuple[str, str], pool: asyncpg.Pool
) -> None:
    """A frontend bug in the envelope must not lose the researcher's data."""
    _, secret = seeded_key
    envelope = {"email": 123, "study": ["a"], "doi": {"x": 1}, "stored_filename": 7}
    payload = {"_hrf_submission": envelope, "data": [1]}
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(json.dumps(payload).encode(), filename="fallback.json"),
    )
    assert r.status_code == 200, r.text
    assert r.json()["stored_filename"] == "fallback.json"
    row = await pool.fetchrow("SELECT * FROM hrf_submissions WHERE id = $1", r.json()["id"])
    assert row is not None
    assert (row["submitter_email"], row["study"], row["doi"]) == (None, None, None)
    assert row["content"]["_hrf_submission"] == envelope


async def test_overlong_envelope_fields_are_left_out_of_their_columns(
    client_primary: AsyncClient, seeded_key: tuple[str, str], pool: asyncpg.Pool
) -> None:
    """Postgres cannot index a value this long; the insert used to fail."""
    _, secret = seeded_key
    import secrets as _secrets

    long_text = _secrets.token_hex(4000)  # random, so it does not compress under the limit
    payload = {"_hrf_submission": {"study": long_text, "email": long_text, "doi": "10.1/ok"}}
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(json.dumps(payload).encode()),
    )
    assert r.status_code == 200, r.text
    row = await pool.fetchrow("SELECT * FROM hrf_submissions WHERE id = $1", r.json()["id"])
    assert row is not None
    assert (row["submitter_email"], row["study"], row["doi"]) == (None, None, "10.1/ok")
    assert row["content"]["_hrf_submission"]["study"] == long_text


async def test_overlong_stored_filename_returns_400(
    client_primary: AsyncClient, seeded_key: tuple[str, str]
) -> None:
    _, secret = seeded_key
    payload = {"_hrf_submission": {"stored_filename": "n" * 256 + ".json"}}
    r = await client_primary.post(
        "/upload_json",
        headers={"x-api-key": secret},
        files=_multipart(json.dumps(payload).encode()),
    )
    assert r.status_code == 400
    assert "stored_filename is too long" in r.text


@pytest.mark.integration
async def test_upload_is_refused_with_503_when_no_database_connection_comes_free(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A burst larger than the pool must be told to retry, not left to hang."""
    from hrserv import db

    _, secret = seeded_key
    held = [await pool.acquire() for _ in range(pool.get_max_size())]
    try:
        # Bounded by the real limit: two waits must fit well inside the frontend's 10 s.
        assert 2 * db.ACQUIRE_TIMEOUT_SECONDS <= 5
        async with asyncio.timeout(db.ACQUIRE_TIMEOUT_SECONDS + 2):
            refused = await client_primary.post(
                "/upload_json", headers={"x-api-key": secret}, files=_multipart(b'{"a": 1}')
            )
    finally:
        for conn in held:
            await pool.release(conn)

    assert refused.status_code == 503
    assert refused.headers["content-type"].startswith("text/plain")
    assert refused.text == "Server is busy. Please try again in a minute."

    accepted = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret}, files=_multipart(b'{"a": 1}')
    )
    assert accepted.status_code == 200, accepted.text
    assert await pool.fetchval("SELECT count(*) FROM hrf_submissions") == 1


@pytest.mark.integration
async def test_upload_is_refused_with_503_when_the_pool_fills_between_key_check_and_insert(
    client_primary: AsyncClient,
    seeded_key: tuple[str, str],
    pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hrserv import db
    from hrserv.routes import ingest

    _, secret = seeded_key

    async def busy(*_args: object, **_kwargs: object) -> int:
        raise db.DatabaseBusyError

    monkeypatch.setattr(ingest, "insert_submission", busy)
    refused = await client_primary.post(
        "/upload_json", headers={"x-api-key": secret}, files=_multipart(b'{"a": 1}')
    )
    assert refused.status_code == 503
    assert refused.text == "Server is busy. Please try again in a minute."
    assert await pool.fetchval("SELECT count(*) FROM hrf_submissions") == 0
