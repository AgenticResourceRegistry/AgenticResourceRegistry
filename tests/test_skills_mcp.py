# SPDX-FileCopyrightText: 2026 Hari Srinivasan <harisrini21@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""MCP Skills extension endpoint: catalog, access control, integrity and transport rules."""

from __future__ import annotations

import base64
import hashlib
import json

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, inspect, select, update

import services.dynamic_settings as ds
import services.skills_mcp as skills_mcp
from api.deps import get_db, get_registry_user
from api.ratelimit import limiter
from api.routes import skills_mcp as route
from models.mcp import ListingStatus
from models.skill import SkillListing, SkillVersion
from services.skill_revisions import skill_content_revision
from tests import discovery_support as fx

VERSION = "2026-07-28"
META = {
    "io.modelcontextprotocol/protocolVersion": VERSION,
    "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def md(name: str = "security-review", description: str = "Reviews auth code.", body: str = "# Body\nLook.") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n{body}\n"


@pytest.fixture(autouse=True)
def _no_rate_limits():
    enabled = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = enabled


@pytest_asyncio.fixture()
async def sessions():
    engine = fx.make_engine()
    try:
        yield await fx.create_schema(engine)
    finally:
        await engine.dispose()


def make_app(sessions, user) -> FastAPI:
    app = FastAPI()
    app.include_router(route.router)

    async def db_override():
        async with sessions() as db:
            yield db

    async def user_override():
        return user

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_registry_user] = user_override
    return app


