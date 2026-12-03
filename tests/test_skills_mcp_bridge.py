# SPDX-FileCopyrightText: 2026 Hari Srinivasan <harisrini21@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""stdio bridge to the registry MCP Skills endpoint."""

from __future__ import annotations

import gc
import io
import json
import os
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import httpx
import pytest

from observal_cli import client, config, skills_mcp_bridge
from observal_cli.skills_mcp_bridge import Bridge, request_headers

ROOT = Path(__file__).resolve().parents[1]
META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def reply(status, body=None, *, content=None):
    """A response as the HTTP layer returns it, bound to a request so raise_for_status() works."""
    request = httpx.Request("POST", "https://obs.example/api/v1/mcp-skills")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    return (
        httpx.Response(status, json=body, request=request)
        if body is not None
        else httpx.Response(status, request=request)
    )


class FakeSend:
    """Stands in for ``client._request_with_retry``: returns the response, and raises for 4xx/5xx as it does."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, *, json=None, **_):
        self.calls.append((method, url, json, dict(headers)))
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        item.raise_for_status()
        return item


class Echo:
    """Answers every request with an empty result carrying the request's own id."""

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, *, json=None, **_):
        self.calls.append(json)
        return reply(200, {"jsonrpc": "2.0", "id": json.get("id"), "result": {}})


