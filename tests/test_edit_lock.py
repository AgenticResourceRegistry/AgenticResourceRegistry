# SPDX-FileCopyrightText: 2026 shivv23 <shivamkumar0423@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Start-edit must refresh the locked version before reading its edit lock."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.routes import prompt as prompt_routes
from models.base import Base
from models.mcp import ListingStatus
from models.prompt import PromptVersion
from models.user import User
from tests import discovery_support as ds


@pytest.mark.asyncio
async def test_populate_existing_refreshes_the_identity_mapped_lock(tmp_path):
    """A stale ORM object must not hide a lock committed by another session."""
    engine = ds.make_engine(f"sqlite+aiosqlite:///{tmp_path / 'edit_lock.db'}")
    sessions = await ds.create_schema(engine)
    try:
        async with sessions() as db:
            owner = await ds.user(db)
            other = await ds.user(db)
            listing = await ds.prompt(db, owner)
            version = await db.get(PromptVersion, listing.latest_version_id)
            version.status = ListingStatus.draft
            version_id, other_id = version.id, other.id
            await db.commit()

        async with sessions() as reader:
            loaded = await reader.get(PromptVersion, version_id)
            assert loaded.is_editing is False
            # End the read transaction without expiring the identity-mapped object.
            await reader.commit()

            async with sessions() as writer:
                row = await writer.get(PromptVersion, version_id)
                row.is_editing = True
                row.editing_by = other_id
                await writer.commit()

            stale = (await reader.execute(select(PromptVersion).where(PromptVersion.id == version_id))).scalar_one()
            assert stale is loaded
            assert stale.is_editing is False

            refreshed = (
                await reader.execute(
                    select(PromptVersion)
                    .where(PromptVersion.id == version_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            assert refreshed is loaded
            assert refreshed.is_editing is True
            assert refreshed.editing_by == other_id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_second_author_cannot_take_a_concurrent_edit_lock(monkeypatch):
    url = os.environ.get("OBSERVAL_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set OBSERVAL_TEST_POSTGRES_URL to an isolated PostgreSQL test database")
    schema = f"edit_lock_{uuid.uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": f"{schema},public"}})
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA "{schema}"'))
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[*ds.TABLES])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            owner = await ds.user(db)
            co_author = await ds.user(db)
            listing = await ds.prompt(db, owner)
            version = await db.get(PromptVersion, listing.latest_version_id)
            version.status = ListingStatus.draft
            listing.co_authors = [str(co_author.id)]
            listing_id, version_id, owner_id, co_author_id = listing.id, version.id, owner.id, co_author.id
            await db.commit()

        first_locked = asyncio.Event()
        allow_first_commit = asyncio.Event()
        second_loaded = asyncio.Event()
        second_finished = asyncio.Event()

        real_commit = prompt_routes.commit_or_name_conflict
        real_editable = prompt_routes.editable_version
        commit_calls = 0
        editable_calls = 0

        async def gated_commit(db, item_type):
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 1:
                # Hold the row lock acquired by the first author's start-edit
                # until the second author has loaded the still-unlocked row.
                first_locked.set()
                await asyncio.wait_for(allow_first_commit.wait(), timeout=10)
            await real_commit(db, item_type)

        async def tracked_editable(db, kind, listing, version_model):
            nonlocal editable_calls
            result = await real_editable(db, kind, listing, version_model)
            editable_calls += 1
            if editable_calls == 2:
                second_loaded.set()
            return result

        monkeypatch.setattr(prompt_routes, "commit_or_name_conflict", gated_commit)
        monkeypatch.setattr(prompt_routes, "editable_version", tracked_editable)

        async def first_author():
            async with sessions() as db:
                user = await db.get(User, owner_id)
                return await prompt_routes.start_edit_prompt(str(listing_id), db, user)

        async def second_author():
            async with sessions() as db:
                user = await db.get(User, co_author_id)
                try:
                    return await prompt_routes.start_edit_prompt(str(listing_id), db, user)
                finally:
                    second_finished.set()

        first = asyncio.create_task(first_author())
        await asyncio.wait_for(first_locked.wait(), timeout=10)
        second = asyncio.create_task(second_author())
        # Wait until the second author has read the version before the first
        # commit, so its identity-mapped object holds the stale unlocked state.
        await asyncio.wait_for(second_loaded.wait(), timeout=10)
        await asyncio.sleep(0.1)
        assert not second_finished.is_set()
        allow_first_commit.set()
        await asyncio.wait_for(first, timeout=20)
        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(second, timeout=20)
        assert exc.value.status_code == 409
        assert second_finished.is_set()
        async with sessions() as db:
            row = await db.get(PromptVersion, version_id)
            assert row.is_editing is True
            assert row.editing_by == owner_id
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()
