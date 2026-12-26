# SPDX-FileCopyrightText: 2026 Steelsector <2384424+Steelsector@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Exercise queued Insights generation through HTTP, the job entry point and report polling."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import URL, Uuid, create_engine, literal
from sqlalchemy.orm import Session, make_transient
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BindParameter


def _result(row=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    result.scalars.return_value.all.return_value = [row] if row is not None else []
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("subject_type", ["agent", "component"])
async def test_generate_report_can_be_polled_until_completed(monkeypatch, tmp_path, subject_type):
    from api import deps
    from api.routes import component_activity, insights
    from jobs.catalog import generate_insight_report
    from models.agent import Agent
    from models.insight_report import InsightReport
    from models.user import UserRole
    from services import dynamic_settings
    from services.insights import batch, component_report, generator
    from services.insights._deps import note_model_used

    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.user)
    agent = SimpleNamespace(id=uuid.uuid4(), name="fixture-agent", created_by=user.id, co_authors=[])
    version = SimpleNamespace(id=uuid.uuid4(), version="1.0.0")
    component_id = uuid.uuid4()
    coverage = {"attribution_state": "observed"}
    metrics = {"total_sessions": 3}
    narrative = {"summary": "Deterministic fixture"}
    content = {"metrics": metrics, "narrative": narrative, "coverage": coverage, "sessions_analyzed": 3}

    # Poll on a separate connection so only committed worker progress is visible.
    url = URL.create("sqlite", database=str(tmp_path / "reports.db"))
    engine = create_engine(url, poolclass=NullPool)
    InsightReport.__table__.create(engine)

    # SQLite's UUID binder needs a UUID object for the string passed by the job.
    def normalize_uuid(expr):
        if isinstance(expr, BindParameter) and isinstance(expr.type, Uuid) and isinstance(expr.value, str):
            return literal(uuid.UUID(expr.value), type_=expr.type)
        return None

    def report_db(session):
        def execute(stmt):
            entity = stmt.column_descriptions[0]["entity"]
            if entity is InsightReport:
                return session.execute(visitors.replacement_traverse(stmt, {}, normalize_uuid))
            return _result(agent if entity is Agent else None)

        db = AsyncMock()
        db.execute.side_effect = execute
        db.commit.side_effect = session.commit
        db.scalar.return_value = user
        return db

    async def read_db():
        with Session(engine) as session:
            yield report_db(session)

    create_db = AsyncMock()

    pool = SimpleNamespace(enqueue_job=AsyncMock())
    monkeypatch.setattr(insights, "_get_arq_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(
        dynamic_settings,
        "get",
        AsyncMock(side_effect={"insights.model_sections": "fixture-model", "insights.api_key": "test-key"}.get),
    )

    if subject_type == "agent":
        base_path = f"/api/v1/insights/agents/{agent.id}"
        monkeypatch.setattr(insights, "_load_agent", AsyncMock(return_value=agent))
        monkeypatch.setattr(insights, "check_listing_visibility_async", AsyncMock(return_value=True))
        monkeypatch.setattr(insights, "_count_insight_sessions", AsyncMock(return_value=3))
        create_db.execute.side_effect = [_result(version), _result(), _result(), _result(), _result()]
    else:
        base_path = f"/api/v1/insights/components/mcp/{component_id}"
        ref = SimpleNamespace(component_version_id=None, qualified_name="fixture/mcp")
        authorize = AsyncMock(return_value=(SimpleNamespace(id=component_id), ref, None))
        monkeypatch.setattr(insights, "_authorize_component", authorize)
        monkeypatch.setattr(component_activity, "_authorize", authorize)
        monkeypatch.setattr(
            insights,
            "activity_summary",
            AsyncMock(
                return_value={"present_sessions": 3, "coverage": SimpleNamespace(model_dump=lambda **_: coverage)}
            ),
        )
        create_db.execute.side_effect = [_result(), _result()]

    app = FastAPI()
    app.include_router(insights.router)
    app.dependency_overrides[deps.get_current_user] = lambda: user
    app.dependency_overrides[deps.get_db] = lambda: create_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        status = await client.get("/api/v1/insights/status")
        assert status.status_code == 200
        assert status.json() == {"available": True, "reason": None}

        with Session(engine, expire_on_commit=False) as session:
            create_db.add = MagicMock(side_effect=session.add)
            create_db.flush.side_effect = session.flush
            create_db.commit.side_effect = session.commit
            created = await client.post(f"{base_path}/generate", json={"period_days": 7})
        assert created.status_code == 200, created.text
        initial = created.json()
        report_id = uuid.UUID(initial["id"])
        detail_path = f"/api/v1/insights/reports/{report_id}"
        assert initial["subject_type"] == subject_type
        assert initial["status"] == "pending"
        assert initial["progress_phase"] == "queued"
        assert initial["progress_percent"] == 0
        assert initial["completed_at"] is None
        pool.enqueue_job.assert_awaited_once_with(
            "generate_insight_report", str(report_id), _job_id=f"insight-report:{report_id}"
        )
        create_db.commit.assert_awaited_once()

        # An unrelated report makes missing or inverted ID and subject filters observable.
        with Session(engine) as session:
            other = deepcopy(session.get(InsightReport, report_id))
            make_transient(other)
            other.id = uuid.uuid4()
            if subject_type == "agent":
                other.agent_id = uuid.uuid4()
            else:
                other.component_id = uuid.uuid4()
            session.add(other)
            session.commit()

        app.dependency_overrides[deps.get_db] = read_db

        async def read_report():
            availability = await client.get("/api/v1/insights/status")
            assert availability.status_code == 200
            assert availability.json() == {"available": True, "reason": None}
            response = await client.get(detail_path)
            assert response.status_code == 200, response.text
            return response.json()

        pending = await read_report()
        assert pending["id"] == initial["id"]
        assert pending["status"] == "pending"
        assert pending["metrics"] is None
        assert pending["narrative"] is None

        @asynccontextmanager
        async def worker_session():
            with Session(engine, expire_on_commit=False) as session:
                yield report_db(session)

        monkeypatch.setattr(batch, "async_session", worker_session)
        monkeypatch.setattr(batch, "_reap_stale_reports", AsyncMock(return_value=0))
        monkeypatch.setattr(batch.inbox, "on_insight_ready", AsyncMock())

        # Only the expensive content calculation is replaced; the real
        # worker runs, records progress, stores the result and commits.
        async def fake_content(*args, **kwargs):
            if subject_type == "agent":
                assert kwargs["agent_id"] == str(agent.id)
                assert kwargs["agent_version"] == version.version
                await kwargs["progress_callback"]("generating_sections", 4, 9, "Generating sections")
            else:
                assert args[0].component_id == component_id
            running = await read_report()
            assert running["status"] == "running"
            assert running["completed_at"] is None
            expected_progress = 44 if subject_type == "agent" else 0
            assert running["progress_percent"] == expected_progress
            note_model_used("fixture-model")
            return content

        generate_content = AsyncMock(side_effect=fake_content)
        if subject_type == "agent":
            monkeypatch.setattr(generator, "generate_report_content", generate_content)
        else:
            monkeypatch.setattr(component_report, "generate_component_content", generate_content)

        queued_name, queued_id = pool.enqueue_job.await_args.args
        assert queued_name == generate_insight_report.__name__
        await generate_insight_report({}, queued_id)
        generate_content.assert_awaited_once()

        completed = await read_report()
        assert completed["id"] == initial["id"]
        assert completed["status"] == "completed", completed["error_message"]
        assert completed["progress_phase"] == "completed"
        assert completed["progress_percent"] == 100
        assert completed["completed_at"] is not None
        assert completed["sessions_analyzed"] == 3
        assert completed["metrics"] == metrics
        assert completed["narrative"] == narrative
        assert completed["llm_model_used"] == "fixture-model"
        assert completed["error_message"] is None
        if subject_type == "agent":
            assert completed["agent_id"] == str(agent.id)
            assert completed["agent_version"] == version.version
        else:
            assert completed["component_id"] == str(component_id)
            assert completed["coverage"] == coverage

        response = await client.get(f"{base_path}/reports")
        assert response.status_code == 200, response.text
        listed = response.json()
        assert len(listed) == 1
        assert listed[0]["id"] == initial["id"]
        assert listed[0]["status"] == "completed"
        assert listed[0]["progress_percent"] == 100
        assert listed[0]["completed_at"] == completed["completed_at"]
        assert listed[0]["sessions_analyzed"] == 3
