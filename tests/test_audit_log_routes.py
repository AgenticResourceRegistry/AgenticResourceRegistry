# SPDX-FileCopyrightText: 2026 Piyush Upadhyay <97323907+piyushupadhyay2603@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""HTTP tests for the audit log routes in ``api/routes/audit_log.py``.

Covers cases not already in ``test_audit_logging.py``:

* RBAC: role hierarchy and missing credentials, for list and export
* error envelopes for invalid query parameters
* malformed rows from ClickHouse
* export formats and filters
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import api.deps as deps
from api.routes import audit_log
from models.user import UserRole
from services.security_events import EventType

ADMIN_ID = uuid.UUID("55555555-5555-5555-5555-555555555555")
LIST_URL = "/api/v1/admin/audit-log"
EXPORT_URL = "/api/v1/admin/audit-log/export"

ROW = {
    "event_id": "e1",
    "timestamp": "2026-12-01 10:00:00.000",
    "actor_id": "u1",
    "actor_email": "admin@example.com",
    "actor_role": "admin",
    "action": "user.created",
    "resource_type": "user",
    "resource_id": "u2",
    "resource_name": "new@example.com",
    "http_method": "POST",
    "http_path": "/api/v1/admin/users",
    "status_code": 201,
    "ip_address": "198.51.100.4",
    "user_agent": "pytest/1.0",
    "detail": "{}",
    "sensitivity": "admin",
    "request_id": "req-1",
    "outcome": "success",
    "duration_ms": 4.5,
    "chain_hash": "abc",
    "source": "server",
}


def _user(role: UserRole = UserRole.admin) -> SimpleNamespace:
    return SimpleNamespace(id=ADMIN_ID, email="admin@example.com", role=role, auth_provider="local")


def _clickhouse(status_code: int = 200, text: str = "") -> AsyncMock:
    return AsyncMock(return_value=SimpleNamespace(status_code=status_code, text=text))


async def _get(url: str, *, user, query: AsyncMock, params: dict | None = None):
    app = FastAPI()
    app.include_router(audit_log.router)

    async def override_db():
        yield MagicMock()

    app.dependency_overrides[deps.get_db] = override_db
    if user is not None:
        app.dependency_overrides[deps.get_current_user] = lambda: user

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(audit_log, "_query", query)
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            return await client.get(url, params=params)


class TestAccessControl:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", [LIST_URL, EXPORT_URL])
    @pytest.mark.parametrize(
        ("role", "status"),
        [
            (UserRole.super_admin, 200),
            (UserRole.admin, 200),
            (UserRole.reviewer, 403),
            (UserRole.user, 403),
        ],
    )
    async def test_routes_enforce_the_admin_role(self, monkeypatch, url, role, status) -> None:
        denied = AsyncMock()
        monkeypatch.setattr(deps, "emit_security_event", denied)
        query = _clickhouse(text="")

        response = await _get(url, user=_user(role), query=query)

        assert response.status_code == status
        if status == 403:
            assert response.json() == {"detail": "Insufficient permissions"}
            assert denied.await_args.args[0].event_type == EventType.PERMISSION_DENIED
            query.assert_not_awaited()
        else:
            denied.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", [LIST_URL, EXPORT_URL])
    async def test_missing_credentials_return_401(self, url) -> None:
        query = _clickhouse()

        response = await _get(url, user=None, query=query)

        assert response.status_code == 401
        assert response.json() == {"detail": "Missing credentials"}
        query.assert_not_awaited()


class TestErrorEnvelopes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("params", "field"),
        [
            ({"limit": "0"}, "limit"),
            ({"limit": "501"}, "limit"),
            ({"offset": "-1"}, "offset"),
            ({"start_date": "yesterday"}, "start_date"),
        ],
    )
    async def test_invalid_query_parameters_return_422(self, params, field) -> None:
        query = _clickhouse()

        response = await _get(LIST_URL, user=_user(), query=query, params=params)

        assert response.status_code == 422
        errors = response.json()["detail"]
        assert errors[0]["loc"] == ["query", field]
        query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_malformed_rows_are_skipped(self) -> None:
        text = "\n".join([json.dumps(ROW), "{not json", "", json.dumps({**ROW, "event_id": "e2"})])

        response = await _get(LIST_URL, user=_user(), query=_clickhouse(text=text))

        assert response.status_code == 200
        assert [row["event_id"] for row in response.json()] == ["e1", "e2"]