class FakePost:
    """Replaces ``httpx.post`` underneath the real ``client._request_with_retry`` and its token refresh."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs.get("json"), dict(kwargs.get("headers") or {})))
        return self.responses.pop(0)


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    state = {"server_url": "https://obs.example/", "access_token": "tok", "refresh_token": "r1"}
    monkeypatch.setattr(config, "load", lambda: dict(state))
    monkeypatch.setattr(config, "save", lambda data: state.update(data))
    monkeypatch.setattr(config, "get_timeout", lambda: 5)
    return state


def wire_frames(out):
    """Split on the wire delimiter only: splitlines() would also split at U+2028 inside a JSON string."""
    parts = out.getvalue().split("\n")
    assert parts[-1] == ""  # every frame is newline terminated
    return parts[:-1]


def serve(send, raw):
    out = io.StringIO()
    Bridge(out, send).serve(io.StringIO(raw) if isinstance(raw, str) else io.BytesIO(raw))
    return [json.loads(line) for line in wire_frames(out)]


def run(send, *messages):
    return serve(send, "".join(json.dumps(m) + "\n" for m in messages))


# -- headers ---------------------------------------------------------------------------------------------------------


def test_headers_mirror_the_body_for_modern_requests_only():
    modern = request_headers({"method": "resources/read", "params": {"uri": "skill://a/b/c/SKILL.md", "_meta": META}})
    assert modern["MCP-Protocol-Version"] == "2026-07-28"
    assert modern["Mcp-Method"] == "resources/read"
    assert modern["Mcp-Name"] == "skill://a/b/c/SKILL.md"
    legacy = request_headers({"method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
    assert "MCP-Protocol-Version" not in legacy and "Mcp-Method" not in legacy
    assert request_headers({"method": "ping"}).get("Mcp-Method") is None


def test_unsafe_or_sentinel_shaped_names_are_base64_encoded():
    for uri in ("skill://a/b/c/\u00e9.md", " padded ", "=?base64?x?=", "skill://a/b/c/x\n"):
        header = request_headers({"method": "resources/read", "params": {"uri": uri, "_meta": META}})["Mcp-Name"]
        assert header.startswith("=?base64?") and header.endswith("?=")


# -- forwarding and replies --------------------------------------------------------------------------------------------


def test_results_pass_through_with_auth_and_cli_version_headers():
    body = {"jsonrpc": "2.0", "id": 1, "result": {"skills": []}}
    send = FakeSend(reply(200, body))
    out = run(send, {"jsonrpc": "2.0", "id": 1, "method": "skills/list", "params": {"_meta": META}})
    assert out == [body]
    method, url, sent, headers = send.calls[0]
    assert (method, url) == ("post", "https://obs.example/api/v1/mcp-skills")
    assert sent["method"] == "skills/list"
    assert headers["Authorization"] == "Bearer tok" and headers["Mcp-Method"] == "skills/list"
    assert "X-Observal-CLI-Version" in headers


def test_notifications_get_no_reply_and_protocol_errors_pass_through():
    protocol_error = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32020, "message": "Header mismatch"}}
    send = FakeSend(reply(202), reply(400, protocol_error))
    out = run(
        send,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "skills/list", "params": {"_meta": META}},
    )
    assert out == [protocol_error]


@pytest.mark.parametrize(
    ("response", "needle"),
    [
        (reply(401, {"detail": "x"}), "observal auth login"),
        (reply(403, {"detail": "x"}), "observal auth login"),
        (reply(500), "HTTP 500"),
        (httpx.ConnectError("boom"), "Could not reach"),
        (httpx.ReadTimeout("boom"), "Could not reach"),
    ],
)
def test_failures_become_json_rpc_errors_without_leaking_details(response, needle):
    out = run(FakeSend(response), {"jsonrpc": "2.0", "id": 7, "method": "ping"})
    assert out[0]["id"] == 7 and needle in out[0]["error"]["message"]
    assert "boom" not in json.dumps(out)


def test_a_refused_login_mentions_the_environment_token_that_can_override_it():
    message = run(FakeSend(reply(401, {"detail": "x"})), PING)[0]["error"]["message"]
    assert "OBSERVAL_ACCESS_TOKEN" in message


def test_the_servers_version_gate_message_reaches_the_user():
    gate = {
        "detail": 'Observal CLI 0.9.0 cannot connect to server 1.18.0. Run: uv tool install --force "git+https://x"',
        "server_version": "1.18.0",
        "cli_version": "0.9.0",
        "install_command": "uv tool install --force git+https://x",
    }
    out = run(FakeSend(reply(426, gate)), {"jsonrpc": "2.0", "id": 4, "method": "ping"})
    assert out[0]["id"] == 4 and "cannot connect to server" in out[0]["error"]["message"]
    # an arbitrary non-JSON-RPC body is still not echoed
    out = run(FakeSend(reply(500, {"detail": "secret internal text"})), {"jsonrpc": "2.0", "id": 5, "method": "ping"})
    assert "secret internal text" not in json.dumps(out)


def test_a_version_gate_message_that_cannot_be_written_is_replaced_and_the_session_continues():
    gate = reply(
        426, content=b'{"detail":"Observal CLI \\ud800 cannot connect","cli_version":"0.1","server_version":"1.18.0"}'
    )
    good = reply(200, {"jsonrpc": "2.0", "id": 2, "result": {}})
    first, second = run(
        FakeSend(gate, good),
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    )
    assert first["id"] == 1 and "observal self upgrade" in first["error"]["message"]
    assert second["result"] == {}


def test_rate_limiting_is_reported_plainly():
    out = run(
        FakeSend(reply(429, {"error": "Rate limit exceeded: 600 per 1 minute"})),
        {"jsonrpc": "2.0", "id": 8, "method": "ping"},
    )
    assert "rate limiting" in out[0]["error"]["message"] and "Rate limit exceeded" not in json.dumps(out)


def test_an_http_error_without_a_usable_id_is_matched_to_the_request():
    too_large = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request too large"}}
    request = {"jsonrpc": "2.0", "id": 5, "method": "ping"}
    assert run(FakeSend(reply(413, too_large)), request) == [{"jsonrpc": "2.0", "id": 5, "error": too_large["error"]}]
    # a notification still gets no reply, and an error that already carries the right id is untouched
    assert run(FakeSend(reply(413, too_large)), {"jsonrpc": "2.0", "method": "notifications/x"}) == []
    matched = {"jsonrpc": "2.0", "id": 5, "error": {"code": -32602, "message": "x"}}
    assert run(FakeSend(reply(200, matched)), request) == [matched]


def test_a_reply_for_a_different_request_is_not_forwarded_as_the_answer():
    for wrong in ({"jsonrpc": "2.0", "id": "5", "result": {}}, {"jsonrpc": "2.0", "id": 6, "result": {}}):
        out = run(FakeSend(reply(200, wrong)), {"jsonrpc": "2.0", "id": 5, "method": "ping"})
        assert out == [_internal(5, "The Observal server answered a different request.")]
    ok = {"jsonrpc": "2.0", "id": 5, "result": {}}
    assert run(FakeSend(reply(200, ok)), {"jsonrpc": "2.0", "id": 5, "method": "ping"}) == [ok]


def _internal(request_id, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": message}}


def test_a_success_result_on_a_failed_http_status_is_not_forwarded_as_success():
    for status in (500, 503):
        out = run(FakeSend(reply(status, {"jsonrpc": "2.0", "id": 1, "result": {"skills": []}})), PING)
        assert out == [_internal(1, f"The Observal server answered HTTP {status}.")]


def test_a_success_reply_without_a_matching_id_is_not_forwarded():
    assert run(FakeSend(reply(200, {"jsonrpc": "2.0", "result": {}})), PING) == [
        _internal(1, "The Observal server answered a different request.")
    ]


def test_an_empty_acknowledgement_to_a_request_is_an_error_but_to_a_notification_is_silence():
    assert run(FakeSend(reply(202)), PING) == [_internal(1, "The Observal server answered HTTP 202.")]
    assert run(FakeSend(reply(202)), {"jsonrpc": "2.0", "method": "notifications/initialized"}) == []


def test_an_upstream_reply_must_have_exactly_one_of_result_and_error_and_a_well_formed_error():
    invalid = (
        {"jsonrpc": "2.0", "id": 5},  # neither member
        {"jsonrpc": "2.0", "id": 5, "result": {}, "error": {"code": -1, "message": "x"}},  # both
        {"jsonrpc": "2.0", "id": 5, "error": "boom"},  # not an object
        {"jsonrpc": "2.0", "id": 5, "error": {"code": "-1", "message": "x"}},  # code is not an integer
        {"jsonrpc": "2.0", "id": 5, "error": {"code": True, "message": "x"}},
        {"jsonrpc": "2.0", "id": 5, "error": {"code": -1}},  # no message
        {"jsonrpc": "2.0", "id": 5, "error": {"code": -1, "message": 7}},
    )
    request = {"jsonrpc": "2.0", "id": 5, "method": "ping"}
    for body in invalid:
        assert run(FakeSend(reply(200, body)), request) == [_internal(5, "The Observal server sent an invalid reply.")]
    valid = (
        {"jsonrpc": "2.0", "id": 5, "result": {}},
        {"jsonrpc": "2.0", "id": 5, "result": None},
        {"jsonrpc": "2.0", "id": 5, "error": {"code": -32602, "message": "bad", "data": {"x": 1}}},
    )
    for body in valid:  # real replies pass through untouched
        assert run(FakeSend(reply(200, body)), request) == [body]


def test_an_upstream_reply_that_cannot_be_written_to_stdio_becomes_an_error_and_the_session_continues():
    bad = reply(200, content=b'{"jsonrpc":"2.0","id":1,"result":{"s":"\\ud800"}}')
    good = reply(200, {"jsonrpc": "2.0", "id": 2, "result": {"s": "caf\u00e9 \U0001f600"}})
    out = run(FakeSend(bad, good), PING, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert out[0]["id"] == 1 and "cannot be delivered" in out[0]["error"]["message"]
    assert out[1]["result"] == {"s": "caf\u00e9 \U0001f600"}  # valid Unicode is untouched


def test_non_finite_numbers_in_an_upstream_reply_become_an_error_not_invalid_json():
    bad = reply(200, content=b'{"jsonrpc":"2.0","id":1,"result":{"x":1e999}}')
    good = reply(200, {"jsonrpc": "2.0", "id": 2, "result": {"x": 1.5}})
    out = io.StringIO()
    Bridge(out, FakeSend(bad, good)).serve(
        io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
    )
    assert "Infinity" not in out.getvalue() and "NaN" not in out.getvalue()
    first, second = (json.loads(line) for line in wire_frames(out))
    assert first["id"] == 1 and "cannot be delivered" in first["error"]["message"]
    assert second["result"] == {"x": 1.5}


def test_a_decoder_failure_on_an_upstream_reply_is_an_error_and_the_session_continues(monkeypatch):
    original = httpx.Response.json

    def explode_once(self, *args, **kwargs):
        if self.content == b"BOOM":
            raise RecursionError
        return original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Response, "json", explode_once)
    good = reply(200, {"jsonrpc": "2.0", "id": 2, "result": {}})
    out = run(FakeSend(reply(200, content=b"BOOM"), good), PING, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert out[0]["id"] == 1 and "error" in out[0]
    assert out[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_a_reply_containing_unicode_line_separators_stays_one_frame():
    body = {"jsonrpc": "2.0", "id": 1, "result": {"text": "a\u2028b\u2029c\x85d"}}
    out = io.StringIO()
    Bridge(out, FakeSend(reply(200, body))).serve(io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n'))
    assert len(wire_frames(out)) == 1 and json.loads(wire_frames(out)[0]) == body


# -- configuration -----------------------------------------------------------------------------------------------------


def test_a_missing_server_is_reported_and_a_notification_stays_silent(_config):
    _config["server_url"] = ""
    send = FakeSend()
    assert "observal auth login" in run(send, PING)[0]["error"]["message"]
    assert run(send, {"jsonrpc": "2.0", "method": "notifications/initialized"}) == []
    assert not send.calls


@pytest.mark.parametrize("failure", [ValueError("malformed config, secret detail"), SystemExit(1)])
def test_unreadable_config_gets_an_error_reply_and_the_session_continues(monkeypatch, _config, failure):
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise failure
        return dict(_config)

    monkeypatch.setattr(config, "load", flaky)
    body = {"jsonrpc": "2.0", "id": 3, "result": {}}
    out = run(
        FakeSend(reply(200, body)),
        PING,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    )
    assert out[0]["id"] == 1 and "configuration" in out[0]["error"]["message"]
    assert "secret detail" not in json.dumps(out)
    assert out[1] == body and len(out) == 2  # the notification got no reply


# -- the real authenticated helper (token refresh) --------------------------------------------------------------------


def test_an_expired_token_is_refreshed_once_and_the_request_is_retried(monkeypatch, _config):
    body = {"jsonrpc": "2.0", "id": 1, "result": {}}
    post = FakePost(
        reply(401, {"detail": "expired"}),
        reply(200, {"access_token": "new", "refresh_token": "r2"}),
        reply(200, body),
    )
    monkeypatch.setattr(httpx, "post", post)
    assert run(None, PING) == [body]
    assert [call[0] for call in post.calls] == [
        "https://obs.example/api/v1/mcp-skills",
        "https://obs.example/api/v1/auth/token/refresh",
        "https://obs.example/api/v1/mcp-skills",
    ]
    assert post.calls[1][1] == {"refresh_token": "r1"}
    assert post.calls[2][1]["method"] == "ping"  # the retry carries the same request
    assert [post.calls[0][2]["Authorization"], post.calls[2][2]["Authorization"]] == ["Bearer tok", "Bearer new"]
    assert (_config["access_token"], _config["refresh_token"]) == ("new", "r2")


def test_a_failed_refresh_leaves_the_refusal_as_the_answer_and_the_saved_login_alone(monkeypatch, _config):
    post = FakePost(reply(401, {"detail": "expired"}), reply(401, {"detail": "refresh refused"}))
    monkeypatch.setattr(httpx, "post", post)
    out = run(None, PING)
    assert "observal auth login" in out[0]["error"]["message"] and len(post.calls) == 2
    assert (_config["access_token"], _config["refresh_token"]) == ("tok", "r1")


def test_no_refresh_token_means_no_refresh_attempt(monkeypatch, _config):
    _config["refresh_token"] = ""
    post = FakePost(reply(401, {"detail": "expired"}))
    monkeypatch.setattr(httpx, "post", post)
    assert "observal auth login" in run(None, PING)[0]["error"]["message"]
    assert [call[0] for call in post.calls] == ["https://obs.example/api/v1/mcp-skills"]


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_a_request_is_sent_once_whatever_the_status_because_a_post_is_never_retried(monkeypatch, status):
    post = FakePost(reply(status, {"detail": "busy"}))
    monkeypatch.setattr(httpx, "post", post)
    out = run(None, PING)
    assert len(post.calls) == 1 and "error" in out[0]


def test_the_message_reaches_the_helper_as_json_so_unicode_survives(monkeypatch):
    post = FakePost(reply(200, {"jsonrpc": "2.0", "id": "caf\u00e9-\u2713", "result": {}}))
    monkeypatch.setattr(httpx, "post", post)
    request = {"jsonrpc": "2.0", "id": "caf\u00e9-\u2713", "method": "ping", "params": {"pad": "\u00e9" * 1000}}
    out = serve(None, json.dumps(request, ensure_ascii=False) + "\n")
    assert out[0]["id"] == "caf\u00e9-\u2713" and post.calls[0][1] == request


# -- the stdio protocol -----------------------------------------------------------------------------------------------


def test_bad_input_is_reported_once_per_frame():
    assert [r["error"]["code"] for r in serve(FakeSend(), "not json\n\n[1]\n")] == [-32700, -32600]


def test_non_finite_numbers_are_parse_errors_and_the_session_continues():
    echo = Echo()
    out = serve(
        echo,
        '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}\n'
        '{"jsonrpc":"2.0","id":2,"method":"ping","params":{"x":1e999}}\n'
        '{"jsonrpc":"2.0","id":9,"method":"ping"}\n',
    )
    assert [r.get("error", {}).get("code") for r in out[:2]] == [-32700, -32700]
    assert out[2] == {"jsonrpc": "2.0", "id": 9, "result": {}} and len(echo.calls) == 1


def test_pathological_nesting_never_ends_the_session():
    # Some Python versions raise RecursionError for this, some cope: either way later frames must be served.
    echo = Echo()
    out = serve(
        echo,
        '{"jsonrpc":"2.0","id":2,"method":"ping","params":{"pad":' + "[" * 120_000 + "]" * 120_000 + "}}\n"
        '{"jsonrpc":"2.0","id":9,"method":"ping"}\n',
    )
    assert len(out) == 2
    assert out[0].get("error", {}).get("code") == -32700 or out[0] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert out[1] == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_a_decoder_recursion_error_is_a_parse_error_and_the_session_continues(monkeypatch):
    real_loads = json.loads

    def loads(data, *args, **kwargs):
        if isinstance(data, str) and "__deep__" in data:
            raise RecursionError
        return real_loads(data, *args, **kwargs)

    monkeypatch.setattr(skills_mcp_bridge.json, "loads", loads)
    out = serve(
        Echo(),
        '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"__deep__":1}}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n',
    )
    assert out[0]["error"]["code"] == -32700 and out[1]["id"] == 2


def test_a_bad_utf8_frame_and_a_lone_surrogate_are_single_parse_errors():
    out = serve(
        Echo(),
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":"\xff\xfe"}}\n'
        b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":"\\ud83d\\ude00","method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":9,"method":"ping"}\n',
    )
    assert [r.get("error", {}).get("code") for r in out[:2]] == [-32700, -32700]
    assert [r["id"] for r in out[2:]] == ["\U0001f600", 9]


def test_oversized_frames_are_skipped_with_an_error_before_they_are_decoded(monkeypatch):
    monkeypatch.setattr(skills_mcp_bridge, "_MAX_FRAME_BYTES", 64)
    echo = Echo()
    huge = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + b"x" * 500 + b'"}}\n'
    out = serve(echo, huge + b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
    assert out[0]["error"]["code"] == -32600 and out[1]["id"] == 2 and len(echo.calls) == 1


def test_a_frame_exactly_at_the_limit_is_accepted(monkeypatch):
    frame = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    monkeypatch.setattr(skills_mcp_bridge, "_MAX_FRAME_BYTES", len(frame) + 1)
    assert serve(Echo(), frame + b"\n")[0]["result"] == {}
    assert serve(Echo(), frame)[0]["result"] == {}  # an unterminated final frame at end of input


def test_a_cancellation_is_not_forwarded_and_every_request_is_still_answered_in_order():
    send = FakeSend(
        reply(200, {"jsonrpc": "2.0", "id": 1, "result": {}}), reply(200, {"jsonrpc": "2.0", "id": 2, "result": {}})
    )
    out = run(
        send,
        PING,
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}},
    )
    assert [r["id"] for r in out] == [1, 2]
    assert [call[2].get("method") for call in send.calls] == [
        "ping",
        "ping",
    ]  # the cancellation never reached the registry


def test_a_failing_input_stream_ends_the_session_without_crashing(capsys):
    class Broken:
        def __init__(self):
            self.n = 0

        def readline(self, _limit=-1):
            self.n += 1
            if self.n == 1:
                return b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
            raise RuntimeError("stream gone")

    out = io.StringIO()
    Bridge(out, Echo()).serve(Broken())
    assert [json.loads(line)["id"] for line in wire_frames(out)] == [1]
    assert "input stream failed" in capsys.readouterr().err


def test_a_client_that_closed_its_pipe_ends_the_session_quietly(capsys):
    class GoneClient(io.StringIO):
        def write(self, _text):
            raise BrokenPipeError

    echo = Echo()
    Bridge(GoneClient(), echo).serve(
        io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
    )
    assert len(echo.calls) == 1  # no further requests are sent for a client that is gone
    assert capsys.readouterr().err == ""  # a normal disconnect is not reported as a failure


def test_a_failure_inside_forwarding_is_an_error_reply_and_the_session_continues(monkeypatch):
    def boom(self, message):
        if message["id"] == 1:
            raise RuntimeError("internal detail")
        return {"jsonrpc": "2.0", "id": message["id"], "result": {}}

    monkeypatch.setattr(Bridge, "forward", boom)
    out = serve(None, '{"jsonrpc":"2.0","id":1,"method":"ping"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
    assert out[0]["id"] == 1 and "internal detail" not in json.dumps(out) and out[1]["result"] == {}


# -- process level ---------------------------------------------------------------------------------------------------


def _fake_streams(monkeypatch, stdin_bytes):
    stdout_raw = io.BytesIO()
    # referenced so the wrappers are not closed on collection
    streams = (
        io.TextIOWrapper(io.BytesIO(stdin_bytes), encoding="latin-1"),
        io.TextIOWrapper(stdout_raw, encoding="latin-1"),
    )
    monkeypatch.setattr(sys, "stdin", streams[0])
    monkeypatch.setattr(sys, "stdout", streams[1])
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    return stdout_raw, stderr, streams


def test_protocol_streams_are_utf8_regardless_of_locale(monkeypatch):
    # non-ASCII goes in as well as out: the input is raw UTF-8 bytes, which a latin-1 locale would mangle
    request = {"jsonrpc": "2.0", "id": "caf\u00e9-\u2713", "method": "ping"}
    stdout_raw, _, _streams = _fake_streams(monkeypatch, (json.dumps(request, ensure_ascii=False) + "\n").encode())
    monkeypatch.setattr(
        client,
        "_request_with_retry",
        lambda method, url, headers, **kw: reply(
            200, {"jsonrpc": "2.0", "id": kw["json"]["id"], "result": {"d": "caf\u00e9 \u2713"}}
        ),
    )
    assert skills_mcp_bridge.main() == 0
    expected = {"jsonrpc": "2.0", "id": "caf\u00e9-\u2713", "result": {"d": "caf\u00e9 \u2713"}}
    assert stdout_raw.getvalue() == (json.dumps(expected, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def test_stray_output_while_a_request_runs_never_reaches_the_protocol_stream(monkeypatch):
    stdout_raw, stderr, _streams = _fake_streams(monkeypatch, b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')

    def noisy(method, url, headers, **kw):
        print("A new Observal version is available!")  # what a CLI helper might print
        return reply(200, {"jsonrpc": "2.0", "id": 1, "result": {}})

    monkeypatch.setattr(client, "_request_with_retry", noisy)
    assert skills_mcp_bridge.main() == 0
    assert stdout_raw.getvalue() == b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
    assert "A new Observal version" in stderr.getvalue()


def test_main_restores_stdout_even_though_it_diverts_stray_prints_while_running(monkeypatch):
    _, stderr, streams = _fake_streams(monkeypatch, b"")
    seen = {}
    monkeypatch.setattr(Bridge, "serve", lambda self, source: seen.setdefault("during", sys.stdout))
    assert skills_mcp_bridge.main() == 0
    assert seen["during"] is stderr  # stray prints were diverted while serving
    assert sys.stdout is streams[1]  # and the real stdout is back afterwards


def test_main_survives_a_client_that_has_already_closed_stdout(monkeypatch):
    read_end, write_end = os.pipe()
    os.close(read_end)  # nobody is reading: every write fails with EPIPE
    buffered = os.fdopen(write_end, "wb", buffering=8192)  # holds the reply, so the final flush meets the closed pipe
    request = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=request))
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(buffer=buffered, fileno=buffered.fileno))
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    monkeypatch.setattr(client, "_request_with_retry", Echo())
    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)
    assert skills_mcp_bridge.main() == 0  # no BrokenPipeError escapes
    buffered.close()  # the leftover output went to devnull, so closing is clean too
    gc.collect()
    assert not unraisable  # and no "Exception ignored while finalizing" traceback is left behind


def test_the_command_and_the_console_script_are_registered(monkeypatch):
    from typer.testing import CliRunner

    from observal_cli.main import app

    # the root callback runs before --help and its legacy migrations scan, and can rewrite files in, the working tree
    monkeypatch.setattr("observal_cli.main._try_lockfile_migration", lambda: None)
    monkeypatch.setattr("observal_cli.main._migrate_legacy_mcp_configs", lambda: None)
    result = CliRunner().invoke(app, ["registry", "skill", "mcp", "--help"])
    assert result.exit_code == 0 and "MCP Skills extension" in result.output
    assert skills_mcp_bridge.ENDPOINT == "/api/v1/mcp-skills"
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["observal-skills-mcp"] == "observal_cli.skills_mcp_bridge:entrypoint"


def test_the_console_script_starts_without_loading_the_whole_cli():
    """It exists because loading the whole CLI roughly doubles startup, and MCP clients give a server little time."""
    code = (
        "import sys, observal_cli.skills_mcp_bridge as b; "
        "assert callable(b.main); "
        "loaded = sorted(m for m in sys.modules if m in ('observal_cli.main', 'observal_cli.cmd_skill', 'observal_cli.cmd_agent')); "
        "assert not loaded, loaded"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert result.returncode == 0, result.stderr


def test_bridge_requests_are_accepted_by_the_real_route(tmp_path, monkeypatch):
    """Bridge to route with no mock server in between, so drift in what the bridge forwards is caught."""
    import asyncio
    import uuid

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from api.deps import get_db, get_registry_user
    from api.ratelimit import limiter
    from api.routes import skills_mcp as route
    from tests import discovery_support as fx

    url = f"sqlite+aiosqlite:///{tmp_path / 'bridge.db'}"

    async def seed():
        engine = create_async_engine(url)
        sessions = await fx.create_schema(engine)
        async with sessions() as db:
            owner = await fx.user(db)
            listing = await fx.skill(
                db,
                owner,
                name="Bridge",
                slug=f"bridge-{uuid.uuid4().hex[:4]}",
                content="---\nname: bridged\ndescription: Reached through the bridge.\n---\n# Bridged\n",
            )
            await db.commit()
            listing_id = listing.id
        async with sessions() as db:  # a supporting file whose name is not ASCII, bound to its reviewed revision
            from sqlalchemy import update

            from models.skill import SkillListing, SkillVersion
            from services.skill_revisions import skill_content_revision

            files = [{"path": "r\u00e9f\u00e9rences/caf\u00e9.md", "content": "unicode name"}]
            row = await db.get(SkillListing, listing_id)
            await db.execute(
                update(SkillVersion).where(SkillVersion.id == row.latest_version_id).values(extra_files=files)
            )
            await db.commit()
        async with sessions() as db:
            row = await db.get(SkillListing, listing_id)
            version = row.latest_version
            await db.execute(
                update(SkillVersion)
                .where(SkillVersion.id == version.id)
                .values(content_revision=skill_content_revision(row, version))
            )
            await db.commit()
        await engine.dispose()

    asyncio.run(seed())
    app = FastAPI()
    app.include_router(route.router)

    async def db_override():
        engine = create_async_engine(url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                yield db
        finally:
            await engine.dispose()

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_registry_user] = lambda: None
    enabled, limiter.enabled = limiter.enabled, False
    try:
        with TestClient(app, base_url="https://obs.example") as http:
            # the real helper sends to the real route, with no mock between them (TestClient takes no per-call timeout)
            monkeypatch.setattr(httpx, "post", lambda url, timeout=None, **kw: http.post(url, **kw))
            discover = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": META}}
            listing = {"jsonrpc": "2.0", "id": 2, "method": "skills/list", "params": {"_meta": META}}
            out = run(None, discover, listing)
            uri = out[1]["result"]["skills"][0]["uri"]
            read = {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"_meta": META, "uri": uri}}
            out += run(None, read)
            from urllib.parse import unquote

            canonical = next(r["uri"] for r in out[1]["result"]["skills"][0]["resources"] if "caf" in r["uri"])
            for request_id, asked in ((4, canonical), (5, unquote(canonical))):  # percent-encoded, then raw Unicode
                request = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "resources/read",
                    "params": {"_meta": META, "uri": asked},
                }
                out += run(None, request)
    finally:
        limiter.enabled = enabled
    assert "supportedVersions" in out[0]["result"]
    assert [s["frontmatter"]["name"] for s in out[1]["result"]["skills"]] == ["bridged"]
    assert out[2]["result"]["contents"][0]["text"].startswith("---\nname: bridged")
    assert "%C3%A9" in canonical and canonical != unquote(canonical)
    assert [r["id"] for r in out[3:5]] == [4, 5]  # a reply for each representation
    for reply in out[3:5]:  # the raw-Unicode request travelled with a Base64 Mcp-Name and reached the same file
        assert reply["result"]["contents"][0]["text"] == "unicode name"
        assert reply["result"]["contents"][0]["uri"] == canonical


def test_the_console_script_process_speaks_the_protocol_on_stdout_and_nothing_else(tmp_path):
    """The real entry point in a real process, against a real local HTTP server."""
    import http.server
    import threading

    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers.get("Authorization"), self.headers.get("Mcp-Method"), body))
            payload = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"echo": "caf\u00e9"}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH", "")])),
        "OBSERVAL_SERVER_URL": f"http://127.0.0.1:{server.server_port}",
        "OBSERVAL_ACCESS_TOKEN": "tok-from-env",
    }
    request = {"jsonrpc": "2.0", "id": 7, "method": "skills/list", "params": {"_meta": META}}
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from observal_cli.skills_mcp_bridge import entrypoint; sys.exit(entrypoint())",
            ],
            input=(json.dumps(request) + "\n").encode(),
            capture_output=True,
            env=env,
            cwd=ROOT,
            timeout=60,
        )
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"jsonrpc": "2.0", "id": 7, "result": {"echo": "caf\u00e9"}}
    assert result.stdout.count(b"\n") == 1
    assert result.stderr == b""  # no debug logging: a client shows a server's stderr to its user
    path, authorization, method, body = seen[0]
    assert (path, authorization, method, body["method"]) == (
        "/api/v1/mcp-skills",
        "Bearer tok-from-env",
        "skills/list",
        "skills/list",
    )


def test_a_request_id_that_is_not_a_string_or_integer_is_refused_not_forwarded_or_relabelled():
    for bad in (None, True, False, 1.5, [1], {"a": 1}):
        send = FakeSend()
        out = run(send, {"jsonrpc": "2.0", "id": bad, "method": "ping"})
        assert [r["error"]["code"] for r in out] == [-32600] and out[0]["id"] is None, bad
        assert not send.calls
    for good in (0, 7, -3, "7", ""):  # strings and integers (zero and the empty string included) are ids
        ok = {"jsonrpc": "2.0", "id": good, "result": {}}
        assert run(FakeSend(reply(200, ok)), {"jsonrpc": "2.0", "id": good, "method": "ping"}) == [ok], good


def test_the_cli_command_keeps_the_logging_sinks_the_root_callback_set_up(monkeypatch):
    from loguru import logger

    _fake_streams(monkeypatch, b"")
    records = []
    sink = logger.add(records.append, level="DEBUG", format="{message}")
    try:
        assert skills_mcp_bridge.main() == 0  # what `observal --debug registry skill mcp` runs
        logger.debug("still logging")
    finally:
        logger.remove(sink)
    assert [str(r).strip() for r in records] == ["still logging"]