class Rpc:
    def __init__(self, sessions, user):
        self.client = AsyncClient(transport=ASGITransport(app=make_app(sessions, user)), base_url="http://test")
        self._id = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()

    async def call(self, method, params=None, *, headers=None, meta=True, body=None):
        self._id += 1
        params = dict(params or {})
        if meta:
            params["_meta"] = META
        message = body or {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        send = {"MCP-Protocol-Version": VERSION, "Mcp-Method": method} if meta else {}
        if method == "resources/read":
            send["Mcp-Name"] = params.get("uri", "")
        send.update(headers or {})
        send = {k: v for k, v in send.items() if v is not None}
        return await self.client.post("/api/v1/mcp-skills", json=message, headers=send)

    async def result(self, method, params=None, **kw):
        response = await self.call(method, params, **kw)
        assert response.status_code == 200, response.text
        body = response.json()
        assert "error" not in body, body
        return body["result"]

    async def error(self, method, params=None, **kw):
        response = await self.call(method, params, **kw)
        return response.status_code, response.json()["error"]


async def seed_skill(sessions, owner, **kw):
    async with sessions() as db:
        listing = await fx.skill(db, owner, **kw)
        await db.commit()
        return listing.id


async def bind_revision(sessions, listing_id):
    """Record the reviewed revision of a listing's current version, as the review gate does for folders."""
    async with sessions() as db:
        listing = await db.get(SkillListing, listing_id)
        version = listing.latest_version
        await db.execute(
            update(SkillVersion)
            .where(SkillVersion.id == version.id)
            .values(content_revision=skill_content_revision(listing, version))
        )
        await db.commit()


async def make_user(sessions):
    async with sessions() as db:
        row = await fx.user(db)
        await db.commit()
        return row


# ── Catalog ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_discover_declares_the_extension(sessions):
    async with Rpc(sessions, None) as rpc:
        result = await rpc.result("server/discover")
    assert result["supportedVersions"] == ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"]
    assert result["capabilities"]["extensions"]["io.modelcontextprotocol/skills"] == {"directoryRead": True}
    assert "resources" in result["capabilities"]  # the extension requires the resources capability
    assert result["resultType"] == "complete" and result["cacheScope"] == "public"


@pytest.mark.asyncio
async def test_list_serves_only_approved_complete_skills_the_caller_may_see(sessions):
    owner, member, stranger = [await make_user(sessions) for _ in range(3)]
    async with sessions() as db:
        team = await fx.team_with_member(db, member)
        team_id = team.id
        await db.commit()
    await seed_skill(sessions, owner, name="Good", slug="good", content=md("good"))
    await seed_skill(
        sessions, owner, name="Pending", slug="pending", status=ListingStatus.pending, content=md("pending")
    )
    await seed_skill(sessions, owner, name="Git", slug="git", content=None)  # git_fetch: no complete bundle
    await seed_skill(sessions, owner, name="Bare", slug="bare", content="# no frontmatter")
    await seed_skill(sessions, owner, name="NoDesc", slug="nodesc", content="---\nname: nodesc\n---\nbody")
    await seed_skill(sessions, owner, name="BadName", slug="badname", content=md("Bad Name"))
    await seed_skill(sessions, owner, name="Team", slug="team", content=md("team"), is_private=True, team_id=team_id)

    async def names(user):
        async with Rpc(sessions, user) as rpc:
            result = await rpc.result("skills/list")
        return sorted(item["frontmatter"]["name"] for item in result["skills"])

    assert await names(stranger) == ["good"]
    assert await names(None) == ["good"]
    assert await names(member) == ["good", "team"]


@pytest.mark.asyncio
async def test_entry_manifest_is_complete_and_matches_the_bytes_that_are_read(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="Review", slug="review", content=md("security-review"))
    binary = bytes(range(256))
    async with sessions() as db:
        await db.execute(
            update(SkillVersion)
            .where(SkillVersion.listing_id == listing_id)
            .values(
                script_filename="check.sh",
                script_content="#!/bin/sh\necho ok\n",
                extra_files=[
                    {"path": "references/guide.md", "content": "# Guide\n", "encoding": "utf-8", "executable": False},
                    {"path": "assets/logo.bin", "content": base64.b64encode(binary).decode(), "encoding": "base64"},
                    {"path": "references/a b#1.md", "content": "odd name", "encoding": "utf-8"},
                ],
            )
        )
        await db.commit()
    await bind_revision(sessions, listing_id)
    async with Rpc(sessions, None) as rpc:
        skill = (await rpc.result("skills/list"))["skills"][0]
        assert skill["uri"] == "skill://acme/review/security-review/SKILL.md"  # final segment == frontmatter name
        assert skill["frontmatter"] == {"name": "security-review", "description": "Reviews auth code."}
        listed = {item["uri"] for item in skill["resources"]}
        assert listed == {
            "skill://acme/review/security-review/SKILL.md",
            "skill://acme/review/security-review/scripts/check.sh",
            "skill://acme/review/security-review/references/guide.md",
            "skill://acme/review/security-review/assets/logo.bin",
            "skill://acme/review/security-review/references/a%20b%231.md",
        }
        assert skill["resources"][0]["uri"] <= skill["resources"][-1]["uri"]
        for item in skill["resources"]:
            contents = (await rpc.result("resources/read", {"uri": item["uri"]}))["contents"][0]
            raw = base64.b64decode(contents["blob"]) if "blob" in contents else contents["text"].encode()
            assert len(raw) == item["size"]
            assert item["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
        # the same file named with a raw "#" is a URI with a fragment, not that file
        status, error = await rpc.error(
            "resources/read", {"uri": "skill://acme/review/security-review/references/a b#1.md"}
        )
        assert (status, error["code"]) == (200, -32602)
        blob = await rpc.result("resources/read", {"uri": "skill://acme/review/security-review/assets/logo.bin"})
        assert base64.b64decode(blob["contents"][0]["blob"]) == binary
        got = await rpc.result("skills/get", {"uri": skill["uri"]})
        assert got["skill"] == skill
        assert got["ttlMs"] > 0 and got["cacheScope"] == "private"


@pytest.mark.asyncio
async def test_yaml_dates_and_extra_fields_pass_through_as_json(sessions):
    owner = await make_user(sessions)
    content = "---\nname: dated\ndescription: d\nlicense: Apache-2.0\nreleased: 2026-01-02\nmetadata:\n  team: platform\nx-extra:\n  a: [1, 2]\n---\nx"
    await seed_skill(sessions, owner, name="Dated", slug="dated", content=content)
    async with Rpc(sessions, None) as rpc:
        fm = (await rpc.result("skills/list"))["skills"][0]["frontmatter"]
    assert fm == {
        "name": "dated",
        "description": "d",
        "license": "Apache-2.0",
        "released": "2026-01-02",
        "metadata": {"team": "platform"},
        "x-extra": {"a": [1, 2]},
    }


@pytest.mark.asyncio
async def test_serves_the_newest_approved_version_not_a_newer_pending_one(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(
        sessions, owner, name="Rel", slug="rel", version="1.0.0", content=md("rel", body="v1")
    )
    async with sessions() as db:
        from models.skill import SkillListing

        listing = await db.get(SkillListing, listing_id)
        await fx.add_skill_version(
            db, listing, owner, version="1.1.0", status=ListingStatus.pending, content=md("rel", body="v2-unreviewed")
        )
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        skill = (await rpc.result("skills/list"))["skills"][0]
        text = (await rpc.result("resources/read", {"uri": skill["uri"]}))["contents"][0]["text"]
    assert "v1" in text and "unreviewed" not in text
    assert skill["_meta"]["io.observal/version"] == "1.0.0"


@pytest.mark.asyncio
async def test_new_release_changes_the_digest_so_stale_entries_are_detectable(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(
        sessions, owner, name="Rel", slug="rel", version="1.0.0", content=md("rel", body="one")
    )
    async with Rpc(sessions, None) as rpc:
        before = (await rpc.result("skills/list"))["skills"][0]
    async with sessions() as db:
        from models.skill import SkillListing

        listing = await db.get(SkillListing, listing_id)
        await fx.add_skill_version(
            db, listing, owner, version="1.0.1", status=ListingStatus.approved, content=md("rel", body="two")
        )
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        after = (await rpc.result("skills/get", {"uri": before["uri"]}))["skill"]
    assert before["uri"] == after["uri"]
    assert before["resources"][0]["digest"] != after["resources"][0]["digest"]


@pytest.mark.asyncio
async def test_global_review_hold_and_archived_listings_are_not_served(sessions):
    owner = await make_user(sessions)
    held = await seed_skill(sessions, owner, name="Held", slug="held", content=md("held"))
    archived = await seed_skill(sessions, owner, name="Arch", slug="arch", content=md("arch"))
    async with sessions() as db:
        await db.execute(
            update(SkillVersion).where(SkillVersion.listing_id == held).values(requires_global_review=True)
        )
        await db.execute(
            update(SkillVersion).where(SkillVersion.listing_id == archived).values(status=ListingStatus.archived)
        )
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        assert (await rpc.result("skills/list"))["skills"] == []


@pytest.mark.asyncio
async def test_registry_slug_and_frontmatter_name_may_differ_and_names_may_repeat(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="One", slug="one", content=md("shared"))
    await seed_skill(sessions, owner, name="Two", slug="two", content=md("shared"))
    async with Rpc(sessions, None) as rpc:
        uris = sorted(item["uri"] for item in (await rpc.result("skills/list"))["skills"])
    assert uris == ["skill://acme/one/shared/SKILL.md", "skill://acme/two/shared/SKILL.md"]


# ── Access control on direct reads ───────────────────────────────────────


@pytest.mark.asyncio
async def test_hidden_and_missing_skills_are_indistinguishable(sessions):
    owner, stranger = await make_user(sessions), await make_user(sessions)
    await seed_skill(sessions, owner, name="Mine", slug="mine", content=md("mine"), is_private=True)
    await seed_skill(sessions, owner, name="Pend", slug="pend", status=ListingStatus.pending, content=md("pend"))
    uri = "skill://acme/mine/mine/SKILL.md"
    async with Rpc(sessions, stranger) as rpc:
        results = []
        for method, target in (
            ("skills/get", uri),
            ("resources/read", uri),
            ("resources/directory/read", "skill://acme/mine/mine"),
        ):
            status, error = await rpc.error(method, {"uri": target})
            assert status == 200 and error["code"] == -32602
            results.append(error["message"].replace(target, "X"))
        outcomes = []
        for target in (uri, "skill://acme/none/none/SKILL.md", "skill://acme/pend/pend/SKILL.md"):
            response = await rpc.call("skills/get", {"uri": target})
            body = response.json()
            body.pop("id")  # the request id is the test's own counter, not a server answer
            outcomes.append((response.status_code, json.loads(json.dumps(body).replace(target, "X"))))
        # hidden (private, not yours), missing and pending are the same answer, byte for byte
        assert outcomes[0][1]["error"]["code"] == -32602
        assert outcomes[0] == outcomes[1] == outcomes[2]
    assert len(set(results)) == 1


@pytest.mark.asyncio
async def test_guest_without_public_registry_is_rejected_by_the_real_auth_dependency(sessions, monkeypatch):
    async def deny(key, default=None):
        return False

    monkeypatch.setattr(ds, "get_bool", deny)
    app = FastAPI()
    app.include_router(route.router)

    async def db_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = db_override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/mcp-skills",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
        )
    assert response.status_code == 401


# ── resources/read, directories, pagination ──────────────────────────────


@pytest.mark.asyncio
async def test_unlisted_and_malformed_reads_fail_with_invalid_params(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    base = "skill://acme/s/s"
    async with Rpc(sessions, None) as rpc:
        for uri in (
            f"{base}/missing.md",
            f"{base}/",
            f"{base}/../x",
            "skill://acme/s",
            "https://x/y",
            f"{base}/SKILL.md/x",
        ):
            status, error = await rpc.error("resources/read", {"uri": uri})
            assert status == 200 and error["code"] == -32602, uri
        status, error = await rpc.error("skills/get", {"uri": f"{base}/references/x.md"})
        assert error["code"] == -32602
        status, error = await rpc.error("skills/get", {"uri": 5})
        assert error["code"] == -32602


@pytest.mark.asyncio
async def test_directory_read_lists_direct_children_only(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    async with sessions() as db:
        await db.execute(
            update(SkillVersion)
            .where(SkillVersion.listing_id == listing_id)
            .values(
                extra_files=[
                    {"path": "templates/a.md", "content": "a"},
                    {"path": "templates/deep/b.md", "content": "b"},
                ]
            )
        )
        await db.commit()
    await bind_revision(sessions, listing_id)
    async with Rpc(sessions, None) as rpc:
        root = (await rpc.result("resources/directory/read", {"uri": "skill://acme/s/s"}))["resources"]
        assert [(r["name"], r["mimeType"]) for r in root] == [
            ("s", "text/markdown"),  # a SKILL.md resource is named by the skill's frontmatter name
            ("templates", "inode/directory"),
        ]
        templates = (await rpc.result("resources/directory/read", {"uri": "skill://acme/s/s/templates"}))["resources"]
        assert [(r["name"], r["mimeType"]) for r in templates] == [
            ("a.md", "text/markdown"),
            ("deep", "inode/directory"),
        ]
        for target in ("skill://acme/s/s/SKILL.md", "skill://acme/s/s/nothing"):
            _, error = await rpc.error("resources/directory/read", {"uri": target})
            assert error["code"] == -32602


@pytest.mark.asyncio
async def test_pagination_covers_every_skill_once(sessions, monkeypatch):
    monkeypatch.setattr(skills_mcp, "PAGE_SIZE", 2)
    monkeypatch.setattr(skills_mcp, "SCAN_BATCH", 2)
    owner = await make_user(sessions)
    for index in range(5):
        await seed_skill(sessions, owner, name=f"S{index}", slug=f"s{index}", content=md(f"s{index}"))
    await seed_skill(sessions, owner, name="Skip", slug="s2b", status=ListingStatus.pending, content=md("skip"))
    seen, cursor, pages, cursors = [], None, 0, set()
    async with Rpc(sessions, None) as rpc:
        while True:
            result = await rpc.result("skills/list", {"cursor": cursor} if cursor else {})
            seen += [item["frontmatter"]["name"] for item in result["skills"]]
            pages += 1
            cursor = result.get("nextCursor")
            if not cursor:
                break
            assert cursor not in cursors, "a repeated cursor would page forever"
            cursors.add(cursor)
            assert pages <= 10, "pagination did not terminate"
        assert pages >= 3
        _, error = await rpc.error("skills/list", {"cursor": "!!!"})
        assert error["code"] == -32602
    assert seen == ["s0", "s1", "s2", "s3", "s4"]


@pytest.mark.asyncio
async def test_resources_list_exposes_skill_documents(sessions):
    owner = await make_user(sessions)
    content = md("s", description="Does s.")
    await seed_skill(sessions, owner, name="S", slug="s", content=content)
    async with Rpc(sessions, None) as rpc:
        resources = (await rpc.result("resources/list"))["resources"]
    assert resources == [
        {
            "uri": "skill://acme/s/s/SKILL.md",
            "name": "s",
            "mimeType": "text/markdown",
            "size": len(content.encode("utf-8")),
            "description": "Does s.",
        }
    ]


# ── Transport and protocol rules ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_modern_request_header_validation(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    uri = "skill://acme/s/s/SKILL.md"
    async with Rpc(sessions, None) as rpc:
        for headers in (
            {"MCP-Protocol-Version": None},
            {"MCP-Protocol-Version": "2025-11-25"},
            {"Mcp-Method": None},
            {"Mcp-Method": "skills/get"},
        ):
            status, error = await rpc.error("skills/list", headers=headers)
            assert (status, error["code"]) == (400, -32020), headers
        for name in (None, "skill://acme/other"):
            status, error = await rpc.error("resources/read", {"uri": uri}, headers={"Mcp-Name": name})
            assert (status, error["code"]) == (400, -32020)
        encoded = "=?base64?" + base64.b64encode(uri.encode()).decode() + "?="
        assert (await rpc.result("resources/read", {"uri": uri}, headers={"Mcp-Name": encoded}))["contents"]
        _, error = await rpc.error("resources/read", {"uri": uri}, headers={"Mcp-Name": "=?base64?!!?="})
        assert error["code"] == -32020


@pytest.mark.asyncio
async def test_unsupported_protocol_version_names_what_is_supported(sessions):
    async with Rpc(sessions, None) as rpc:
        params = {"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}
        response = await rpc.call("skills/list", params, meta=False, headers={"MCP-Protocol-Version": "1900-01-01"})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == -32022
    assert error["data"] == {
        "supported": ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"],
        "requested": "1900-01-01",
    }


@pytest.mark.asyncio
async def test_unknown_method_and_modern_initialize_are_404(sessions):
    async with Rpc(sessions, None) as rpc:
        for method in ("tools/list", "initialize", "ping"):  # ping was removed in 2026-07-28
            status, error = await rpc.error(method)
            assert (status, error["code"]) == (404, -32601)


@pytest.mark.asyncio
async def test_legacy_initialize_handshake_is_served_statelessly(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    async with Rpc(sessions, None) as rpc:
        init = await rpc.result(
            "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {}}, meta=False
        )
        assert init["protocolVersion"] == "2025-11-25"
        assert "io.modelcontextprotocol/skills" in init["capabilities"]["extensions"]
        older = await rpc.result("initialize", {"protocolVersion": "1999-01-01"}, meta=False)
        assert older["protocolVersion"] == "2025-11-25"
        note = await rpc.client.post(
            "/api/v1/mcp-skills", json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        assert note.status_code == 202 and note.content == b""
        legacy_read = await rpc.result("resources/read", {"uri": "skill://acme/s/s/SKILL.md"}, meta=False)
        assert "resultType" not in legacy_read and legacy_read["contents"][0]["text"].startswith("---")
        skills = await rpc.result("skills/list", meta=False)
        assert [s["frontmatter"]["name"] for s in skills["skills"]] == ["s"]
        assert (await rpc.result("ping", meta=False)) == {}
        # a request claiming the modern revision without the required metadata is malformed, not a mismatch
        response = await rpc.call("skills/list", meta=False, headers={"MCP-Protocol-Version": VERSION})
        assert response.status_code == 400 and response.json()["error"]["code"] == -32602
        no_version = await rpc.client.post(
            "/api/v1/mcp-skills",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "skills/list",
                "params": {"_meta": {"io.modelcontextprotocol/clientCapabilities": {}}},
            },
            headers={"MCP-Protocol-Version": VERSION, "Mcp-Method": "skills/list"},
        )
        assert no_version.status_code == 400 and no_version.json()["error"]["code"] == -32602
        # whereas a body that declares a version its header disagrees with is a header mismatch
        disagree = await rpc.call("skills/list", headers={"MCP-Protocol-Version": "2025-11-25"})
        assert disagree.status_code == 400 and disagree.json()["error"]["code"] == -32020


@pytest.mark.asyncio
async def test_malformed_input_is_rejected_cleanly(sessions):
    async with Rpc(sessions, None) as rpc:
        raw = await rpc.client.post(
            "/api/v1/mcp-skills", content=b"{nope", headers={"content-type": "application/json"}
        )
        assert raw.status_code == 400 and raw.json()["error"]["code"] == -32700
        for body in ([], {"jsonrpc": "1.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 1}):
            response = await rpc.client.post("/api/v1/mcp-skills", json=body)
            assert response.status_code == 400 and response.json()["error"]["code"] == -32600
        response = await rpc.client.post("/api/v1/mcp-skills", json={"jsonrpc": "2.0", "id": True, "method": "ping"})
        assert response.status_code == 400
        response = await rpc.client.post(
            "/api/v1/mcp-skills", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}
        )
        assert response.json()["error"]["code"] == -32602
        big = await rpc.client.post(
            "/api/v1/mcp-skills",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * (route.MAX_BODY_BYTES + 1)}},
        )
        assert big.status_code == 413


@pytest.mark.asyncio
async def test_get_and_delete_are_405_and_foreign_origins_are_403(sessions, monkeypatch):
    async def no_public_url(key, default=None):
        return None

    monkeypatch.setattr(ds, "get", no_public_url)  # no settings backend, no inherited allow-list
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    async with Rpc(sessions, None) as rpc:
        for verb in ("GET", "DELETE"):
            response = await rpc.client.request(verb, "/api/v1/mcp-skills")
            assert response.status_code == 405 and response.headers["allow"] == "POST"
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
        evil = await rpc.client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": "https://evil.example"})
        assert evil.status_code == 403
        # Host is client-controlled, so an Origin that merely matches it is not trusted.
        rebinding = await rpc.client.post(
            "/api/v1/mcp-skills", json=ping, headers={"Host": "attacker.example", "Origin": "http://attacker.example"}
        )
        assert rebinding.status_code == 403
        absent = await rpc.client.post("/api/v1/mcp-skills", json=ping)
        assert absent.status_code == 200
        assert absent.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_configured_origins_are_allowed(sessions, monkeypatch):
    async def fake_get(key, default=None):
        return "https://registry.example.com/" if key == "deployment.public_url" else default

    monkeypatch.setattr(ds, "get", fake_get)
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://app.example.com")
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    async with Rpc(sessions, None) as rpc:
        for origin, expected in (
            ("https://app.example.com", 200),
            ("https://registry.example.com", 200),
            ("http://registry.example.com", 403),
            ("https://registry.example.com.evil.example", 403),
        ):
            response = await rpc.client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": origin})
            assert response.status_code == expected, origin


@pytest.mark.asyncio
async def test_origin_check_fails_closed_when_settings_are_unavailable(sessions, monkeypatch):
    async def broken(key, default=None):
        raise RuntimeError("settings down")

    monkeypatch.setattr(ds, "get", broken)
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)  # an inherited allow-list would answer before settings
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    async with Rpc(sessions, None) as rpc:
        response = await rpc.client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": "http://test"})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_hostile_frontmatter_skips_that_skill_and_keeps_the_catalog_working(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="Good", slug="good", content=md("good"))
    cyclic = "---\nname: cyclic\ndescription: d\nextra: &loop [*loop]\n---\nx"
    levels = ["l0: &a0 [x, x, x, x, x, x, x, x, x, x]"] + [
        f"l{i}: &a{i} [{', '.join(f'*a{i - 1}' for _ in range(10))}]" for i in range(1, 8)
    ]
    exploding = "---\nname: boom\ndescription: d\n" + "\n".join(levels) + "\n---\nx"
    nested = "---\nname: deep\ndescription: d\nx: " + "[" * 3000 + "]" * 3000 + "\n---\nx"
    await seed_skill(sessions, owner, name="Cyclic", slug="cyclic", content=cyclic)
    await seed_skill(sessions, owner, name="Boom", slug="boom", content=exploding)
    await seed_skill(sessions, owner, name="Deep", slug="deep", content=nested)
    async with Rpc(sessions, None) as rpc:
        names = [s["frontmatter"]["name"] for s in (await rpc.result("skills/list"))["skills"]]
        _, error = await rpc.error("skills/get", {"uri": "skill://acme/cyclic/cyclic/SKILL.md"})
    assert names == ["good"]
    assert error["code"] == -32602


def test_shared_but_acyclic_yaml_references_are_still_representable():
    shared = ["a", "b"]
    assert skills_mcp._json_safe({"one": shared, "two": shared}) == {"one": ["a", "b"], "two": ["a", "b"]}


@pytest.mark.asyncio
async def test_prerelease_only_listings_are_not_served(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="Beta", slug="beta", version="1.0.0-beta.1", content=md("beta"))
    await seed_skill(sessions, owner, name="Stable", slug="stable", version="1.0.0", content=md("stable"))
    async with Rpc(sessions, None) as rpc:
        names = [s["frontmatter"]["name"] for s in (await rpc.result("skills/list"))["skills"]]
        _, error = await rpc.error("skills/get", {"uri": "skill://acme/beta/beta/SKILL.md"})
    assert names == ["stable"] and error["code"] == -32602


def test_route_is_registered_with_the_application():
    import routes

    assert route.router in routes.REST_ROUTERS


# ── Review revision, memory use and request hardening ────────────────────


@pytest.mark.asyncio
async def test_resource_bearing_release_without_a_bound_review_revision_is_not_served(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    async with sessions() as db:
        await db.execute(
            update(SkillVersion)
            .where(SkillVersion.listing_id == listing_id)
            .values(extra_files=[{"path": "references/a.md", "content": "a"}])
        )
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        assert (await rpc.result("skills/list"))["skills"] == []
        _, error = await rpc.error("skills/get", {"uri": "skill://acme/s/s/SKILL.md"})
        assert error["code"] == -32602
    await bind_revision(sessions, listing_id)
    async with Rpc(sessions, None) as rpc:
        assert len((await rpc.result("skills/list"))["skills"]) == 1


@pytest.mark.asyncio
async def test_files_changed_after_review_are_not_served(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    async with sessions() as db:
        await db.execute(
            update(SkillVersion)
            .where(SkillVersion.listing_id == listing_id)
            .values(extra_files=[{"path": "references/a.md", "content": "reviewed"}])
        )
        await db.commit()
    await bind_revision(sessions, listing_id)
    async with sessions() as db:
        await db.execute(
            update(SkillVersion)
            .where(SkillVersion.listing_id == listing_id)
            .values(extra_files=[{"path": "references/a.md", "content": "swapped after review"}])
        )
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        assert (await rpc.result("skills/list"))["skills"] == []
        _, error = await rpc.error("resources/read", {"uri": "skill://acme/s/s/references/a.md"})
        assert error["code"] == -32602


@pytest.mark.asyncio
async def test_only_the_served_versions_file_bodies_are_loaded(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", version="1.0.0", content=md("s", body="one"))
    async with sessions() as db:
        listing = await db.get(SkillListing, listing_id)
        for index in range(2, 6):
            await fx.add_skill_version(
                db,
                listing,
                owner,
                version=f"1.{index}.0",
                status=ListingStatus.approved,
                content=md("s", body=str(index)),
            )
        await db.commit()
    async with sessions() as db:
        versions = (await db.execute(select(SkillVersion).where(SkillVersion.listing_id == listing_id))).scalars().all()
        selected = next(v for v in versions if v.version == "1.5.0")
        others = {v.id.hex for v in versions if v.id != selected.id}
        selected_hex = selected.id.hex
    captured: list[tuple[str, str]] = []
    engine = sessions.kw["bind"].sync_engine

    def listener(conn, cursor, statement, parameters, *rest):
        captured.append((statement, repr(parameters)))

    event.listen(engine, "before_cursor_execute", listener)
    try:
        async with Rpc(sessions, None) as rpc:
            await rpc.result("skills/list")
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    body_columns = ("skill_md_content", "script_content", "extra_files")
    loads = [(sql, params) for sql, params in captured if any(column in sql for column in body_columns)]
    # exactly one statement reads any file-body column, and it is constrained to the served version's id
    assert len(loads) == 1
    sql, params = loads[0]
    assert "skill_versions.id" in sql and selected_hex in params
    assert not any(other in params for other in others)


@pytest.mark.asyncio
async def test_configured_origin_comparison_normalizes_default_ports_and_case(sessions, monkeypatch):
    async def fake_get(key, default=None):
        return "HTTPS://Registry.Example.com:443/base" if key == "deployment.public_url" else default

    monkeypatch.setattr(ds, "get", fake_get)
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000")
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    async with Rpc(sessions, None) as rpc:
        for origin, expected in (
            ("https://registry.example.com", 200),
            ("https://registry.example.com:443", 200),
            ("http://localhost:3000", 200),
            ("https://registry.example.com:8443", 403),
            ("null", 403),
            ("not a url", 403),
            ("file:///etc/passwd", 403),
        ):
            response = await rpc.client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": origin})
            assert response.status_code == expected, origin


@pytest.mark.asyncio
async def test_oversize_chunked_bodies_are_cut_off_without_a_content_length(sessions):
    async def chunks():
        for _ in range(8):
            yield b" " * (route.MAX_BODY_BYTES // 4)

    async with Rpc(sessions, None) as rpc:
        response = await rpc.client.post(
            "/api/v1/mcp-skills", content=chunks(), headers={"content-type": "application/json"}
        )
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_nonstandard_json_constants_are_a_parse_error_not_a_server_error(sessions):
    body = (
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":NaN}}}'
    )
    async with Rpc(sessions, None) as rpc:
        response = await rpc.client.post(
            "/api/v1/mcp-skills", content=body, headers={"content-type": "application/json"}
        )
    assert response.status_code == 400 and response.json()["error"]["code"] == -32700


@pytest.mark.asyncio
async def test_header_only_unsupported_version_is_rejected_and_supported_legacy_ones_are_not(sessions):
    async with Rpc(sessions, None) as rpc:
        for version in ("1900-01-01", "2030-01-01"):
            response = await rpc.call("ping", meta=False, headers={"MCP-Protocol-Version": version})
            assert response.status_code == 400
            error = response.json()["error"]
            assert error["code"] == -32022 and error["data"]["requested"] == version
            assert "2026-07-28" in error["data"]["supported"] and "2025-11-25" in error["data"]["supported"]
        for version in ("2025-11-25", "2025-06-18", "2025-03-26", None):
            headers = {"MCP-Protocol-Version": version}
            assert (await rpc.result("ping", meta=False, headers=headers)) == {}


def test_listing_reads_take_a_share_lock_before_versions_are_loaded():
    from sqlalchemy.dialects import postgresql

    guest = skills_mcp._locked_listings(None).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = str(guest)
    assert "FOR SHARE OF skill_listings" in sql
    # the guest filter is in the WHERE clause (not merely a projected column) and ahead of the lock
    flat = " ".join(sql.split())
    where = flat.split(" WHERE ", 1)[1].split(" FOR SHARE", 1)[0]
    assert where.strip() == "skill_listings.is_private = false"


@pytest.mark.asyncio
async def test_a_newer_git_release_does_not_hide_an_older_approved_direct_release(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", version="1.0.0", content=md("s", body="direct"))
    async with sessions() as db:
        listing = await db.get(SkillListing, listing_id)
        await fx.add_skill_version(db, listing, owner, version="1.1.0", status=ListingStatus.approved, content=None)
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        skill = (await rpc.result("skills/list"))["skills"][0]
        text = (await rpc.result("resources/read", {"uri": skill["uri"]}))["contents"][0]["text"]
    assert skill["_meta"]["io.observal/version"] == "1.0.0" and "direct" in text


@pytest.mark.asyncio
async def test_an_archived_listing_stays_hidden_even_when_its_newest_release_is_git_sourced(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", version="1.0.0", content=md("s"))
    async with sessions() as db:
        listing = await db.get(SkillListing, listing_id)
        await fx.add_skill_version(db, listing, owner, version="1.1.0", status=ListingStatus.archived, content=None)
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        assert (await rpc.result("skills/list"))["skills"] == []


@pytest.mark.asyncio
async def test_authored_frontmatter_rules_apply_at_the_mcp_boundary(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="Ok", slug="ok", content=md("ok"))
    await seed_skill(sessions, owner, name="Long", slug="long", content=md("long", description="d" * 1025))
    await seed_skill(
        sessions,
        owner,
        name="Meta",
        slug="meta",
        content="---\nname: meta\ndescription: d\nmetadata:\n  a: [1, 2]\n---\nx",
    )
    await seed_skill(
        sessions,
        owner,
        name="Edge",
        slug="edge",
        content=md("edge", description="d" * 1024),
    )
    async with Rpc(sessions, None) as rpc:
        names = sorted(s["frontmatter"]["name"] for s in (await rpc.result("skills/list"))["skills"])
    assert names == ["edge", "ok"]


@pytest.mark.asyncio
async def test_catalog_pages_release_file_bodies_after_projecting_each_entry(sessions, monkeypatch):
    owner = await make_user(sessions)
    for index in range(3):
        await seed_skill(sessions, owner, name=f"S{index}", slug=f"s{index}", content=md(f"s{index}"))
    served_versions = []
    real_build = skills_mcp.build_entry
    body_columns = {"skill_md_content", "script_content", "extra_files"}

    async def spying(db, listing):
        if served_versions:
            # the previous entry's bodies must already be released, not held until the page ends
            assert body_columns <= inspect(served_versions[-1]).unloaded
        entry = await real_build(db, listing)
        if entry is not None:
            served_versions.append(entry.version)
        return entry

    monkeypatch.setattr(skills_mcp, "build_entry", spying)
    async with Rpc(sessions, None) as rpc:
        skills = (await rpc.result("skills/list"))["skills"]
    assert len(skills) == len(served_versions) == 3
    for version in served_versions:
        # the body columns were loaded to build the entry, then expired once its metadata was projected
        assert {"skill_md_content", "script_content", "extra_files"} <= inspect(version).unloaded


@pytest.mark.asyncio
async def test_modern_requests_must_carry_client_capabilities_and_a_string_version(sessions):
    async with Rpc(sessions, None) as rpc:
        bare = {"io.modelcontextprotocol/protocolVersion": VERSION}
        response = await rpc.client.post(
            "/api/v1/mcp-skills",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": bare}},
            headers={"MCP-Protocol-Version": VERSION, "Mcp-Method": "ping"},
        )
        assert response.status_code == 400 and response.json()["error"]["code"] == -32602
        not_object = {**bare, "io.modelcontextprotocol/clientCapabilities": []}
        response = await rpc.client.post(
            "/api/v1/mcp-skills",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": not_object}},
            headers={"MCP-Protocol-Version": VERSION, "Mcp-Method": "ping"},
        )
        assert response.status_code == 400
        for bad in (5, 1.5, None, ["x"], {"a": 1}):
            meta = {"io.modelcontextprotocol/protocolVersion": bad, "io.modelcontextprotocol/clientCapabilities": {}}
            response = await rpc.client.post(
                "/api/v1/mcp-skills",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": meta}},
            )
            assert response.status_code == 400 and response.json()["error"]["code"] == -32602
        assert "supportedVersions" in await rpc.result("server/discover")  # empty capabilities object is fine


@pytest.mark.asyncio
async def test_numeric_overflow_is_a_parse_error_not_a_500(sessions):
    bodies = [
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":1e999}}}',
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":-1e999}}',
    ]
    async with Rpc(sessions, None) as rpc:
        for body in bodies:
            response = await rpc.client.post(
                "/api/v1/mcp-skills", content=body, headers={"content-type": "application/json"}
            )
            assert response.status_code == 400 and response.json()["error"]["code"] == -32700
        ok = await rpc.client.post(
            "/api/v1/mcp-skills", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": 1.5e3}}
        )
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_pathologically_nested_bodies_never_crash_the_endpoint(sessions):
    # The decoder's nesting limit differs between Python versions: some raise RecursionError, some cope.
    # Either way the answer must be a controlled JSON-RPC reply and the endpoint must keep working.
    deep = b"[" * 120_000 + b"]" * 120_000  # under the 256 KiB cap
    async with Rpc(sessions, None) as rpc:
        response = await rpc.client.post(
            "/api/v1/mcp-skills",
            content=b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":' + deep + b"}}",
            headers={"content-type": "application/json"},
        )
        assert response.status_code in (200, 400)
        body = response.json()
        assert body.get("result") == {} or body["error"]["code"] == -32700
        assert "supportedVersions" in (await rpc.result("server/discover"))


@pytest.mark.asyncio
async def test_a_decoder_recursion_error_is_a_parse_error(sessions, monkeypatch):
    # Simulated, so the RecursionError branch is covered on every interpreter and platform.
    real_loads = json.loads

    def loads(data, *args, **kwargs):
        if isinstance(data, (bytes, bytearray)) and b"__deep__" in data:
            raise RecursionError
        return real_loads(data, *args, **kwargs)

    monkeypatch.setattr(route.json, "loads", loads)
    async with Rpc(sessions, None) as rpc:
        response = await rpc.client.post(
            "/api/v1/mcp-skills",
            content=b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"__deep__":1}}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 400 and response.json()["error"]["code"] == -32700
        assert "supportedVersions" in (await rpc.result("server/discover"))


@pytest.mark.asyncio
async def test_unpaired_surrogates_are_rejected_but_valid_unicode_ids_are_echoed(sessions):
    async with Rpc(sessions, None) as rpc:
        bad = await rpc.client.post(
            "/api/v1/mcp-skills",
            content=b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}',
            headers={"content-type": "application/json"},
        )
        assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700
        paired = await rpc.client.post(
            "/api/v1/mcp-skills",
            content=b'{"jsonrpc":"2.0","id":"\\ud83d\\ude00","method":"ping"}',
            headers={"content-type": "application/json"},
        )
        assert paired.status_code == 200 and paired.json()["id"] == "\U0001f600"


def test_an_explicit_port_zero_is_not_the_default_port():
    normalize = route._normalized_origin
    assert normalize("https://registry.example.com:0") != normalize("https://registry.example.com")
    assert normalize("https://registry.example.com:443") == normalize("https://registry.example.com")
    assert normalize("http://registry.example.com:80") == normalize("http://registry.example.com")
    assert normalize("https://registry.example.com:0")[2] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("public_url", "origin", "expected"),
    [
        # a local deployment (no public URL) accepts loopback origins, as the local-server guidance expects
        (None, "http://localhost:8088", 200),
        (None, "http://127.0.0.1:5173", 200),
        (None, "http://[::1]:3000", 200),
        (None, "https://localhost:8088", 403),
        (None, "http://localhost.evil.example", 403),
        (None, "http://127.0.0.1.evil.example:80", 403),
        (None, "https://evil.example", 403),
        # a loopback public URL is also a local deployment
        ("http://localhost:8000", "http://127.0.0.1:9000", 200),
        # a public deployment never trusts loopback origins
        ("https://registry.example.com", "http://localhost:8088", 403),
        ("https://registry.example.com", "http://127.0.0.1:8088", 403),
        ("https://registry.example.com", "https://registry.example.com", 200),
    ],
)
async def test_loopback_origins_are_accepted_only_by_local_deployments(
    sessions, monkeypatch, public_url, origin, expected
):
    async def fake_get(key, default=None):
        return public_url if key == "deployment.public_url" else default

    monkeypatch.setattr(ds, "get", fake_get)
    monkeypatch.setattr(route, "get_cors_allowed_origins", lambda: [])
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    async with Rpc(sessions, None) as rpc:
        response = await rpc.client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": origin})
    assert response.status_code == expected


@pytest.mark.asyncio
async def test_versions_rejected_after_loading_do_not_keep_their_bodies(sessions, monkeypatch):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="Ok", slug="ok", content=md("ok"))
    # loaded (it is approved and direct) and then rejected by the authored-frontmatter check
    await seed_skill(sessions, owner, name="Long", slug="long", content=md("long", description="d" * 2000))
    scanned = []
    real_build = skills_mcp.build_entry

    async def spying(db, listing):
        for _, _, earlier_versions in scanned:
            # a rejected (or served) listing's bodies are released before the next listing is built
            for version in earlier_versions:
                assert {"skill_md_content", "script_content", "extra_files"} <= inspect(version).unloaded
        entry = await real_build(db, listing)
        scanned.append((listing.slug, entry is not None, list(listing.versions)))
        return entry

    monkeypatch.setattr(skills_mcp, "build_entry", spying)
    async with Rpc(sessions, None) as rpc:
        names = [s["frontmatter"]["name"] for s in (await rpc.result("skills/list"))["skills"]]
    assert names == ["ok"]
    assert {slug: served for slug, served, _ in scanned} == {"ok": True, "long": False}
    for slug, _, versions in scanned:
        for version in versions:
            assert {"skill_md_content", "script_content", "extra_files"} <= inspect(version).unloaded, slug

    # and a rejected entry's bodies are gone before the next listing is built, too
    assert len(scanned) == 2


@pytest.mark.asyncio
async def test_ping_belongs_to_the_earlier_revisions_only(sessions):
    async with Rpc(sessions, None) as rpc:
        status, error = await rpc.error("ping")  # modern request: the method no longer exists
        assert (status, error["code"]) == (404, -32601)
        assert (await rpc.result("ping", meta=False)) == {}  # earlier revisions keep it


@pytest.mark.asyncio
async def test_both_negotiation_paths_report_the_same_supported_versions(sessions):
    async with Rpc(sessions, None) as rpc:
        via_meta = await rpc.call(
            "skills/list",
            {"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}},
            meta=False,
            headers={"MCP-Protocol-Version": "1900-01-01"},
        )
        via_header = await rpc.call("skills/list", meta=False, headers={"MCP-Protocol-Version": "1900-01-01"})
    assert via_meta.status_code == via_header.status_code == 400
    assert via_meta.json()["error"]["data"]["supported"] == via_header.json()["error"]["data"]["supported"]


@pytest.mark.asyncio
async def test_resources_list_enumerates_supporting_files_and_pages_by_skill(sessions, monkeypatch):
    monkeypatch.setattr(skills_mcp, "RESOURCES_PAGE_SIZE", 2)
    owner = await make_user(sessions)
    ids = []
    for index in range(5):
        ids.append(await seed_skill(sessions, owner, name=f"S{index}", slug=f"s{index}", content=md(f"s{index}")))
    for index, listing_id in enumerate(ids):
        async with sessions() as db:
            await db.execute(
                update(SkillVersion)
                .where(SkillVersion.listing_id == listing_id)
                .values(extra_files=[{"path": "references/guide.md", "content": f"guide {index}"}])
            )
            await db.commit()
        await bind_revision(sessions, listing_id)
    seen, cursor, pages = [], None, 0
    async with Rpc(sessions, None) as rpc:
        while True:
            result = await rpc.result("resources/list", {"cursor": cursor} if cursor else {})
            seen += [r["uri"] for r in result["resources"]]
            pages += 1
            cursor = result.get("nextCursor")
            if not cursor:
                break
            assert pages <= 10
        # a client that only knows generic resources can read every listed file
        for uri in seen:
            assert (await rpc.result("resources/read", {"uri": uri}))["contents"][0]["uri"] == uri
    assert pages == 3 and len(seen) == 10
    assert seen[0].endswith("/SKILL.md") and seen[1].endswith("/references/guide.md")  # SKILL.md first, per skill
    assert len(set(seen)) == 10


@pytest.mark.asyncio
async def test_frontmatter_that_expands_or_cannot_be_encoded_is_skipped_not_served(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="Good", slug="good", content=md("good"))
    big = "x" * 20_000
    aliases = "\n".join(f"a{i}: *big" for i in range(40))  # 40 references to one 20 KB value: ~800 KB once serialized
    expanding = f"---\nname: expand\ndescription: d\nbig: &big {big}\n{aliases}\n---\nx"
    surrogate_value = '---\nname: sur\ndescription: d\nnote: "\\ud800"\n---\nx'
    surrogate_key = '---\nname: sk\ndescription: d\n"\\ud800": v\n---\nx'
    for name, content in (("Expand", expanding), ("Sur", surrogate_value), ("Sk", surrogate_key)):
        await seed_skill(sessions, owner, name=name, slug=name.lower(), content=content)
    async with Rpc(sessions, None) as rpc:
        response = await rpc.call("skills/list")
        assert response.status_code == 200  # the catalogue still works
        names = [s["frontmatter"]["name"] for s in response.json()["result"]["skills"]]
    assert names == ["good"]


def test_frontmatter_budgets_charge_every_occurrence_but_allow_ordinary_values():
    shared = "y" * 40_000
    with pytest.raises(ValueError):
        skills_mcp._json_safe({"a": shared, "b": shared})  # 80 KB of output from one 40 KB value
    with pytest.raises(ValueError):
        skills_mcp._json_safe({"k" * 70_000: 1})  # keys count as well
    with pytest.raises(ValueError):
        skills_mcp._json_safe({"s": "\ud800"})
    ordinary = {"name": "n", "description": "d" * 1024, "license": "Apache-2.0", "metadata": {"a": "b"}, "é☕": "ünï"}
    assert skills_mcp._json_safe(ordinary) == ordinary


@pytest.mark.asyncio
async def test_a_disallowed_origin_is_403_even_when_authentication_would_say_401(sessions, monkeypatch):
    async def deny(key, default=None):
        return False

    async def public_url(key, default=None):
        return "https://registry.example.com"  # fixed, and not the Origin the test sends

    monkeypatch.setattr(ds, "get_bool", deny)  # guests are not allowed, so the auth dependency answers 401
    monkeypatch.setattr(ds, "get", public_url)
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    app = FastAPI()
    app.include_router(route.router)

    async def db_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = db_override
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        evil = await client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": "https://evil.example"})
        no_origin = await client.post("/api/v1/mcp-skills", json=ping)
    assert evil.status_code == 403  # the Origin rule wins, as the transport requires
    assert no_origin.status_code == 401  # unchanged when there is no Origin to reject


def test_a_long_integer_repeated_through_aliases_is_charged_like_a_string():
    huge = int("9" * 600)  # under CPython's smallest configurable int-to-str limit (640 digits)
    with pytest.raises(ValueError):
        skills_mcp._json_safe({f"k{i}": huge for i in range(128)})  # ~77 KB once written out, over the 64 KiB budget
    assert skills_mcp._json_safe({"n": 12345, "flag": True, "none": None, "pi": 3.5}) == {
        "n": 12345,
        "flag": True,
        "none": None,
        "pi": 3.5,
    }


@pytest.mark.asyncio
async def test_a_deeply_nested_cursor_is_invalid_params_not_a_500(sessions):
    import base64 as b64

    nested = ("[" * 60_000 + "]" * 60_000).encode()  # decodes as a string, parses as absurdly nested JSON
    cursor = b64.urlsafe_b64encode(nested).decode().rstrip("=")
    async with Rpc(sessions, None) as rpc:
        response = await rpc.call("skills/list", {"cursor": cursor})
    assert response.status_code == 200 and response.json()["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_an_individually_archived_direct_release_does_not_hide_an_older_approved_one(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", version="1.0.0", content=md("s", body="one"))
    async with sessions() as db:
        listing = await db.get(SkillListing, listing_id)
        await fx.add_skill_version(
            db, listing, owner, version="1.1.0", status=ListingStatus.archived, content=md("s", body="archived")
        )
        await fx.add_skill_version(db, listing, owner, version="1.2.0", status=ListingStatus.approved, content=None)
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        skill = (await rpc.result("skills/list"))["skills"][0]
        text = (await rpc.result("resources/read", {"uri": skill["uri"]}))["contents"][0]["text"]
    assert skill["_meta"]["io.observal/version"] == "1.0.0" and "one" in text and "archived" not in text


@pytest.mark.asyncio
async def test_get_and_delete_with_a_disallowed_origin_are_403_not_405(sessions, monkeypatch):
    monkeypatch.setattr(route, "get_cors_allowed_origins", lambda: [])

    async def no_public_url(key, default=None):
        return None

    monkeypatch.setattr(ds, "get", no_public_url)
    async with Rpc(sessions, None) as rpc:
        for verb in ("GET", "DELETE"):
            evil = await rpc.client.request(verb, "/api/v1/mcp-skills", headers={"Origin": "https://evil.example"})
            assert evil.status_code == 403
            plain = await rpc.client.request(verb, "/api/v1/mcp-skills")
            assert plain.status_code == 405 and plain.headers["allow"] == "POST"


def test_generic_mcp_clients_need_no_cli_version_header_but_other_endpoints_still_do():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import middleware
    import version

    app = FastAPI()
    middleware.configure_version_middleware(app)

    @app.post("/api/v1/mcp-skills")
    async def mcp():
        return {"ok": "mcp"}

    @app.post("/api/v1/mcp-skills/")
    async def mcp_slash():
        return {"ok": "mcp"}

    @app.post("/api/v1/hooks")
    async def other():
        return {"ok": "other"}

    original = version.get_server_version
    version.get_server_version = lambda: "1.18.0"
    try:
        headers = {"Authorization": "Bearer t", "User-Agent": "python-httpx/0.28"}  # what an httpx MCP client sends
        with TestClient(app) as client:
            assert client.post("/api/v1/mcp-skills", headers=headers).status_code == 200
            assert client.post("/api/v1/mcp-skills/", headers=headers).status_code == 200  # trailing slash too
            assert client.post("/api/v1/hooks", headers=headers).status_code == 426  # the gate still applies elsewhere
            # an explicit CLI version (the bridge sends one) is still checked on the MCP endpoint
            assert (
                client.post("/api/v1/mcp-skills", headers={**headers, "X-Observal-CLI-Version": "0.0.1"}).status_code
                == 426
            )
            assert (
                client.post("/api/v1/mcp-skills", headers={**headers, "X-Observal-CLI-Version": "1.18.0"}).status_code
                == 200
            )
    finally:
        version.get_server_version = original


def test_browser_mcp_clients_pass_cors_preflight_for_the_request_metadata_headers():
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.testclient import TestClient

    import middleware

    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://app.example.com"],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=middleware.CORS_ALLOWED_HEADERS,  # the same list the application installs
    )

    @app.post("/api/v1/mcp-skills")
    async def mcp():
        return {}

    asked = "content-type, authorization, mcp-protocol-version, mcp-method, mcp-name"
    with TestClient(app) as client:
        ok = client.options(
            "/api/v1/mcp-skills",
            headers={
                "Origin": "https://app.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": asked,
            },
        )
        assert ok.status_code == 200
        granted = {h.strip().lower() for h in ok.headers["access-control-allow-headers"].split(",")}
        assert {"mcp-protocol-version", "mcp-method", "mcp-name"} <= granted
        # a foreign origin is still refused
        evil = client.options(
            "/api/v1/mcp-skills",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": asked,
            },
        )
        assert evil.status_code == 400
    import inspect

    assert "allow_headers=CORS_ALLOWED_HEADERS" in inspect.getsource(middleware.configure_middleware)


@pytest.mark.asyncio
async def test_the_default_loopback_cors_entry_does_not_open_a_public_deployment(sessions, monkeypatch):
    async def public(key, default=None):
        return "https://registry.example.com" if key == "deployment.public_url" else default

    monkeypatch.setattr(ds, "get", public)
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)  # the real default configuration
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    async with Rpc(sessions, None) as rpc:
        default = await rpc.client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": "http://localhost:3000"})
        assert default.status_code == 403
        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000")  # an operator choosing it is honoured
        chosen = await rpc.client.post("/api/v1/mcp-skills", json=ping, headers={"Origin": "http://localhost:3000"})
        assert chosen.status_code == 200


@pytest.mark.asyncio
async def test_access_lost_while_waiting_for_the_listing_lock_is_honoured(sessions, monkeypatch):
    member, other = await make_user(sessions), await make_user(sessions)
    async with sessions() as db:
        team = await fx.team_with_member(db, member)
        team_id = team.id
        await db.commit()
    await seed_skill(sessions, member, name="T", slug="t", content=md("t"), is_private=True, team_id=team_id)
    order = []
    real_check, real_build = skills_mcp.check_listing_visibility_async, skills_mcp.build_entry

    async def check(listing, user, db):
        order.append("check")
        return await real_check(listing, user, db)

    async def build(db, listing):
        order.append("build")
        return await real_build(db, listing)

    monkeypatch.setattr(skills_mcp, "check_listing_visibility_async", check)
    monkeypatch.setattr(skills_mcp, "build_entry", build)
    async with Rpc(sessions, member) as rpc:
        assert len((await rpc.result("skills/list"))["skills"]) == 1
        await rpc.result("skills/get", {"uri": "skill://acme/t/t/SKILL.md"})
    assert order == ["check", "build", "check", "build"]  # visibility is rechecked before any version is loaded

    async def revoked(listing, user, db):  # the member was removed after the lock was taken
        return False

    order.clear()
    monkeypatch.setattr(skills_mcp, "check_listing_visibility_async", revoked)
    async with Rpc(sessions, member) as rpc:
        assert (await rpc.result("skills/list"))["skills"] == []
        _, error = await rpc.error("skills/get", {"uri": "skill://acme/t/t/SKILL.md"})
        assert error["code"] == -32602
    assert "build" not in order  # on a simulated denial, no file bodies were loaded for the entry
    async with Rpc(sessions, other) as rpc:  # a real non-member never saw it either
        assert (await rpc.result("skills/list"))["skills"] == []


@pytest.mark.asyncio
async def test_a_cursor_with_a_lone_surrogate_is_invalid_params_not_a_500(sessions):
    import base64 as b64

    cursor = b64.urlsafe_b64encode(json.dumps(["acme", "\ud800"]).encode()).decode().rstrip("=")
    valid = b64.urlsafe_b64encode(json.dumps(["acme", "caf\u00e9"]).encode()).decode().rstrip("=")
    async with Rpc(sessions, None) as rpc:
        bad = await rpc.call("skills/list", {"cursor": cursor})
        assert bad.status_code == 200 and bad.json()["error"]["code"] == -32602
        good = await rpc.call("skills/list", {"cursor": valid})  # valid Unicode still round-trips
        assert "result" in good.json()


@pytest.mark.asyncio
async def test_malformed_params_are_400_for_modern_requests_and_200_for_legacy(sessions):
    async with Rpc(sessions, None) as rpc:
        modern = await rpc.client.post(
            "/api/v1/mcp-skills",
            json={"jsonrpc": "2.0", "id": 1, "method": "skills/list", "params": [1]},
            headers={"MCP-Protocol-Version": VERSION, "Mcp-Method": "skills/list"},
        )
        assert modern.status_code == 400 and modern.json()["error"]["code"] == -32602
        legacy = await rpc.client.post(
            "/api/v1/mcp-skills", json={"jsonrpc": "2.0", "id": 1, "method": "skills/list", "params": [1]}
        )
        assert legacy.status_code == 200 and legacy.json()["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_malformed_mcp_name_headers_are_a_header_mismatch_never_a_500(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    uri = "skill://acme/s/s/SKILL.md"
    async with Rpc(sessions, None) as rpc:
        for bad in ("=?base64?!!?=", "=?base64?/w==?="):  # bad Base64; valid Base64 of bytes that are not UTF-8
            response = await rpc.call("resources/read", {"uri": uri}, headers={"Mcp-Name": bad})
            assert response.status_code == 400 and response.json()["error"]["code"] == -32020, bad
        # HTTP clients cannot send non-ASCII header text, but a proxy may re-decode it: the decoder must not 500
        for bad in ("=?base64?caf\u00e9?=", "=?base64?\u2713\u2713?="):
            with pytest.raises(skills_mcp.RpcError) as caught:
                skills_mcp.decode_header_value(bad)
            assert (caught.value.status, caught.value.code) == (400, -32020), bad
        good = "=?base64?" + base64.b64encode(uri.encode()).decode() + "?="
        assert (await rpc.result("resources/read", {"uri": uri}, headers={"Mcp-Name": good}))["contents"]


@pytest.mark.asyncio
async def test_archiving_a_listing_hides_it_even_when_a_prerelease_sorts_below_the_stable_release(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", version="1.0.0", content=md("s"))
    async with Rpc(sessions, None) as rpc:
        assert len((await rpc.result("skills/list"))["skills"]) == 1
    async with sessions() as db:
        listing = await db.get(SkillListing, listing_id)
        beta = await fx.add_skill_version(
            db, listing, owner, version="2.0.0-beta.1", status=ListingStatus.approved, content=md("s", body="beta")
        )
        await db.commit()
        beta_id = beta.id
    async with sessions() as db:  # archiving the listing sets the status of its latest version (the beta)
        await db.execute(update(SkillVersion).where(SkillVersion.id == beta_id).values(status=ListingStatus.archived))
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        assert (await rpc.result("skills/list"))["skills"] == []
        _, error = await rpc.error("skills/get", {"uri": "skill://acme/s/s/SKILL.md"})
        assert error["code"] == -32602


@pytest.mark.asyncio
async def test_frontmatter_with_heavy_alias_or_merge_use_is_skipped_before_it_is_parsed(sessions):
    owner = await make_user(sessions)
    ordinary = "---\nname: fine\ndescription: d\nbase: &b {a: 1, b: 2}\nextra: *b\n---\nx"  # a plain alias is fine
    many_aliases = (
        "---\nname: aliases\ndescription: d\nbase: &b 1\n" + "\n".join(f"k{i}: *b" for i in range(300)) + "\n---\nx"
    )
    many_merges = (
        "---\nname: merges\ndescription: d\nbase: &b {a: 1}\n"
        + "\n".join(f"m{i}:\n  <<: *b" for i in range(70))
        + "\n---\nx"
    )
    oversized = "---\nname: oversized\ndescription: d\nnote: " + "x" * 70_000 + "\n---\nx"
    await seed_skill(sessions, owner, name="Fine", slug="fine", content=ordinary)
    for name, content in (("Aliases", many_aliases), ("Merges", many_merges), ("Oversized", oversized)):
        await seed_skill(sessions, owner, name=name, slug=name.lower(), content=content)
    async with Rpc(sessions, None) as rpc:
        skills = (await rpc.result("skills/list"))["skills"]
    assert [s["frontmatter"]["name"] for s in skills] == ["fine"]
    assert skills[0]["frontmatter"]["extra"] == {"a": 1, "b": 2}  # an ordinary alias still works


def test_the_parse_cost_guard_leaves_normal_documents_alone():
    cheap = skills_mcp._frontmatter_cheap_to_parse
    assert cheap(None) and cheap("# no frontmatter") and cheap("---\nname: n\ndescription: d **bold** text\n---\nbody")
    assert not cheap("---\nname: n\n" + "x: *a\n" * 300 + "---\n")
    assert not cheap("---\nname: n\n" + "<<: *a\n" * 70 + "---\n")
    assert cheap("---\nname: n\n---\n" + "*" * 5000)  # emphasis characters in the body are not frontmatter


def test_the_parse_cost_guard_counts_yaml_tokens_not_punctuation():
    cheap = skills_mcp._frontmatter_cheap_to_parse
    stars = '"' + "*" * 400 + '"'  # a markdown-heavy description: asterisks, but not one alias
    assert cheap(f"---\nname: n\ndescription: {stars}\n---\nbody")
    assert cheap('---\nname: n\ndescription: "a << b << c"\n---\n' + "x")  # << inside a string is not a merge key
    assert cheap("---\nname: n\ndescription: d\nbase: &b {a: 1}\nuse: {<<: *b}\n---\n")  # a real merge is fine
    assert not cheap("---\nname: n\n" + "x: *a\n" * 300 + "---\n")  # real aliases are still bounded
    assert not cheap("---\nname: n\n" + "".join(f"m{i}: {{<<: *a}}\n" for i in range(70)) + "---\n")
    assert cheap("---\nname: [unclosed\n---\n")  # invalid YAML has nothing to expand; validators reject it


@pytest.mark.asyncio
async def test_a_markdown_heavy_description_is_still_served(sessions):
    owner = await make_user(sessions)
    description = "Use **this** " + "*" * 400 + " carefully"
    content = f'---\nname: stars\ndescription: "{description}"\n---\n# Stars\n'
    await seed_skill(sessions, owner, name="Stars", slug="stars", content=content)
    async with Rpc(sessions, None) as rpc:
        skills = (await rpc.result("skills/list"))["skills"]
    assert [s["frontmatter"]["description"] for s in skills] == [description]


@pytest.mark.asyncio
async def test_nul_characters_are_invalid_params_not_a_database_error(sessions):
    import base64 as b64

    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    cursor = b64.urlsafe_b64encode(json.dumps(["acme", "a\u0000b"]).encode()).decode().rstrip("=")
    async with Rpc(sessions, None) as rpc:
        bad_cursor = await rpc.call("skills/list", {"cursor": cursor})
        assert bad_cursor.status_code == 200 and bad_cursor.json()["error"]["code"] == -32602
        for uri in (
            "skill://ac%00me/s/s/SKILL.md",
            "skill://acme/s%00/s/SKILL.md",
            "skill://acme/s/s/references/a%00b.md",
        ):
            for method in ("skills/get", "resources/read", "resources/directory/read"):
                status, error = await rpc.error(method, {"uri": uri})
                assert (status, error["code"]) == (200, -32602), (method, uri)
        assert len((await rpc.result("skills/list"))["skills"]) == 1  # ordinary requests are unaffected


def test_unencoded_mcp_name_values_must_be_header_safe():
    decode = skills_mcp.decode_header_value
    assert decode("skill://acme/s/s/SKILL.md") == "skill://acme/s/s/SKILL.md"
    assert decode("a\tb c") == "a\tb c"  # tab and space are header-safe
    good = "=?base64?" + base64.b64encode("skill://caf\u00e9".encode()).decode() + "?="
    assert decode(good) == "skill://caf\u00e9"  # valid Base64 of UTF-8 still decodes
    for bad in ("skill://caf\u00e9", "a\x01b", "a\x7fb", "a\nb"):
        with pytest.raises(skills_mcp.RpcError) as caught:
            decode(bad)
        assert (caught.value.status, caught.value.code) == (400, -32020), repr(bad)


def test_uri_parsing_itself_rejects_a_decoded_nul_in_any_segment():
    # SQLite tolerates NUL and would just miss the row, so assert on the parser: PostgreSQL text cannot hold NUL
    for uri in (
        "skill://ac%00me/s/s/SKILL.md",
        "skill://acme/s%00/s/SKILL.md",
        "skill://acme/s/s%00/SKILL.md",
        "skill://acme/s/s/references/a%00b.md",
    ):
        with pytest.raises(skills_mcp.RpcError) as caught:
            skills_mcp.parse_uri(uri)
        assert caught.value.code == -32602, uri
    assert skills_mcp.parse_uri("skill://acme/s/s/references/caf%C3%A9.md")[3] == "references/caf\u00e9.md"


def test_percent_decoding_is_strict_so_an_invalid_byte_never_reads_another_file():
    parse = skills_mcp.parse_uri
    for bad in (
        "skill://acme/s/s/references/%FF.md",
        "skill://acme/s/s/references/%C3.md",
        "skill://acme/%FFs/s/SKILL.md",
    ):
        with pytest.raises(skills_mcp.RpcError) as caught:
            parse(bad)
        assert caught.value.code == -32602, bad
    # a real U+FFFD, as its manifest URI spells it, and other valid Unicode still parse
    assert parse("skill://acme/s/s/references/%EF%BF%BD.md")[3] == "references/\ufffd.md"
    assert parse("skill://acme/s/s/references/caf%C3%A9.md")[3] == "references/caf\u00e9.md"


@pytest.mark.asyncio
async def test_an_invalid_percent_encoded_byte_is_rejected_and_the_real_replacement_character_file_is_readable(
    sessions,
):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    async with sessions() as db:
        await db.execute(
            update(SkillVersion)
            .where(SkillVersion.listing_id == listing_id)
            .values(extra_files=[{"path": "references/\ufffd.md", "content": "replacement char file"}])
        )
        await db.commit()
    await bind_revision(sessions, listing_id)
    async with Rpc(sessions, None) as rpc:
        listed = (await rpc.result("skills/list"))["skills"][0]["resources"]
        manifest_uri = next(r["uri"] for r in listed if "references" in r["uri"])
        assert manifest_uri.endswith("%EF%BF%BD.md")
        read = await rpc.result("resources/read", {"uri": manifest_uri})
        assert read["contents"][0]["text"] == "replacement char file"
        status, error = await rpc.error("resources/read", {"uri": "skill://acme/s/s/references/%FF.md"})
        assert (status, error["code"]) == (200, -32602)  # the invalid byte is rejected, not read as U+FFFD


def test_the_parse_cost_guard_scans_the_block_the_validator_parses():
    cheap = skills_mcp._frontmatter_cheap_to_parse
    # "---note: retained" is a valid key, not a closing delimiter, so everything up to the real one is parsed
    hidden_aliases = "---\nname: n\ndescription: d\n---note: retained\n" + "x: *a\n" * 300 + "---\nbody"
    assert not cheap(hidden_aliases)
    # Markdown after the real closing delimiter is not frontmatter and is not scanned
    assert cheap("---\nname: n\ndescription: d\n---\n" + "x: *a\n" * 300)
    big_block = "---\nname: n\ndescription: d\nnote: " + "y" * 70_000 + "\n---\nbody"
    assert not cheap(big_block)


def test_a_slash_decoded_inside_a_segment_is_not_a_path_separator():
    parse = skills_mcp.parse_uri
    for bad in (
        "skill://acme/s/s/references%2Fguide.md",
        "skill://acme/s/s/references%2fguide.md",
        "skill://acme%2Fx/s/s/SKILL.md",
    ):
        with pytest.raises(skills_mcp.RpcError) as caught:
            parse(bad)
        assert caught.value.code == -32602, bad
    assert parse("skill://acme/s/s/references/guide.md")[3] == "references/guide.md"  # a literal separator is fine
    assert parse("skill://acme/s/s/references/a%23b.md")[3] == "references/a#b.md"  # as are encoded characters


@pytest.mark.asyncio
async def test_an_unsupported_protocol_header_is_negotiated_even_with_malformed_params(sessions):
    async with Rpc(sessions, None) as rpc:
        response = await rpc.client.post(
            "/api/v1/mcp-skills",
            json={"jsonrpc": "2.0", "id": 1, "method": "skills/list", "params": [1]},
            headers={"MCP-Protocol-Version": "1900-01-01"},
        )
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == -32022 and "2026-07-28" in error["data"]["supported"]
        modern = await rpc.client.post(
            "/api/v1/mcp-skills",
            json={"jsonrpc": "2.0", "id": 1, "method": "skills/list", "params": [1]},
            headers={"MCP-Protocol-Version": VERSION},
        )
        assert modern.status_code == 400 and modern.json()["error"]["code"] == -32602  # unchanged for a real modern one


@pytest.mark.asyncio
async def test_an_archived_middle_release_does_not_hide_an_older_approved_one_under_a_prerelease_latest(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", version="1.0.0", content=md("s", body="stable"))
    async with sessions() as db:
        listing = await db.get(SkillListing, listing_id)
        await fx.add_skill_version(
            db,
            listing,
            owner,
            version="1.1.0",
            status=ListingStatus.archived,
            content=md("s", body="archived"),
            set_latest=False,
        )
        await fx.add_skill_version(
            db, listing, owner, version="2.0.0-beta.1", status=ListingStatus.approved, content=md("s", body="beta")
        )  # the listing's latest pointer: approved, so the listing itself is active
        await db.commit()
    async with Rpc(sessions, None) as rpc:
        skill = (await rpc.result("skills/list"))["skills"][0]
        text = (await rpc.result("resources/read", {"uri": skill["uri"]}))["contents"][0]["text"]
    assert skill["_meta"]["io.observal/version"] == "1.0.0" and "stable" in text and "archived" not in text


@pytest.mark.parametrize(
    ("value", "interoperable"),
    [
        ("on", False),  # YAML 1.1 boolean, a string in 1.2
        ("yes", False),
        ("No", False),
        ("1_000", False),  # 1.1 integer with an underscore
        ("1:30", False),  # 1.1 sexagesimal integer
        ("0755", False),  # octal in 1.1, decimal in 1.2
        ("1e3", False),  # a string in 1.1, a float in 1.2
        ("0o17", False),
        ("2026-01-02 10:00:00", False),  # 1.1 timestamp, rendered with a T, which no longer matches the file
        ('"on"', True),  # quoting makes both readings agree
        ("true", True),
        ("False", True),
        ("42", True),
        ("-7", True),
        ("1.5", True),
        ("0x1F", True),
        ('"007"', True),
        ("2026-01-02", True),  # a date becomes the same ISO string a 1.2 reader sees
        ("~", True),
        ("null", True),
        ("[a, 'on', 3]", True),
        ("{k: v}", True),
        ("", True),  # an omitted value is null in both versions
        ('""', True),  # a quoted empty string is a string in both
        ("{<<: {a: 1}, b: 2}", False),  # a merge key is a merge in 1.1 and an ordinary key in 1.2
    ],
)
def test_frontmatter_is_served_only_if_yaml_1_1_and_1_2_read_it_the_same(value, interoperable):
    from services.skill_validator import validate_skill_md_content_frontmatter

    markdown = f"---\nname: n\ndescription: d\nextra: {value}\n---\nbody"
    as_registry = skills_mcp._json_safe(validate_skill_md_content_frontmatter(markdown).frontmatter)
    as_yaml_1_2 = skills_mcp._json_safe(skills_mcp._frontmatter_as_core12(markdown))
    assert (as_registry == as_yaml_1_2) is interoperable, (value, as_registry, as_yaml_1_2)


@pytest.mark.asyncio
async def test_skills_whose_frontmatter_reads_differently_across_yaml_versions_are_skipped_not_served(sessions):
    owner = await make_user(sessions)
    cases = {"ambiguous-on": "on", "ambiguous-octal": "0755", "quoted-on": '"on"', "plain-true": "true"}
    for name, value in cases.items():
        content = f"---\nname: {name}\ndescription: d\nextra: {value}\n---\nx"
        await seed_skill(sessions, owner, name=name, slug=name, content=content)
    async with Rpc(sessions, None) as rpc:
        skills = (await rpc.result("skills/list"))["skills"]
    served = {s["frontmatter"]["name"]: s["frontmatter"]["extra"] for s in skills}
    assert served == {"quoted-on": "on", "plain-true": True}  # the ambiguous ones are not served at all


@pytest.mark.asyncio
async def test_blank_values_and_merge_keys_in_frontmatter(sessions):
    owner = await make_user(sessions)
    blank = "---\nname: blank\ndescription: d\nextra:\nempty: ''\n---\nx"
    merge = "---\nname: merged\ndescription: d\nbase: &b {a: 1}\nextra:\n  <<: *b\n  c: 3\n---\nx"
    await seed_skill(sessions, owner, name="Blank", slug="blank", content=blank)
    await seed_skill(sessions, owner, name="Merged", slug="merged", content=merge)
    async with Rpc(sessions, None) as rpc:
        skills = (await rpc.result("skills/list"))["skills"]
    assert [s["frontmatter"]["name"] for s in skills] == ["blank"]  # the merge is read differently by YAML 1.2 hosts
    assert skills[0]["frontmatter"]["extra"] is None and skills[0]["frontmatter"]["empty"] == ""


def test_a_repeated_frontmatter_key_is_refused_before_either_value_is_lost():
    import yaml

    dup = "---\nname: n\ndescription: first\ndescription: second\n---\nbody"
    nested = "---\nname: n\ndescription: d\nmeta:\n  owner: a\n  owner: b\n---\nbody"
    for markdown in (dup, nested):
        with pytest.raises(yaml.YAMLError):
            skills_mcp._frontmatter_as_core12(markdown)
    # single declarations, shared aliases, and keys that merely look alike are all fine
    ok = '---\nname: n\ndescription: d\nbase: &b {a: 1}\nuse: *b\nother: *b\n1: x\n"1": y\n---\nbody'
    assert skills_mcp._frontmatter_as_core12(ok)["use"] == {"a": 1}


@pytest.mark.asyncio
async def test_skills_with_a_repeated_frontmatter_key_are_skipped_and_the_catalogue_keeps_working(sessions):
    owner = await make_user(sessions)
    good = "---\nname: fine\ndescription: d\nbase: &b {a: 1}\nuse: *b\n---\nx"
    dup = "---\nname: dup\ndescription: first\ndescription: second\n---\nx"
    nested = "---\nname: nested\ndescription: d\nmeta:\n  k: 1\n  k: 2\n---\nx"
    for name, content in (("Fine", good), ("Dup", dup), ("Nested", nested)):
        await seed_skill(sessions, owner, name=name, slug=name.lower(), content=content)
    async with Rpc(sessions, None) as rpc:
        response = await rpc.call("skills/list")
        assert response.status_code == 200
        names = [s["frontmatter"]["name"] for s in response.json()["result"]["skills"]]
    assert names == ["fine"]


@pytest.mark.asyncio
async def test_a_directory_read_rejects_any_supplied_cursor_but_accepts_none(sessions):
    owner = await make_user(sessions)
    await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    uri = "skill://acme/s/s"
    async with Rpc(sessions, None) as rpc:
        for bad in (123, "abc", {"a": 1}, "", 0, False):
            status, error = await rpc.error("resources/directory/read", {"uri": uri, "cursor": bad})
            assert (status, error["code"]) == (200, -32602), bad
        assert (await rpc.result("resources/directory/read", {"uri": uri}))["resources"]  # omitted: the first page
        assert (await rpc.result("resources/directory/read", {"uri": uri, "cursor": None}))["resources"]


def test_the_registrys_own_bundled_skills_are_servable_over_mcp():
    """Held to the standard applied to everyone's skills: both YAML readings agree, no repeated keys, no junk keys.

    An SPDX line written as an HTML comment inside the frontmatter is read as a mapping key by YAML, and two of them
    are a duplicate key that a strict host rejects, so these headers must be YAML ``#`` comments.
    """
    from pathlib import Path

    from services.skill_validator import validate_skill_md_content_frontmatter

    skills = sorted((Path(__file__).resolve().parents[1] / "observal_cli" / "skills").glob("*/SKILL.md"))
    assert len(skills) >= 6
    for path in skills:
        markdown = path.read_text(encoding="utf-8")
        registry_view = skills_mcp._json_safe(validate_skill_md_content_frontmatter(markdown).frontmatter)
        assert registry_view == skills_mcp._json_safe(skills_mcp._frontmatter_as_core12(markdown)), path.parent.name
        assert not [key for key in registry_view if not key.isidentifier() and not key.replace("-", "").isalnum()], (
            path.parent.name,
            list(registry_view),
        )
        assert registry_view["name"] == path.parent.name
        assert skills_mcp._frontmatter_cheap_to_parse(markdown)


def test_a_cursor_must_be_exactly_what_the_server_issued_not_a_padded_out_variant():
    from services.skills_mcp import _decode_cursor, _encode_cursor

    class L:
        namespace, slug = "acme", "s"

    cursor = _encode_cursor(L)
    assert _decode_cursor(cursor) == ("acme", "s")
    for bad in (cursor + "....", cursor + "=", cursor + "!", cursor[:-1] + "*", "", " " + cursor, cursor + "\n"):
        with pytest.raises(skills_mcp.RpcError) as caught:
            _decode_cursor(bad)
        assert caught.value.code == -32602, repr(bad)


def test_a_raw_fragment_or_query_delimiter_is_never_part_of_a_file_name():
    parse = skills_mcp.parse_uri
    for uri in (
        "skill://acme/s/s/references/a#b.md",
        "skill://acme/s/s/references/a?b.md",
        "skill://acme/s/s/SKILL.md#section",
        "skill://acme/s/s/SKILL.md?x=1",
        "skill://acme/s#/s/SKILL.md",
    ):
        with pytest.raises(skills_mcp.RpcError) as caught:
            parse(uri)
        assert caught.value.code == -32602, uri
    # percent-encoded forms are file name data, which is how the listing writes them
    assert parse("skill://acme/s/s/references/a%23b.md")[3] == "references/a#b.md"
    assert parse("skill://acme/s/s/references/a%3Fb.md")[3] == "references/a?b.md"
    assert parse("skill://acme/s/s/references/caf\u00e9.md")[3] == "references/caf\u00e9.md"  # raw Unicode still works


def test_a_stray_percent_is_not_a_valid_escape_so_it_never_reads_the_file_listed_with_percent_25():
    parse = skills_mcp.parse_uri
    for uri in (
        "skill://acme/s/s/references/100%.md",
        "skill://acme/s/s/references/%.md",
        "skill://acme/s/s/references/a%2.md",
        "skill://acme/s/s/references/a%zz.md",
        "skill://acme/s%/s/SKILL.md",
    ):
        with pytest.raises(skills_mcp.RpcError) as caught:
            parse(uri)
        assert caught.value.code == -32602, uri
    assert parse("skill://acme/s/s/references/100%25.md")[3] == "references/100%.md"  # the listed form still reads
    assert parse("skill://acme/s/s/references/%e2%9c%93.md")[3] == "references/\u2713.md"  # lower-case hex is valid


@pytest.mark.asyncio
async def test_a_legacy_read_of_a_missing_resource_uses_the_legacy_code_and_a_modern_one_does_not(sessions):
    owner = await make_user(sessions)
    listing_id = await seed_skill(sessions, owner, name="S", slug="s", content=md("s"))
    await bind_revision(sessions, listing_id)
    missing_file = "skill://acme/s/s/references/nope.md"
    unknown_skill = "skill://acme/nope/nope/SKILL.md"
    async with Rpc(sessions, None) as rpc:
        for uri in (missing_file, unknown_skill):
            _, legacy = await rpc.error("resources/read", {"uri": uri}, meta=False)
            _, modern = await rpc.error("resources/read", {"uri": uri})
            assert (legacy["code"], modern["code"]) == (-32002, -32602), uri
        # a malformed URI is an invalid parameter in every revision, and a served file still reads
        _, bad = await rpc.error("resources/read", {"uri": "skill://acme/s/s/%FF"}, meta=False)
        assert bad["code"] == -32602
        read = await rpc.result("resources/read", {"uri": "skill://acme/s/s/SKILL.md"}, meta=False)
        assert read["contents"][0]["text"].startswith("---")
