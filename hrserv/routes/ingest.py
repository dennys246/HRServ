"""POST /upload_json — accept an HRF JSON submission from the frontend.

Trust boundary for the entire HRFunc ecosystem. Three independent auth layers
have to pass:

1. Cloudflare Access service token  (validated at the edge; here the token
   Access signs for the request is verified too, as defense in depth).
2. App-level `x-api-key`, looked up in the api_keys table.
3. Body validation: size, JSON shape, `_hrf_submission` envelope.

The handler takes the raw request instead of declaring the file as a parameter,
because FastAPI would then receive and spool the whole body before any of this
code ran. Here nothing is kept from the caller until the key has been accepted,
and never more than the size limit allows is read.
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import logging
import math
import re
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from python_multipart.exceptions import FormParserError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from hrserv.access import AccessKeysUnavailableError, AccessTokenInvalidError, AccessVerifier
from hrserv.auth import authenticate
from hrserv.config import NodeRole
from hrserv.db import (
    DatabaseBusyError,
    SubmissionConflictError,
    SubmissionInsert,
    insert_submission,
)
from hrserv.models import HRFSubmissionMeta, IngestResponse

logger = logging.getLogger("hrserv.ingest")

router = APIRouter(tags=["ingest"])

INGEST_SCOPE = "ingest"

# MAX_UPLOAD_BYTES limits the JSON file. The request body is that file plus the
# multipart boundary and part headers, so the body is allowed this much more.
MULTIPART_OVERHEAD_BYTES = 64 * 1024

# stored_filename has a unique index and study, doi and submitter_email plain
# ones; Postgres cannot index a value over about 2,700 bytes. These limits keep
# every indexed value under that even at four bytes per character.
MAX_STORED_FILENAME_CHARS = 255
MAX_META_FIELD_CHARS = 512

BUSY_MESSAGE = "Server is busy. Please try again in a minute."

# The only JSON escapes that can decode to text Postgres refuses: NUL and
# surrogates. Payloads without them skip the walk in _unstorable_text.
_SUSPECT_ESCAPE = re.compile(r"\\u(?:0000|[dD][89a-fA-F])")


def _client_error(status_code: int, message: str, *, close: bool = False) -> PlainTextResponse:
    """Return a plain-text error safe to surface via the frontend's flash().

    `close` ends the connection after the response. It is for a refusal sent while
    the caller may still be uploading: otherwise the server would go on receiving
    the rest of a body it has already turned down.
    """
    headers = {"Connection": "close"} if close else None
    return PlainTextResponse(content=message, status_code=status_code, headers=headers)


@router.post("/upload_json", response_model=None)
async def upload_json(request: Request) -> PlainTextResponse | IngestResponse:
    settings = request.app.state.settings
    pool = request.app.state.pool
    headers = request.headers
    cf_connecting_ip = headers.get("CF-Connecting-IP")
    max_bytes: int = settings.max_upload_bytes
    body_limit = max_bytes + MULTIPART_OVERHEAD_BYTES

    # Step 1: replicas refuse writes loudly so misrouted traffic surfaces fast.
    if settings.node_role != NodeRole.PRIMARY:
        return await _refuse_unread(request, body_limit, 503, "Node is not the write primary")

    # Defense in depth: Cloudflare Access signs a token for every request it lets
    # through. A request without a valid one did not come through this team's
    # Access application, whatever headers it carries. Off in local dev only.
    verifier: AccessVerifier | None = request.app.state.access_verifier
    if verifier is not None:
        token = headers.get("Cf-Access-Jwt-Assertion")
        if not token:
            logger.warning(
                "Rejecting upload: no Cloudflare Access token (CF-Connecting-IP=%r)",
                cf_connecting_ip,
            )
            return await _refuse_unread(
                request, body_limit, 401, "Cloudflare Access headers missing"
            )
        try:
            await verifier.verify(token)
        except AccessTokenInvalidError as reason:
            logger.warning(
                "Rejecting upload: Cloudflare Access token refused: %s (CF-Connecting-IP=%r)",
                reason,
                cf_connecting_ip,
            )
            return await _refuse_unread(
                request, body_limit, 401, "Cloudflare Access token is not valid"
            )
        except AccessKeysUnavailableError:
            logger.error("Rejecting upload: no Cloudflare Access keys to verify the token with")
            return await _refuse_unread(
                request,
                body_limit,
                503,
                "Cannot verify Cloudflare Access right now. Please try again in a minute.",
            )

    # Step 2: app-level API key, before any of the body is kept.
    x_api_key = headers.get("x-api-key")
    if not x_api_key:
        return await _refuse_unread(request, body_limit, 401, "Missing x-api-key header")
    try:
        matched = await authenticate(pool, x_api_key, required_scope=INGEST_SCOPE)
    except DatabaseBusyError:
        logger.warning(
            "Refused upload: no database connection in time to check the API key "
            "(pool full, or Postgres not answering)"
        )
        return await _refuse_unread(request, body_limit, 503, BUSY_MESSAGE)
    if matched is None:
        return await _refuse_unread(request, body_limit, 401, "Invalid API key")

    # Step 3: size. Content-Length turns away an honest oversize upload without
    # reading it; the capped read holds for a body that has no Content-Length
    # or lies about it.
    too_large = f"Payload too large (limit {max_bytes} bytes)"
    declared = headers.get("Content-Length")
    if declared is not None and not (declared.isascii() and declared.isdigit()):
        return _client_error(400, "Malformed request: invalid Content-Length", close=True)
    if _declares_more_than(request, body_limit):
        return _client_error(413, too_large, close=True)
    try:
        body = await _read_body(request, body_limit)
    except ClientDisconnect:
        return _client_error(400, "Upload was interrupted", close=True)
    if body is None:
        return _client_error(413, too_large, close=True)

    upload = await _parse_upload(request, body)
    if isinstance(upload, str):
        return _client_error(400, f"Malformed request: {upload}")
    multipart_filename, raw = upload
    if len(raw) > max_bytes:
        return _client_error(413, too_large)

    # Step 4: JSON parse.
    try:
        payload_text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _client_error(400, "Body is not valid UTF-8")

    try:
        content: Any = json.loads(
            payload_text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except json.JSONDecodeError as e:
        return _client_error(400, f"JSON parse error: {e.msg}")
    except ValueError as e:
        # Raised by the two hooks above, and by Python for absurdly long integers.
        return _client_error(400, f"JSON parse error: {e}")
    except RecursionError:
        return _client_error(400, "JSON parse error: nested too deeply")

    # Step 5: structural shape, and text Postgres cannot store.
    if not isinstance(content, (dict, list)):
        return _client_error(400, "JSON root must be an object or array")
    if _SUSPECT_ESCAPE.search(payload_text):
        problem = _unstorable_text(content)
        if problem:
            return _client_error(400, f"JSON contains {problem}, which cannot be stored")

    # Step 6: extract _hrf_submission envelope from top-level if dict.
    meta = _extract_meta(content)

    # We need a stored_filename for the unique constraint. Prefer the one the
    # frontend supplied in `_hrf_submission`; fall back to the multipart filename.
    stored_filename = meta.stored_filename or multipart_filename
    if not stored_filename:
        return _client_error(400, "No stored_filename in _hrf_submission or multipart")
    if len(stored_filename) > MAX_STORED_FILENAME_CHARS:
        return _client_error(
            400, f"stored_filename is too long (limit {MAX_STORED_FILENAME_CHARS} characters)"
        )
    if _text_problem(stored_filename):
        return _client_error(400, "File name contains characters that cannot be stored")

    # Step 7: hash + client IP.
    content_sha256 = hashlib.sha256(raw).hexdigest()
    client_ip = _validate_client_ip(
        cf_connecting_ip or (request.client.host if request.client else None)
    )

    # Step 8: insert. The same bytes under the same name are a retry; other bytes are refused.
    submission = SubmissionInsert(
        stored_filename=stored_filename,
        original_filename=meta.original_filename
        or _usable_meta_text("multipart filename", multipart_filename),
        submitter_email=meta.email,
        study=meta.study,
        doi=meta.doi,
        api_key_id=matched.id,
        client_ip=client_ip,
        size_bytes=len(raw),
        content_sha256=content_sha256,
        content=content,
    )
    try:
        submission_id = await insert_submission(pool, submission)
    except SubmissionConflictError as conflict:
        logger.warning(
            "Refused upload: stored_filename=%r is already submission id=%d with other content "
            "(api_key=%s)",
            stored_filename,
            conflict.existing_id,
            matched.id,
        )
        return _client_error(
            409, "A different upload is already stored under this file name. Please submit again."
        )
    except DatabaseBusyError:
        logger.warning(
            "Refused upload: no database connection in time to store %r (api_key=%s; "
            "pool full, or Postgres not answering)",
            stored_filename,
            matched.id,
        )
        return _client_error(503, BUSY_MESSAGE)

    logger.info(
        "Ingested submission id=%d stored_filename=%r api_key=%s size=%d",
        submission_id,
        stored_filename,
        matched.id,
        len(raw),
    )

    # Step 9: response.
    return IngestResponse(id=submission_id, stored_filename=stored_filename)


def _declares_more_than(request: Request, limit: int) -> bool:
    declared = request.headers.get("Content-Length", "")
    return declared.isascii() and declared.isdigit() and int(declared) > limit


async def _read_body(request: Request, limit: int, *, keep: bool = True) -> bytes | None:
    """Read the request body, or return None as soon as it exceeds `limit` bytes.

    With `keep=False` the bytes are counted and dropped, and the result is empty.
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        if keep:
            chunks.append(chunk)
    return b"".join(chunks)


