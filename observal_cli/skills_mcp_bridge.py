# SPDX-FileCopyrightText: 2026 Hari Srinivasan <harisrini21@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""stdio bridge to the registry's MCP Skills endpoint (``POST /api/v1/mcp-skills``).

    observal-skills-mcp            (or: observal registry skill mcp)

Register this as a stdio MCP server and a client that supports the MCP Skills extension discovers the registry
skills you may use. The bridge sends each request with your CLI login, through the same authenticated HTTP helper
every other ``observal`` command uses (which refreshes an expired access token once and retries), so the client never
holds a token. It forwards newline-delimited JSON-RPC unchanged and adds only the HTTP headers the Streamable HTTP
binding requires.

Requests are answered one at a time, in order. The bridge does not read ahead while a request is in flight, so a
``notifications/cancelled`` is read after the request it names has already been answered; it is dropped. That is
within the protocol (a server may ignore a cancellation for a request that has completed, and a client ignores a late
reply), and the HTTP transport could not abort the registry's work anyway.

Stdout carries protocol messages only; diagnostics go to stderr.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import sys
from typing import TYPE_CHECKING, Any

import httpx

from observal_cli import client, config

if TYPE_CHECKING:
    from collections.abc import Callable

ENDPOINT = "/api/v1/mcp-skills"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
_PLAIN_HEADER = re.compile(r"^[\x21-\x7e]([\x20-\x7e]*[\x21-\x7e])?$")
INTERNAL_ERROR = -32603
_MAX_FRAME_BYTES = 4 * 1024 * 1024  # one stdio frame; valid input is far below the server's 256 KiB request limit
_TOO_LARGE = object()


def _name_header(value: str) -> str:
    """Mcp-Name value; anything not safely plain ASCII (or shaped like the sentinel) is base64 encoded."""
    if _PLAIN_HEADER.fullmatch(value) and not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    return "=?base64?" + base64.b64encode(value.encode()).decode("ascii") + "?="


def request_headers(message: dict) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    version = meta.get(META_VERSION) if isinstance(meta, dict) else None
    if isinstance(version, str) and isinstance(message.get("method"), str):
        headers["MCP-Protocol-Version"] = version
        headers["Mcp-Method"] = message["method"]
        if message["method"] == "resources/read" and isinstance(params.get("uri"), str):
            headers["Mcp-Name"] = _name_header(params["uri"])
    return headers


def _error(request_id: Any, message: str, code: int = INTERNAL_ERROR) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _reject_constant(_value: str):
    """json.loads otherwise accepts NaN and Infinity, which are not JSON."""
    raise ValueError("Non-JSON numeric constant")


def _reject_float(text: str) -> float:
    """Exponent forms such as 1e999 decode to infinity without reaching parse_constant."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite number")
    return value


def _is_valid_jsonrpc_reply(body: dict) -> bool:
    """JSON-RPC: exactly one of ``result`` and ``error``, and an error is an object with an integer code and a message."""
    if ("result" in body) == ("error" in body):
        return False
    if "error" in body:
        error = body["error"]
        return (
            isinstance(error, dict)
            and isinstance(error.get("code"), int)
            and not isinstance(error["code"], bool)
            and isinstance(error.get("message"), str)
        )
    return True


def _frames(source: Any):
    """Frames from the stream, reading at most ``_MAX_FRAME_BYTES`` of any one before it is decoded or parsed.

    An oversized frame is drained through its newline and reported as ``_TOO_LARGE`` instead of being buffered. The
    limit is on the payload: the newline that ends a frame is not counted, so a frame of exactly the limit is valid.
    """
    while True:
        line = source.readline(_MAX_FRAME_BYTES + 1)
        if not line:
            return
        newline = b"\n" if isinstance(line, bytes) else "\n"
        if len(line) > _MAX_FRAME_BYTES and not line.endswith(newline):
            while True:  # drain the rest of the oversized frame in bounded pieces
                rest = source.readline(_MAX_FRAME_BYTES)
                if not rest or rest.endswith(newline):
                    break
            yield _TOO_LARGE
            continue
        yield line


def _valid_request_id(request_id: Any) -> bool:
    """The ids the registry accepts: strings and integers. Null, booleans and fractions are refused by it with a
    null-id error, which this bridge must not relabel as the client's id."""
    return isinstance(request_id, (str, int)) and not isinstance(request_id, bool)


