# SPDX-FileCopyrightText: 2026 Piyush Upadhyay <97323907+piyushupadhyay2603@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the audit service modules in ``services/audit/``.

Covers cases not already in ``test_enterprise_audit.py`` or ``test_audit_logging.py``:

* sink: malformed input, field defaults, timestamp format, threshold and failed flushes
* helpers: non-string resource ids
* classification: prefix boundaries and nested paths
* event handlers: handlers without direct tests, HTTP context enrichment, flush failures
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.events import LoginSuccess, RoleChanged, SettingsChanged, UserDeleted, bus
from services.request_context import RequestContext

SINK_INSERT = "services.clickhouse.insert_audit_log"
HANDLER_INSERT = "services.audit.event_handlers.insert_audit_log"


def _sink_message(extra: dict, timestamp: float = 1779600000.5) -> str:
    return json.dumps({"record": {"time": {"timestamp": timestamp}, "extra": extra}})


def _request_context() -> RequestContext:
    return RequestContext(ip="203.0.113.7", user_agent="pytest/1.0", method="PUT", path="/api/v1/admin/users/u1")


@pytest.fixture
async def sink_buffer():
    from services.audit.sink import _buffer, _buffer_lock

    async with _buffer_lock:
        _buffer.clear()
    yield _buffer
    async with _buffer_lock:
        _buffer.clear()


@pytest.fixture
def handler_buffer():
    from services.audit.event_handlers import _audit_buffer, register_audit_handlers

    bus.clear()
    _audit_buffer.clear()
    with patch(HANDLER_INSERT, AsyncMock()):
        register_audit_handlers()
    yield _audit_buffer
    _audit_buffer.clear()
    bus.clear()