async def _refuse_unread(
    request: Request, limit: int, status_code: int, message: str
) -> PlainTextResponse:
    """Refuse a request whose body has not been read yet.

    The body is received and thrown away first, up to `limit`. Answering while the
    frontend is still sending can reach it as a proxy error in place of this
    message, and an upload of legal size costs nothing to discard. A body past the
    limit is not waited for: the connection is closed instead.
    """
    finished = False
    if not _declares_more_than(request, limit):
        with contextlib.suppress(ClientDisconnect):
            finished = await _read_body(request, limit, keep=False) is not None
    return _client_error(status_code, message, close=not finished)


async def _parse_upload(request: Request, body: bytes) -> tuple[str | None, bytes] | str:
    """Pull the `jsonFile` part out of an already-read multipart body.

    Returns (filename, file bytes), or a plain reason why there is no such file.
    """
    if not request.headers.get("Content-Type", "").lower().startswith("multipart/form-data"):
        return "jsonFile must be a multipart file upload"

    async def replay() -> AsyncGenerator[bytes, None]:
        yield body

    parser = MultiPartParser(request.headers, replay(), max_files=1, max_fields=16)
    try:
        form = await parser.parse()
        upload = form.get("jsonFile")
        if not isinstance(upload, UploadFile):
            return "jsonFile must be a multipart file upload"
        return upload.filename, await upload.read()
    except MultiPartException as exc:
        return exc.message
    except FormParserError:
        # The parser's own errors quote offsets and bytes; not worth showing a user.
        return "body is not valid multipart/form-data"
    finally:
        # Every part file the parser opened, including one whose part never ended:
        # Starlette closes those only for its own exception, and a form only its items.
        for file in getattr(parser, "_files_to_close_on_error", []):
            file.close()


