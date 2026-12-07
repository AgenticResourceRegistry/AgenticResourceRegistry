# SPDX-FileCopyrightText: 2026 Observal Contributors
# SPDX-License-Identifier: Apache-2.0

"""Opt-in real PostgreSQL races; every case owns and drops its own database."""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = pytest.mark.skipif(
    os.environ.get("OBSERVAL_AUDIT_INTEGRATION") != "1", reason="requires disposable PostgreSQL/Redis"
)


@pytest_asyncio.fixture
async def database(monkeypatch):
    from api.routes.admin import users
    from config import settings
    from models import Base
    from services.redis import close

    url = make_url(settings.DATABASE_URL)
    assert url.host in {"127.0.0.1", "localhost"}
    assert url.database == "observal_priority_test", "Refuse to create/drop databases against a non-fixture URL"
    name = "boundary_test_" + uuid.uuid4().hex
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))  # trusted generated identifier, not user input
    engine = create_async_engine(url.set(database=name))
    events = AsyncMock()
    monkeypatch.setattr(users, "emit_security_event", events)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False), events
    finally:
        await engine.dispose()
        await close()
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        await admin.dispose()


async def _seed(sessions, roles=None):
    from models.user import User, UserRole

    roles = roles or (UserRole.admin, UserRole.super_admin, UserRole.user)
    async with sessions() as db:
        rows = []
        for role in roles:
            suffix = uuid.uuid4().hex[:12]
            row = User(email=f"race-{suffix}@test.invalid", username=f"race-{suffix}", name="Fixture", role=role)
            row.set_password("Fixture-Original-Password9!")
            db.add(row)
            rows.append(row)
        await db.commit()
    return rows


class _Pause:
    def __init__(self, db, point):
        self.db, self.point = db, point
        self.reached, self.release = asyncio.Event(), asyncio.Event()

    def __getattr__(self, name):
        return getattr(self.db, name)

    async def execute(self, statement, *args, **kwargs):
        if self.point == "delete" and statement.is_delete and not self.reached.is_set():
            self.reached.set()
            await self.release.wait()
        return await self.db.execute(statement, *args, **kwargs)

    async def commit(self):
        if self.point == "commit":
            self.reached.set()
            await self.release.wait()
        return await self.db.commit()


async def _call(sessions, operation, target, actor, pause=None):
    from api.routes.admin import users
    from schemas.admin import AdminResetPasswordRequest, UserRoleUpdate

    async with sessions() as db:
        connection = _Pause(db, pause) if pause else db
        if operation == "delete":
            await users.delete_user(target.id, connection, actor)
        elif operation == "role":
            await users.update_user_role(target.id, UserRoleUpdate(role="reviewer"), connection, actor)
        else:
            await users.reset_user_password(
                target.id, AdminResetPasswordRequest(new_password="Fixture-Changed-Password9!"), connection, actor
            )


async def _promotion(sessions, target, actor):
    from api.routes.admin import users
    from schemas.admin import UserRoleUpdate

    async with sessions() as db:
        await users.update_user_role(target.id, UserRoleUpdate(role="super_admin"), db, actor)


async def _lock_waiter(sessions, task):
    for _ in range(60):
        assert not task.done(), "The competing mutation finished while the first still held its transaction"
        async with sessions() as db:
            count = (
                await db.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname=current_database() AND wait_event_type='Lock'"
                    )
                )
            ).scalar_one()
        if count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("No real PostgreSQL lock waiter observed")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["role", "delete", "reset"])
async def test_mutation_first_serializes_promotion(database, operation):
    from api.routes.admin import users
    from models.user import User, UserRole
    from schemas.admin import AdminResetPasswordRequest, UserRoleUpdate

    sessions, _ = database
    admin, super_admin, target = await _seed(sessions)
    async with sessions() as db:
        pause = _Pause(db, "delete" if operation == "delete" else "commit")
        if operation == "delete":
            call = users.delete_user(target.id, pause, admin)
        elif operation == "role":
            call = users.update_user_role(target.id, UserRoleUpdate(role="reviewer"), pause, admin)
        else:
            call = users.reset_user_password(
                target.id, AdminResetPasswordRequest(new_password="Fixture-Changed-Password9!"), pause, admin
            )
        mutation = asyncio.create_task(call)
        promote = None
        try:
            await asyncio.wait_for(pause.reached.wait(), 10)
            promote = asyncio.create_task(_promotion(sessions, target, super_admin))
            await _lock_waiter(sessions, promote)
        finally:
            pause.release.set()
            await asyncio.wait_for(mutation, 15)
        if operation == "delete":
            with pytest.raises(HTTPException) as error:
                await asyncio.wait_for(promote, 15)
            assert error.value.status_code == 404
        else:
            await asyncio.wait_for(promote, 15)
    async with sessions() as db:
        row = await db.get(User, target.id)
        assert (row.deleted_at is not None) is (operation == "delete")
        assert row.role is (UserRole.user if operation == "delete" else UserRole.super_admin)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["role", "delete", "reset"])
async def test_promotion_first_denies_stale_target_without_effects(database, operation):
    from models.user import User

    sessions, events = database
    admin, super_admin, target = await _seed(sessions)
    # The detached target deliberately retains its old role; the routes must reload it.
    await _promotion(sessions, target, super_admin)
    before = events.await_count
    with pytest.raises(HTTPException) as error:
        await _call(sessions, operation, target, admin)
    assert error.value.status_code == 403
    assert events.await_count == before
    async with sessions() as db:
        row = await db.get(User, target.id)
        assert row.deleted_at is None
        assert row.verify_password("Fixture-Original-Password9!")


@pytest.mark.asyncio
async def test_reciprocal_admin_deletion_has_no_deadlock_or_last_admin_loss(database, monkeypatch):
    from api.routes.admin import users
    from models.user import User, UserRole

    sessions, _ = database
    first, second = await _seed(sessions, (UserRole.admin, UserRole.admin))
    reached, release = asyncio.Event(), asyncio.Event()
    original = users.delete_user_account

    async def pause_first(db, target):
        if target.id == second.id:
            reached.set()
            await release.wait()
        await original(db, target)

    monkeypatch.setattr(users, "delete_user_account", pause_first)
    first_call = asyncio.create_task(_call(sessions, "delete", second, first))
    second_call = None
    try:
        await asyncio.wait_for(reached.wait(), 10)
        second_call = asyncio.create_task(_call(sessions, "delete", first, second))
        await _lock_waiter(sessions, second_call)
    finally:
        release.set()
        await asyncio.wait_for(first_call, 15)
    with pytest.raises(HTTPException) as error:
        await asyncio.wait_for(second_call, 15)
    assert error.value.status_code == 403  # actor was deleted while waiting
    async with sessions() as db:
        survivor = await db.get(User, first.id)
        assert survivor.deleted_at is None and survivor.role is UserRole.admin


@pytest.mark.asyncio
async def test_shared_deletion_refreshes_a_target_promoted_since_lookup(database):
    from models.user import User, UserRole
    from services.user_deletion import LastAdminError, delete_user_account

    sessions, _ = database
    (target,) = await _seed(sessions, (UserRole.user,))
    async with sessions() as db:
        stale = await db.get(User, target.id)
        async with sessions() as promoter:
            row = await promoter.get(User, target.id)
            row.role = UserRole.super_admin
            await promoter.commit()
        assert stale.role is UserRole.user
        with pytest.raises(LastAdminError):
            await delete_user_account(db, stale)
        assert stale.role is UserRole.super_admin and stale.deleted_at is None