class TestAuditSink:
    """The loguru sink that buffers audit records for ClickHouse."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("message", ["not json", "", "[1, 2", '{"record": '])
    async def test_malformed_messages_are_ignored(self, sink_buffer, message) -> None:
        from services.audit.sink import audit_sink

        await audit_sink(message)

        assert len(sink_buffer) == 0

    @pytest.mark.asyncio
    async def test_record_without_record_key_is_ignored(self, sink_buffer) -> None:
        from services.audit.sink import audit_sink

        await audit_sink(json.dumps({"text": "audit", "extra": {"audit": True}}))

        assert len(sink_buffer) == 0

    @pytest.mark.asyncio
    async def test_missing_fields_get_safe_defaults(self, sink_buffer) -> None:
        from services.audit.sink import audit_sink

        await audit_sink(_sink_message({"audit": True}))

        row = sink_buffer[0]
        assert row["actor_role"] == "anonymous"
        assert row["sensitivity"] == "standard"
        assert row["source"] == "server"
        assert row["status_code"] == 0
        assert row["duration_ms"] == 0.0
        assert row["chain_hash"] == ""
        assert row["actor_email"] == ""

    @pytest.mark.asyncio
    async def test_timestamp_is_clickhouse_datetime64_without_timezone(self, sink_buffer) -> None:
        from services.audit.sink import audit_sink

        await audit_sink(_sink_message({"audit": True}, timestamp=1779600000.5))

        timestamp = sink_buffer[0]["timestamp"]
        assert timestamp == "2026-05-24 05:20:00.500"
        assert "+" not in timestamp and "T" not in timestamp

    @pytest.mark.asyncio
    async def test_zero_timestamp_falls_back_to_now(self, sink_buffer, monkeypatch) -> None:
        import services.audit.sink as sink

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 22, 9, 30, 15, 123456, tzinfo=tz)

        monkeypatch.setattr(sink, "datetime", FrozenDatetime)

        await sink.audit_sink(_sink_message({"audit": True}, timestamp=0))

        assert sink_buffer[0]["timestamp"] == "2026-12-22 09:30:15.123"

    @pytest.mark.asyncio
    async def test_reaching_the_threshold_flushes_the_buffer(self, sink_buffer, monkeypatch) -> None:
        import services.audit.sink as sink

        monkeypatch.setattr(sink, "_FLUSH_THRESHOLD", 3)
        insert = AsyncMock()
        with patch(SINK_INSERT, insert):
            for n in range(3):
                extra = {"audit": True, "event_id": f"e{n}", "actor_id": f"u{n}", "action": f"test.action{n}"}
                await sink.audit_sink(_sink_message(extra))

        insert.assert_awaited_once()
        batch = insert.await_args.args[0]
        assert [(row["event_id"], row["actor_id"], row["action"]) for row in batch] == [
            ("e0", "u0", "test.action0"),
            ("e1", "u1", "test.action1"),
            ("e2", "u2", "test.action2"),
        ]
        assert all(row["timestamp"] == "2026-05-24 05:20:00.500" for row in batch)
        assert len(sink_buffer) == 0

    @pytest.mark.asyncio
    async def test_failed_flush_does_not_raise_and_logs_the_error(self, sink_buffer) -> None:
        from services.audit.sink import _buffer_lock, _flush

        row = {"event_id": "e1", "action": "test.action"}
        sink_buffer.append(row)
        insert = AsyncMock(side_effect=RuntimeError("clickhouse down"))
        with patch(SINK_INSERT, insert), patch("services.audit.sink.optic") as optic:
            async with _buffer_lock:
                await _flush()

        insert.assert_awaited_once_with([row])
        message, count, error = optic.debug.call_args.args
        assert "rows lost" in message
        assert count == 1
        assert str(error) == "clickhouse down"


class TestAuditDetailHelper:
    """``audit_detail`` stores business context on the request state."""

    def test_resource_id_is_stored_as_string(self) -> None:
        from services.audit.helpers import audit_detail

        request = MagicMock()
        resource_id = uuid.UUID("12345678-1234-5678-1234-567812345678")

        audit_detail(request, resource_id=resource_id)

        assert request.state.audit_resource_id == "12345678-1234-5678-1234-567812345678"

    def test_later_call_overrides_only_the_given_fields(self) -> None:
        from services.audit.helpers import audit_detail

        request = MagicMock()
        audit_detail(request, action="agent.create", resource_type="agent")

        audit_detail(request, action="agent.update")

        assert request.state.audit_action == "agent.update"
        assert request.state.audit_resource_type == "agent"


class TestRouteClassification:
    """Prefix matching rules in ``classify_route``."""

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/api/v1/agents/123/versions", "high"),
            ("/api/v1/device-auth/token", "high"),
            ("/api/v1/admin/audit-log/export", "admin"),
            ("/.well-known/jwks.json", "skip"),
            ("/healthz/ready", "skip"),
        ],
    )
    def test_nested_paths_inherit_their_prefix_level(self, path, expected) -> None:
        from services.audit.classification import classify_route

        assert classify_route("GET", path) == expected

    @pytest.mark.parametrize(
        "path",
        ["/api/v1/agentsx", "/api/v1/adminpanel", "/api/v1/sessions-export"],
    )
    def test_prefix_must_end_at_a_path_boundary(self, path) -> None:
        from services.audit.classification import classify_route

        assert classify_route("GET", path) == "standard"

    def test_query_string_suffix_matches_its_prefix(self) -> None:
        from services.audit.classification import classify_route

        assert classify_route("GET", "/api/v1/config?section=sso") == "low"

    @pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
    def test_method_does_not_change_the_level(self, method) -> None:
        from services.audit.classification import classify_route

        assert classify_route(method, "/api/v1/admin/users") == "admin"


class TestAuditEventHandlers:
    """Event bus handlers that are not covered by ``test_audit_logging.py``."""

    @pytest.mark.asyncio
    async def test_user_deleted_row_includes_http_context(self, handler_buffer) -> None:
        with patch("services.audit.event_handlers.get_request_context", _request_context):
            await bus.emit(UserDeleted(user_id="u1", email="gone@example.com"))

        row = handler_buffer[0]
        assert row["action"] == "user.deleted"
        assert row["resource_id"] == "u1"
        assert row["resource_name"] == "gone@example.com"
        assert row["http_method"] == "PUT"
        assert row["http_path"] == "/api/v1/admin/users/u1"
        assert row["ip_address"] == "203.0.113.7"
        assert row["user_agent"] == "pytest/1.0"

    @pytest.mark.asyncio
    async def test_login_success_records_the_method(self, handler_buffer) -> None:
        await bus.emit(LoginSuccess(user_id="u1", email="user@example.com", method="oauth"))

        row = handler_buffer[0]
        assert row["action"] == "auth.login_success"
        assert row["resource_type"] == "session"
        assert json.loads(row["detail"]) == {"method": "oauth"}

    @pytest.mark.asyncio
    async def test_role_change_records_old_and_new_role(self, handler_buffer) -> None:
        await bus.emit(RoleChanged(user_id="u1", email="user@example.com", old_role="user", new_role="admin"))

        row = handler_buffer[0]
        assert row["action"] == "user.role_changed"
        assert json.loads(row["detail"]) == {"old_role": "user", "new_role": "admin"}

    @pytest.mark.asyncio
    async def test_settings_change_is_attributed_to_system(self, handler_buffer) -> None:
        await bus.emit(SettingsChanged(key="deployment.frontend_url", value="https://app.example.com"))

        row = handler_buffer[0]
        assert row["action"] == "settings.changed"
        assert row["actor_id"] == "system"
        assert row["resource_type"] == "config"
        assert row["resource_name"] == "deployment.frontend_url"

    def test_rows_get_unique_event_ids_and_utc_timestamps(self) -> None:
        from services.audit.event_handlers import _make_row

        first = _make_row(actor_id="u1", actor_email="a@example.com", action="a", resource_type="t")
        second = _make_row(actor_id="u1", actor_email="a@example.com", action="a", resource_type="t")

        assert first["event_id"] != second["event_id"]
        assert uuid.UUID(first["event_id"])
        assert datetime.fromisoformat(first["timestamp"]).utcoffset().total_seconds() == 0

    @pytest.mark.asyncio
    async def test_failed_flush_does_not_raise_and_logs_the_error(self, handler_buffer) -> None:
        from services.audit.event_handlers import _make_row, flush_audit_buffer

        row = _make_row(actor_id="u1", actor_email="a@example.com", action="a", resource_type="t")
        handler_buffer.append(row)
        insert = AsyncMock(side_effect=RuntimeError("clickhouse down"))
        with patch(HANDLER_INSERT, insert), patch("services.audit.event_handlers.logger") as logger:
            count = await flush_audit_buffer()

        insert.assert_awaited_once_with([row])
        assert count == 1
        logger.exception.assert_called_once()

    @pytest.mark.asyncio
    async def test_reaching_the_threshold_flushes_the_buffer(self, handler_buffer, monkeypatch) -> None:
        import services.audit.event_handlers as handlers

        monkeypatch.setattr(handlers, "_FLUSH_THRESHOLD", 2)
        insert = AsyncMock()
        with patch(HANDLER_INSERT, insert):
            await bus.emit(LoginSuccess(user_id="u1", email="a@example.com", method="password"))
            await bus.emit(LoginSuccess(user_id="u2", email="b@example.com", method="password"))

        insert.assert_awaited_once()
        batch = insert.await_args.args[0]
        assert [(row["actor_id"], row["actor_email"], row["action"], row["resource_type"]) for row in batch] == [
            ("u1", "a@example.com", "auth.login_success", "session"),
            ("u2", "b@example.com", "auth.login_success", "session"),
        ]
        assert all(json.loads(row["detail"]) == {"method": "password"} for row in batch)
        assert len(handler_buffer) == 0
