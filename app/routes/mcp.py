"""The MCP endpoint, /mcp: a program signs in with an access token and calls the tools in
app/mcp: reading, and the changes the person allowed when they approved the app. Every
community answers at its own address, so a token made in one community only works at
that community's /mcp.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.mcp import protocol
from app.models import User
from app.routes import cases
from app.security.auth import require_token_user
from app.web import kick_outbox

router = APIRouter()

MAX_BODY = 64 * 1024


def _foreign_origin(request: Request) -> bool:
    """A browser page on another site calling in (the DNS-rebinding attack the spec warns
    of). Programs send no Origin; a browser on this site sends this host."""
    origin = request.headers.get("origin")
    if not origin:
        return False
    return urlsplit(origin).netloc.lower() != (request.headers.get("host") or "").lower()


async def _body(request: Request) -> bytes:
    return await request.body()


@router.post("/mcp")
def mcp(
    request: Request,
    background: BackgroundTasks,
    raw: bytes = Depends(_body),
    db: Session = Depends(get_db),
):
    if _foreign_origin(request):
        return JSONResponse({"error": "Requests from other sites aren't accepted."}, 403)
    version = request.headers.get("mcp-protocol-version")
    if version and version not in protocol.VERSIONS:
        return JSONResponse({"error": f"Unsupported MCP-Protocol-Version {version}."}, 400)
    user: User = require_token_user(request, db)
    if len(raw) > MAX_BODY:
        return JSONResponse({"error": "That request is too large."}, 413)
    reply = protocol.handle(
        raw,
        db,
        cases.actor(request, user),
        server_name=f"{get_settings().hoa_name} portal",
        scopes=request.state.token_scopes,
    )
    if reply.changed:
        kick_outbox(background)  # send what the change queued, as the website does
    if reply.body is None:
        return Response(status_code=reply.status)
    return JSONResponse(reply.body, reply.status)


@router.api_route("/mcp", methods=["GET", "DELETE"])
def no_stream():
    # Stateless: no server-sent event stream to open and no session to end.
    return Response(status_code=405, headers={"Allow": "POST"})
