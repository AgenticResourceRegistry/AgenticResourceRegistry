# SPDX-FileCopyrightText: 2026 Sachin Jain <jains99@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Goose server adapter: skill components and registry-derived output paths."""

from __future__ import annotations

import pytest

from observal_shared.harness_registry import HARNESS_REGISTRY
from services.harness import ConfigContext
from services.harness.goose import GooseAdapter


def _ctx(scope: str, *, skills: bool = True) -> ConfigContext:
    return ConfigContext(
        agent=None,
        safe_name="goose-agent",
        harness="goose",
        observal_url="http://localhost:8000",
        mcp_configs={"my-mcp": {"command": "node", "args": ["server.js"]}},
        rules_content="# Goose agent",
        skill_configs=[{"name": "my-skill", "description": "A test skill"}] if skills else [],
        options={"scope": scope},
    )


def test_skill_components_are_emitted_with_mcp_extension():
    result = GooseAdapter().format_config(_ctx("user"))
    spec = HARNESS_REGISTRY["goose"]

    assert result["skill_components"] == [{"name": "my-skill", "description": "A test skill"}]
    extensions = result["mcp_config"]["content"][spec["mcp_servers_key"]]
    assert extensions["my-mcp"]["type"] == "stdio"
    assert extensions["my-mcp"]["cmd"] == "node"


def test_no_skills_omits_skill_components():
    result = GooseAdapter().format_config(_ctx("user", skills=False))

    assert "skill_components" not in result


@pytest.mark.parametrize("scope", ["user", "project"])
def test_paths_follow_the_registry_entry(scope: str):
    result = GooseAdapter().format_config(_ctx(scope, skills=False))
    spec = HARNESS_REGISTRY["goose"]

    assert result["agent_profile"]["path"] == spec["agent_profile"][scope].format(name="goose-agent")
    # Goose reads MCP extensions from its user config in both scopes.
    assert result["mcp_config"]["path"] == (spec["mcp_config"][scope] or spec["mcp_config"]["user"])
    assert result["hooks_config"]["path"] == spec["hooks"][scope]