def _is_cancellation(message: Any) -> bool:
    return isinstance(message, dict) and "id" not in message and message.get("method") == "notifications/cancelled"


class Bridge:
    def __init__(self, out: Any, send: Callable[..., httpx.Response] | None = None) -> None:
        self.out = out
        self._send = send  # the authenticated HTTP helper; resolved on use so a test can replace it

    def write(self, message: dict) -> None:
        self.out.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.out.flush()

    def serve(self, source: Any) -> None:
        """Answer newline-delimited frames until the stream ends or the client goes away.

        A bad frame (oversized, not UTF-8, not JSON, not finite numbers) gets one parse error and the session
        continues. Bytes are decoded one frame at a time for that reason.
        """
        try:
            for line in _frames(source):
                reply = self._handle(line)
                if reply is not None:
                    self.write(reply)
        except OSError:
            pass  # the client closed the pipe: nothing is left to serve
        except Exception as exc:  # a failing input stream ends the session, never crashes the process
            print(f"observal skills bridge: input stream failed ({type(exc).__name__})", file=sys.stderr)

    def _handle(self, line: Any) -> dict | None:
        if line is _TOO_LARGE:
            return _error(None, "Request too large", -32600)
        try:
            if isinstance(line, bytes):
                line = line.decode("utf-8")
            line = line.strip()
            if not line:
                return None
            message = json.loads(line, parse_constant=_reject_constant, parse_float=_reject_float)
            # An escaped lone surrogate decodes but cannot be written back as UTF-8 (for example in an id).
            json.dumps(message, ensure_ascii=False).encode("utf-8")
        except (ValueError, RecursionError):  # ValueError covers bad UTF-8; RecursionError, absurd nesting
            return _error(None, "Parse error", -32700)
        if _is_cancellation(message):
            return None  # nothing to cancel: the request it names has already been answered (see the module note)
        try:
            return self.forward(message)
        except Exception as exc:  # never leave a client waiting for a reply that cannot arrive
            print(f"observal skills bridge: {type(exc).__name__}", file=sys.stderr)
            return _error(message.get("id") if isinstance(message, dict) else None, "The bridge failed.")

    def forward(self, message: Any) -> dict | None:
        """Send one message to the registry and return the JSON-RPC reply to give the client (None for a notification)."""
        if not isinstance(message, dict):
            return _error(None, "Invalid request", -32600)
        if "id" in message and not _valid_request_id(message["id"]):
            return _error(None, "Invalid request: the id must be a string or an integer", -32600)
        request_id = message.get("id")
        wants_reply = "id" in message

        def failure(text: str) -> dict | None:
            return _error(request_id, text) if wants_reply else None

        try:
            cfg = config.load()
            server = str(cfg.get("server_url") or "").rstrip("/")
            if not server:
                return failure("No Observal server is configured. Run `observal auth login`.")
            headers = {**request_headers(message), "X-Observal-CLI-Version": client._get_cli_version()}
            if token := cfg.get("access_token"):
                headers["Authorization"] = f"Bearer {token}"
            send = self._send or client._request_with_retry
            try:
                # Refreshes an expired token once and retries; raises for 4xx/5xx, whose body can still be a reply.
                response = send("post", f"{server}{ENDPOINT}", headers, json=message)
            except httpx.HTTPStatusError as error:
                response = error.response
        except httpx.HTTPError as exc:
            print(f"observal skills bridge: {type(exc).__name__}", file=sys.stderr)
            return failure("Could not reach the Observal server.")
        except (Exception, SystemExit) as exc:  # unreadable or malformed config must not end the session
            print(f"observal skills bridge: {type(exc).__name__}", file=sys.stderr)
            return failure("The Observal CLI configuration could not be read. Run `observal doctor`.")
        if not wants_reply:
            return None  # a notification's acknowledgement (HTTP 202) needs no reply
        return self._reply(response, request_id)

    @staticmethod
    def _reply(response: httpx.Response, request_id: Any) -> dict:
        try:
            body = response.json()
        except (ValueError, RecursionError):  # RecursionError: pathologically nested reply
            body = None
        if isinstance(body, dict) and body.get("jsonrpc") == "2.0":
            if "error" in body and body.get("id") is None:
                # e.g. rejected before the server read the id: keep the reply matchable
                body = {**body, "id": request_id}
            if "result" in body and not response.is_success:
                # A failed HTTP request is not a success, whatever an intermediary put in its body.
                return _error(request_id, f"The Observal server answered HTTP {response.status_code}.")
            if not _is_valid_jsonrpc_reply(body):
                return _error(request_id, "The Observal server sent an invalid reply.")
            reply_id = body.get("id")
            if type(reply_id) is not type(request_id) or reply_id != request_id:
                return _error(request_id, "The Observal server answered a different request.")
            try:
                # must be writable to the strict UTF-8 stream, and valid JSON (no Infinity or NaN)
                json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (ValueError, RecursionError):
                return _error(request_id, "The Observal server sent a reply that cannot be delivered.")
            return body  # results and protocol errors (including 4xx with a JSON-RPC body) pass through
        if isinstance(body, dict) and "cli_version" in body and isinstance(body.get("detail"), str):
            # The server's CLI/server version gate: its message says how to update, so pass it on.
            detail = body["detail"][:500]
            try:
                detail.encode("utf-8")  # an escaped lone surrogate would break the strict stdout writer
            except UnicodeEncodeError:
                detail = (
                    "This Observal CLI version cannot connect to the server. Update it with `observal self upgrade`."
                )
            return _error(request_id, detail)
        if response.status_code == 429:
            return _error(request_id, "The Observal server is rate limiting requests. Retry shortly.")
        if response.status_code in (401, 403):
            return _error(
                request_id,
                "Not signed in to Observal, or access was refused. Run `observal auth login`. "
                "(An OBSERVAL_ACCESS_TOKEN, OBSERVAL_API_KEY or OBSERVAL_TOKEN variable overrides the saved login.)",
            )
        return _error(request_id, f"The Observal server answered HTTP {response.status_code}.")


