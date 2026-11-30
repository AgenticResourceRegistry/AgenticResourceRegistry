# SPDX-FileCopyrightText: 2026 Hari Srinivasan <harisrini21@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""MCP endpoint serving registry skills (Skills extension, SEP-2640) over Streamable HTTP.

``POST /api/v1/mcp-skills`` takes one JSON-RPC message per request. Authentication,
visibility and approval rules are the registry's own: a caller sees exactly the
approved skills they could open in the registry. See ``services/skills_mcp.py``.
"""

import json
import math
import os
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

import services.dynamic_settings as ds
from api.deps import get_db, get_registry_user
from api.ratelimit import limiter
from middleware import get_cors_allowed_origins
from models.user import User
from services.skills_mcp import INVALID_REQUEST, PARSE_ERROR, RpcError, handle_message

router = APIRouter(prefix="/api/v1/mcp-skills", tags=["mcp-skills"])

# One request per file by protocol design, and a skill may have up to 512 files, so this is per user (per IP for guests).
MCP_RATE_LIMIT = "600/minute"
MAX_BODY_BYTES = 256 * 1024
_NO_STORE = {"Cache-Control": "private, no-store"}


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _normalized_origin(value: str) -> tuple[str, str, int] | None:
    """(scheme, host, effective port), or None for an opaque or malformed origin such as ``null``."""
    try:
        parsed = urlsplit(value)
        scheme, host, explicit_port = parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return None
    if scheme not in ("http", "https") or not host:
        return None
    return scheme, host, explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)


def _explicit_cors_origins() -> list[str]:
    """CORS_ALLOWED_ORIGINS as the operator set it. The built-in default (a loopback dev origin) is not an
    operator decision, so on a public deployment it must not count; local deployments accept loopback anyway."""
    return get_cors_allowed_origins() if os.environ.get("CORS_ALLOWED_ORIGINS", "").strip() else []


async def _origin_allowed(request: Request) -> bool:
    """DNS-rebinding guard (transport spec): a present Origin must be a configured one.

    Trust is never derived from the client-controlled Host header: it is the origin of
    ``deployment.public_url`` or an entry of ``CORS_ALLOWED_ORIGINS`` (plus loopback origins when the
    deployment itself is local). Comparison is on scheme,
    host and effective port, so ``https://host:443`` and ``https://host`` are the same origin.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return True  # not a browser; native MCP clients send no Origin
    requested = _normalized_origin(origin)
    if requested is None:
        return False
    if requested in {_normalized_origin(value) for value in _explicit_cors_origins()}:
        return True
    try:
        public_url = await ds.get("deployment.public_url")
    except Exception:
        return False  # settings unavailable: fail closed
    configured = _normalized_origin(str(public_url)) if public_url else None
    if configured is not None and requested == configured:
        return True
    # A deployment that is itself local (no public URL, or a loopback one) also accepts loopback origins,
    # as the transport guidance for local servers expects. A public deployment never does.
    local_deployment = not public_url or (configured is not None and configured[1] in _LOOPBACK_HOSTS)
    return local_deployment and requested[0] == "http" and requested[1] in _LOOPBACK_HOSTS


def _reject_float(text: str) -> float:
    """Exponent forms such as 1e999 reach parse_float, not parse_constant, and decode to infinity."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite number")
    return value


def _reject_constant(_value: str):
    """json.loads otherwise accepts NaN and Infinity, which JSON responses cannot serialize."""
    raise ValueError("Non-JSON numeric constant")


def _rpc_error(status: int, error: RpcError) -> JSONResponse:
    return JSONResponse(status_code=status, content=error.body(None), headers=_NO_STORE)


async def _require_allowed_origin(request: Request) -> None:
    """Runs before authentication, so a disallowed Origin is a 403 even for an unauthenticated request."""
    if not await _origin_allowed(request):
        raise HTTPException(status_code=403, detail="Origin not allowed")


@router.post("")
@limiter.limit(MCP_RATE_LIMIT)
async def mcp_skills(
    request: Request,
    _origin: None = Depends(_require_allowed_origin),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_registry_user),
) -> Response:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _rpc_error(413, RpcError(INVALID_REQUEST, "Request too large"))
    # Count bytes as they arrive: request.body() would buffer an unbounded chunked upload first.
    received = bytearray()
    async for chunk in request.stream():
        received.extend(chunk)
        if len(received) > MAX_BODY_BYTES:
            return _rpc_error(413, RpcError(INVALID_REQUEST, "Request too large"))
    try:
        message = json.loads(received, parse_constant=_reject_constant, parse_float=_reject_float)
        # An escaped lone surrogate decodes fine but cannot be encoded in the response (for example as an id).
        json.dumps(message, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):  # ValueError includes UnicodeEncodeError; RecursionError, absurd nesting
        return _rpc_error(400, RpcError(PARSE_ERROR, "Parse error"))

    status, body = await handle_message(
        message,
        db=db,
        user=current_user,
        protocol_header=request.headers.get("mcp-protocol-version"),
        method_header=request.headers.get("mcp-method"),
        name_header=request.headers.get("mcp-name"),
    )
    if body is None:
        return Response(status_code=status, headers=_NO_STORE)
    return JSONResponse(status_code=status, content=body, headers=_NO_STORE)


@router.api_route("", methods=["GET", "DELETE"], include_in_schema=False)
async def mcp_skills_unsupported_method(_origin: None = Depends(_require_allowed_origin)) -> Response:
    """Streamable HTTP 2026-07-28 has no GET stream or sessions; older clients get a clear 405."""
    return Response(status_code=405, headers={"Allow": "POST", **_NO_STORE})