def _reject_json_constant(token: str) -> Any:
    """Used as `parse_constant` for json.loads — rejects NaN/Infinity literals.

    The bare `json.loads` accepts the non-standard tokens `NaN`, `Infinity`,
    `-Infinity` by default. Postgres JSONB does not. Rejecting at parse-time
    keeps the failure mode visible at the application boundary (clean 400)
    rather than letting it surface as a DB-layer 500 mid-insert.
    """
    raise ValueError(f"non-standard JSON token {token!r} is not allowed")


def _validate_client_ip(value: str | None) -> str | None:
    """Return value only if it parses as an IPv4/IPv6 address; else None.

    Postgres's INET type rejects anything non-parseable with a server-side error.
    If we passed a garbled CF-Connecting-IP straight through, the insert would
    raise asyncpg.InvalidTextRepresentationError mid-request and FastAPI's
    default 500 JSON would leak through to the frontend's flash(). Dropping the
    value silently is the safest behavior — `client_ip` is best-effort audit
    data, not a security control.
    """
    if not value:
        return None
    try:
        ipaddress.ip_address(value)
    except ValueError:
        logger.warning("Dropping malformed client IP %r", value)
        return None
    return value


def _parse_finite_float(token: str) -> float:
    """Used as `parse_float` for json.loads — rejects numbers too large for a float.

    `1e999` is valid JSON, but Python reads it as infinity and would write it
    back as the `Infinity` token that _reject_json_constant exists to keep out.
    """
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"number {token[:24]!r} is too large")
    return value