class TestQueryParameters:
    @pytest.mark.asyncio
    async def test_dates_and_remaining_filters_are_bound(self) -> None:
        query = _clickhouse(text="")

        await _get(
            LIST_URL,
            user=_user(),
            query=query,
            params={
                "sensitivity": "admin",
                "resource_type": "user",
                "start_date": "2026-12-01T09:30:00",
                "end_date": "2026-12-02T18:00:00",
            },
        )

        sql, params = query.await_args.args
        assert "sensitivity = {sens:String}" in sql
        assert "resource_type = {rtype:String}" in sql
        assert params["param_sens"] == "admin"
        assert params["param_rtype"] == "user"
        assert params["param_start"] == "2026-12-01 09:30:00"
        assert params["param_end"] == "2026-12-02 18:00:00"

    @pytest.mark.asyncio
    async def test_actor_filter_matches_resolved_user_ids_and_emails(self, monkeypatch) -> None:
        from services.user_search import UserFilterValues

        resolve = AsyncMock(return_value=UserFilterValues(ids=["u1"], emails=["jo@example.com"]))
        monkeypatch.setattr(audit_log, "resolve_user_filter_values", resolve)
        query = _clickhouse(text="")

        await _get(LIST_URL, user=_user(), query=query, params={"actor": "jo"})

        sql, params = query.await_args.args
        assert resolve.await_args.args[1] == "jo"
        assert "actor_id" in sql and "actor_email" in sql
        assert "u1" in params.values()
        assert "jo@example.com" in params.values()
        assert "u1" not in sql
        assert "jo@example.com" not in sql

    @pytest.mark.asyncio
    async def test_filters_are_sent_as_bound_parameters(self) -> None:
        query = _clickhouse(text="")

        await _get(
            LIST_URL,
            user=_user(),
            query=query,
            params={"action": "user.created", "outcome": "denied", "source": "cli", "limit": "10", "offset": "20"},
        )

        sql, params = query.await_args.args
        assert "action = {action:String}" in sql
        assert "outcome = {outc:String}" in sql
        assert "source = {src:String}" in sql
        assert "user.created" not in sql
        assert params["param_action"] == "user.created"
        assert params["param_outc"] == "denied"
        assert params["param_src"] == "cli"
        assert params["param_lim"] == "10"
        assert params["param_off"] == "20"


class TestExport:
    @pytest.mark.asyncio
    async def test_csv_export_has_standard_headers_and_rows(self) -> None:
        response = await _get(EXPORT_URL, user=_user(), query=_clickhouse(text=json.dumps(ROW)))

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert response.headers["content-disposition"].endswith(".csv")
        rows = list(csv.DictReader(io.StringIO(response.text)))
        assert list(rows[0].keys()) == list(ROW.keys())
        assert rows[0]["action"] == "user.created"

    @pytest.mark.asyncio
    async def test_json_export_wraps_rows_with_a_count(self) -> None:
        response = await _get(
            EXPORT_URL, user=_user(), query=_clickhouse(text=json.dumps(ROW)), params={"format": "json"}
        )

        assert response.status_code == 200
        assert response.headers["content-disposition"].endswith(".json")
        body = response.json()
        assert body["record_count"] == 1
        assert body["audit_trail"][0]["event_id"] == "e1"
        assert "exported_at" in body

    @pytest.mark.asyncio
    async def test_export_is_capped_at_10000_rows(self) -> None:
        query = _clickhouse(text="")

        await _get(EXPORT_URL, user=_user(), query=query)

        sql, _ = query.await_args.args
        assert "LIMIT 10000" in sql