def _discard_stdout(stream: Any) -> None:
    """The client closed its end with output still buffered: send what remains to devnull, so that finalizing the
    stream at exit does not print a traceback about a pipe nobody is reading."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, stream.fileno())
        finally:
            os.close(devnull)
    except (OSError, ValueError, AttributeError):
        pass


def entrypoint() -> int:
    """The ``observal-skills-mcp`` console script.

    Started this way no CLI callback has configured logging, and loguru's default sink would write a debug line
    for every request to stderr, which a client shows to its user. ``observal registry skill mcp`` keeps whatever
    sinks the root callback set up (so ``observal --debug`` still logs), and so calls ``main`` directly.
    """
    from observal_cli.optic import setup_optic

    setup_optic()
    return main()


def main() -> int:
    # The protocol is UTF-8 whatever the locale says, so wrap the raw byte streams explicitly.
    original_stdin, original_stdout = sys.stdin, sys.stdout  # keep them alive: closing one closes the buffer
    protocol_out = io.TextIOWrapper(original_stdout.buffer, encoding="utf-8", newline="\n", write_through=True)
    sys.stdout = sys.stderr  # stray prints must never reach the protocol stream
    try:
        Bridge(protocol_out).serve(original_stdin.buffer)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout = original_stdout  # the update banner writes to stderr explicitly, so this is safe
        try:
            # Detach rather than close: the wrapper shares the process's real stdout buffer.
            protocol_out.flush()
            protocol_out.detach()
        except OSError:
            _discard_stdout(original_stdout)  # the client already closed its end
    return 0