def _text_problem(text: str) -> str | None:
    """Say why Postgres would refuse this string, or None if it would not."""
    if "\x00" in text:
        return "a NUL character (\\u0000)"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "an unpaired Unicode surrogate"
    return None


def _unstorable_text(content: Any) -> str | None:
    """Find the first key or string anywhere in `content` that Postgres would refuse.

    Iterative, so it cannot hit the recursion limit on input the parser accepted.
    """
    stack: list[Any] = [content]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            problem = _text_problem(node)
            if problem:
                return problem
        elif isinstance(node, dict):
            for key, value in node.items():
                problem = _text_problem(key)
                if problem:
                    return problem
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _usable_meta_text(name: str, value: object) -> str | None:
    """Return `value` if it can go in its own column, else None with a warning.

    The frontend is the only caller, so an envelope field of the wrong type or
    an absurd length is a bug there. It should not cost the researcher their
    upload: the column stays NULL and the full envelope is still in `content`.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        logger.warning("Ignoring %s: expected text, got %s", name, type(value).__name__)
        return None
    if len(value) > MAX_META_FIELD_CHARS:
        logger.warning("Ignoring %s: %d characters is too long", name, len(value))
        return None
    if _text_problem(value):
        # Envelope text was checked with the rest of the JSON; this is for the multipart filename.
        logger.warning("Ignoring %s: it holds characters that cannot be stored", name)
        return None
    return value


def _extract_meta(content: Any) -> HRFSubmissionMeta:
    """Pull the `_hrf_submission` envelope from a top-level dict, if present.

    Missing envelope is warn-logged but not an error — the frontend is the only
    expected caller and the rest of the payload is still preserved in `content`.
    Returns an empty meta on missing or non-dict roots so downstream code can
    treat the result uniformly.
    """
    if not isinstance(content, dict):
        return HRFSubmissionMeta()

    envelope = content.get("_hrf_submission")
    if envelope is None:
        logger.warning("Submission missing _hrf_submission envelope")
        return HRFSubmissionMeta()

    if not isinstance(envelope, dict):
        logger.warning(
            "Submission _hrf_submission has unexpected type %s; ignoring", type(envelope).__name__
        )
        return HRFSubmissionMeta()

    stored_filename = envelope.get("stored_filename")
    return HRFSubmissionMeta(
        email=_usable_meta_text("_hrf_submission.email", envelope.get("email")),
        study=_usable_meta_text("_hrf_submission.study", envelope.get("study")),
        doi=_usable_meta_text("_hrf_submission.doi", envelope.get("doi")),
        original_filename=_usable_meta_text(
            "_hrf_submission.original_filename", envelope.get("original_filename")
        ),
        # Its length is checked by the handler, which refuses the upload instead.
        stored_filename=stored_filename if isinstance(stored_filename, str) else None,
    )
