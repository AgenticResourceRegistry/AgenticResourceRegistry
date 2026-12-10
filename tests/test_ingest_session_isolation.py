# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Session ingestion is closed to anonymous callers and scoped to the signed-in user.

Covers the first and last points of the ingestion hardening issue:
* a request with no or a bad token is rejected before anything is read or written
* a user cannot read the checkpoint of, or write under, another user's session id
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import services.clickhouse.client as clickhouse_client
from api.deps import get_current_user, get_db
from api.ratelimit import limiter
from api.routes import ingest
from models.user import UserRole
from observal_shared.migration.constants import DEFAULT_PROJECT_ID
from services.clickhouse import insert_session_checkpoint, query_session_checkpoint

ALICE = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB = uuid.UUID("22222222-2222-4222-8222-222222222222")
SESSION = "session-shared-id"
HARNESS = "claude-code"
INGEST = "/api/v1/ingest/session"
CHECKPOINT = "/api/v1/ingest/session/checkpoint"
PUSH = {"session_id": SESSION, "harness": HARNESS, "lines": ['{"type": "user"}']}


@pytest.fixture(autouse=True, scope="module")
def _init_key_manager(tmp_path_factory):
    """A bad token is checked against the signing keys, which each xdist worker has to load itself."""
    from services.crypto import init_key_manager

    init_key_manager(key_dir=str(tmp_path_factory.mktemp("keys")), key_password=None)


def _user(user_id: uuid.UUID):
    return SimpleNamespace(id=user_id, email=f"{user_id}@example.test", role=UserRole.user, auth_provider="local")


class _FakeCheckpoints:
    """Answers like the checkpoint table: one row per project, user, harness and session."""

    def __init__(self, rows: dict[tuple[str, str, str, str], tuple[int, int]]):
        self.rows = rows
        self.calls: list[tuple[str, str, str, str]] = []

    async def __call__(self, session_id: str, project_id: str, user_id: str, harness: str) -> tuple[int, int]:
        self.calls.append((project_id, user_id, harness, session_id))
        return self.rows.get((project_id, user_id, harness, session_id), (-1, 0))


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    api = FastAPI()
    api.include_router(ingest.router)

    async def no_database():
        yield MagicMock()

    api.dependency_overrides[get_db] = no_database
    return api


@pytest.fixture
def sign_in(app):
    def _sign_in(user_id: uuid.UUID) -> None:
        app.dependency_overrides[get_current_user] = lambda: _user(user_id)

    return _sign_in


@pytest.fixture
def client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def ingest_calls(monkeypatch):
    """Stand in for the storage layer and record what the route asked it to do."""
    calls = SimpleNamespace(
        ingest=AsyncMock(return_value=SimpleNamespace(ingested=0, skipped=0, errors=0)),
        advance=AsyncMock(return_value=(-1, 0)),
    )
    monkeypatch.setattr("services.session_ingest.ingest_session_lines", calls.ingest)
    monkeypatch.setattr("services.session_ingest.advance_session_checkpoint", calls.advance)
    return calls


# ── Anonymous and bad-token callers ──────────────────────────────────────────

BAD_AUTH = [
    pytest.param({}, id="no-header"),
    pytest.param({"Authorization": "Bearer not-a-token"}, id="garbage-token"),
    pytest.param({"Authorization": "Bearer "}, id="empty-token"),
]


@pytest.mark.parametrize("headers", BAD_AUTH)
async def test_ingest_rejects_callers_without_a_valid_token(client, ingest_calls, headers):
    response = await client.post(INGEST, json=PUSH, headers=headers)

    assert response.status_code == 401
    ingest_calls.ingest.assert_not_awaited()
    ingest_calls.advance.assert_not_awaited()


@pytest.mark.parametrize("headers", BAD_AUTH)
async def test_checkpoint_rejects_callers_without_a_valid_token(client, monkeypatch, headers):
    lookup = _FakeCheckpoints({(DEFAULT_PROJECT_ID, str(ALICE), HARNESS, SESSION): (4, 40)})
    monkeypatch.setattr("services.clickhouse.query_session_checkpoint", lookup)

    response = await client.get(CHECKPOINT, params={"session_id": SESSION, "harness": HARNESS}, headers=headers)

    assert response.status_code == 401
    assert lookup.calls == []


# ── One user cannot reach another user's session ─────────────────────────────


async def test_checkpoint_is_looked_up_for_the_caller_and_never_leaks_across_users(client, sign_in, monkeypatch):
    lookup = _FakeCheckpoints({(DEFAULT_PROJECT_ID, str(ALICE), HARNESS, SESSION): (4, 40)})
    monkeypatch.setattr("services.clickhouse.query_session_checkpoint", lookup)
    params = {"session_id": SESSION, "harness": HARNESS}

    sign_in(ALICE)
    alice = await client.get(CHECKPOINT, params=params)
    sign_in(BOB)
    bob = await client.get(CHECKPOINT, params=params)

    assert (alice.json()["acknowledged_line"], alice.json()["acknowledged_offset"]) == (4, 40)
    assert (bob.json()["acknowledged_line"], bob.json()["acknowledged_offset"]) == (-1, 0)
    assert [call[1] for call in lookup.calls] == [str(ALICE), str(BOB)]


async def test_ingest_writes_under_the_caller_even_if_the_body_names_someone_else(client, sign_in, ingest_calls):
    sign_in(BOB)
    body = {**PUSH, "user_id": str(ALICE), "project_id": "someone-elses-project"}

    response = await client.post(INGEST, json=body)

    assert response.status_code == 200
    written = ingest_calls.ingest.await_args.kwargs
    assert written["user_id"] == str(BOB)
    assert written["project_id"] == DEFAULT_PROJECT_ID
    assert ingest_calls.advance.await_args.args == (SESSION, DEFAULT_PROJECT_ID, str(BOB), HARNESS)


# ── The storage queries carry the same scope ─────────────────────────────────


@pytest.fixture
def clickhouse(monkeypatch):
    """Capture the SQL and parameters sent to ClickHouse instead of sending them."""
    reply = MagicMock()
    reply.json.return_value = {"data": []}
    query = AsyncMock(return_value=reply)
    monkeypatch.setattr(clickhouse_client, "_query", query)
    return query


async def test_checkpoint_query_filters_on_project_user_harness_and_session(clickhouse):
    await query_session_checkpoint(SESSION, DEFAULT_PROJECT_ID, str(ALICE), HARNESS)

    sql, params = clickhouse.await_args.args
    for column, placeholder in (
        ("project_id", "pid"),
        ("user_id", "uid"),
        ("harness", "harness"),
        ("session_id", "sid"),
    ):
        assert f"{column} = {{{placeholder}:String}}" in sql
    assert params == {
        "param_pid": DEFAULT_PROJECT_ID,
        "param_uid": str(ALICE),
        "param_harness": HARNESS,
        "param_sid": SESSION,
    }


async def test_checkpoints_for_the_same_session_id_are_stored_per_user(clickhouse):
    await insert_session_checkpoint(SESSION, DEFAULT_PROJECT_ID, str(ALICE), HARNESS, 4, 40)
    await insert_session_checkpoint(SESSION, DEFAULT_PROJECT_ID, str(BOB), HARNESS, 9, 90)

    rows = [json.loads(call.kwargs["data"]) for call in clickhouse.await_args_list]
    assert [(row["user_id"], row["session_id"], row["acknowledged_line"]) for row in rows] == [
        (str(ALICE), SESSION, 4),
        (str(BOB), SESSION, 9),
    ]
