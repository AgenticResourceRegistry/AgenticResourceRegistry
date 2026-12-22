# SPDX-FileCopyrightText: 2026 Piyush Upadhyay <97323907+piyushupadhyay2603@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``AuditMiddleware`` in ``api/middleware/audit.py``.

Covers cases not already in ``test_enterprise_audit.py`` or ``test_share_audit_redaction.py``:

* which requests are audited (skipped routes, sensitivity levels)
* outcome for each status code range
* what is captured: actor, route-provided context, user agent, client address
* redaction of share tokens from the recorded path and action
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from models.user import UserRole

USER_ID = uuid.UUID("44444444-4444-4444-4444-444444444444")


def _request(
    *,
    method: str = "GET",
    path: str = "/api/v1/agents",
    user=None,
    client_host: str | None = "198.51.100.4",
    user_agent: str = "pytest/1.0",
    **state,
) -> MagicMock:
    request = MagicMock()
    request.method = method
    request.url.path = path
    request.state = SimpleNamespace(request_id="req-1", audit_user=user, **state)
    request.headers = {"user-agent": user_agent}
    request.client = SimpleNamespace(host=client_host) if client_host else None
    return request


def _user(role: UserRole = UserRole.admin) -> SimpleNamespace:
    return SimpleNamespace(id=USER_ID, email="admin@example.com", role=role)


async def _dispatch(request: MagicMock, status_code: int = 200) -> dict | None:
    """Run the middleware and return the fields bound to the audit record, if any."""
    from api.middleware.audit import AuditMiddleware

    middleware = AuditMiddleware(MagicMock())
    call_next = AsyncMock(return_value=MagicMock(status_code=status_code))
    with patch("api.middleware.audit.optic") as optic:
        response = await middleware.dispatch(request, call_next)

    call_next.assert_awaited_once_with(request)
    assert response.status_code == status_code
    if not optic.bind.called:
        return None
    optic.bind.return_value.info.assert_called_once_with("audit")
    return optic.bind.call_args.kwargs


class TestWhichRequestsAreAudited:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/readyz", "/docs", "/.well-known/jwks.json", "/assets/app.js"])
    async def test_skipped_routes_are_passed_through_without_a_record(self, path) -> None:
        captured = await _dispatch(_request(path=path))

        assert captured is None

    @pytest.mark.asyncio
    async def test_audited_route_records_its_classified_sensitivity(self) -> None:
        captured = await _dispatch(_request(path="/api/v1/telemetry/batch"))

        assert captured["sensitivity"] == "phi_adjacent"
        assert captured["audit"] is True
        assert captured["source"] == "server"


class TestOutcome:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status_code", "outcome"),
        [
            (201, "success"),
            (204, "success"),
            (400, "client_error"),
            (401, "denied"),
            (404, "not_found"),
            (422, "client_error"),
            (500, "error"),
            (503, "error"),
        ],
    )
    async def test_status_code_maps_to_outcome(self, status_code, outcome) -> None:
        captured = await _dispatch(_request(), status_code=status_code)

        assert captured["outcome"] == outcome
        assert captured["status_code"] == status_code


class TestCapturedFields:
    @pytest.mark.asyncio
    async def test_authenticated_user_is_recorded_as_actor(self) -> None:
        captured = await _dispatch(_request(user=_user(UserRole.reviewer)))

        assert captured["actor_id"] == str(USER_ID)
        assert captured["actor_email"] == "admin@example.com"
        assert captured["actor_role"] == "reviewer"

    @pytest.mark.asyncio
    async def test_route_provided_context_is_recorded(self) -> None:
        request = _request(
            method="POST",
            audit_action="agent.publish",
            audit_resource_type="agent",
            audit_resource_id="a1",
            audit_resource_name="demo-agent",
            audit_detail='{"version": "1.2.0"}',
        )

        captured = await _dispatch(request, status_code=201)

        assert captured["action"] == "agent.publish"
        assert captured["resource_type"] == "agent"
        assert captured["resource_id"] == "a1"
        assert captured["resource_name"] == "demo-agent"
        assert captured["detail"] == '{"version": "1.2.0"}'

    @pytest.mark.asyncio
    async def test_default_action_is_method_and_path(self) -> None:
        captured = await _dispatch(_request(method="DELETE", path="/api/v1/agents/a1"))

        assert captured["action"] == "delete./api/v1/agents/a1"
        assert captured["resource_type"] == ""
        assert captured["http_method"] == "DELETE"
        assert captured["http_path"] == "/api/v1/agents/a1"

    @pytest.mark.asyncio
    async def test_long_user_agent_is_truncated_to_256_characters(self) -> None:
        captured = await _dispatch(_request(user_agent="x" * 1000))

        assert captured["user_agent"] == "x" * 256

    @pytest.mark.asyncio
    async def test_missing_client_falls_back_to_loopback_address(self) -> None:
        captured = await _dispatch(_request(client_host=None))

        assert captured["ip_address"] == "127.0.0.1"

    @pytest.mark.asyncio
    async def test_each_request_gets_a_new_event_id_and_keeps_its_request_id(self) -> None:
        first = await _dispatch(_request())
        second = await _dispatch(_request())

        assert first["event_id"] != second["event_id"]
        assert uuid.UUID(first["event_id"])
        assert first["request_id"] == "req-1"
        assert first["duration_ms"] >= 0


class TestRedaction:
    TOKEN = "s3cr3t-share-token"

    @pytest.mark.asyncio
    async def test_share_token_is_removed_from_path_and_default_action(self) -> None:
        captured = await _dispatch(_request(path=f"/api/v1/agent-shares/{self.TOKEN}/install"))

        assert captured["http_path"] == "/api/v1/agent-shares/{token}/install"
        assert captured["action"] == "get./api/v1/agent-shares/{token}/install"
        assert all(self.TOKEN not in str(value) for value in captured.values())

    @pytest.mark.asyncio
    async def test_share_token_at_the_end_of_the_path_is_removed(self) -> None:
        captured = await _dispatch(_request(method="DELETE", path=f"/api/v1/agent-shares/{self.TOKEN}"))

        assert captured["http_path"] == "/api/v1/agent-shares/{token}"
        assert all(self.TOKEN not in str(value) for value in captured.values())

    @pytest.mark.asyncio
    async def test_paths_without_a_share_token_are_unchanged(self) -> None:
        captured = await _dispatch(_request(path="/api/v1/agent-shares"))

        assert captured["http_path"] == "/api/v1/agent-shares"
