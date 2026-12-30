"""Health check endpoint.

The frontend polls /healthz to auto-toggle its maintenance banner instead of
needing a code deploy, so this endpoint must stay cheap and dependency-free
beyond one DB check. It is public, so the check is shared: see `StandbyCache`.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hrserv.config import NodeRole
from hrserv.models import HealthResponse

logger = logging.getLogger("hrserv.health")

router = APIRouter(tags=["health"])


# Both GET and HEAD are accepted per RFC 7231 §4.3.2 — HEAD should be valid
# wherever GET is. Monitoring tools (UptimeRobot, BetterStack, Pingdom) default
# to HEAD for efficiency; without this, those probes get 405 even though the
# endpoint is healthy. Starlette automatically strips the response body for
# HEAD requests, so the handler implementation stays the same.
@router.api_route(
    "/healthz",
    methods=["GET", "HEAD"],
    response_model=HealthResponse,
)
async def healthz(request: Request) -> JSONResponse:
    """Return 200 if the database is reachable and matches NODE_ROLE, else 503.

    A mismatch means the node started with the wrong role or on the wrong data
    volume, and uploads to it fail either way. It is reported as a replica,
    because monitors and the upload page read "primary" as "accepts uploads".
    The answer may be a couple of seconds old.

    Returns the response directly (not via FastAPI response_model coercion) so
    we can send 503 with the same body shape on failure.
    """
    pool = request.app.state.pool
    settings = request.app.state.settings

    role = settings.node_role
    standby = await request.app.state.db_health.check(pool)
    mismatch = standby is not None and standby != (role == NodeRole.REPLICA)
    if mismatch:
        logger.error(
            "NODE_ROLE is %s but Postgres %s a standby; see docs/OPERATIONS.md",
            role,
            "is" if standby else "is not",
        )
        role = NodeRole.REPLICA
    healthy = standby is not None and not mismatch
    body = HealthResponse(
        status="ok" if healthy else "degraded",
        db=standby is not None,
        node_role=str(role),
    ).model_dump()
    return JSONResponse(status_code=200 if healthy else 503, content=body)
