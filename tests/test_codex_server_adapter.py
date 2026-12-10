# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Codex server adapter: which files a pulled agent is written to, and what they hold."""

from __future__ import annotations

import tomllib
from types import SimpleNamespace

import pytest

from observal_shared.harness_registry import HARNESS_REGISTRY
from services.harness import ConfigContext
from services.harness.codex import CodexAdapter

SPEC = HARNESS_REGISTRY["codex"]
MCP = {"my-mcp": {"command": "node", "args": ["server.js"]}}
SKILL = {"name": "my-skill"}


def _ctx(
    scope: str | None = "project",
    *,
    description: str | None = "Fixes quick bugs",
    rules: str = "# Quick fixer",
    mcp: dict | None = None,
    skills: list | None = None,
    warnings: list | None = None,
    **options,
) -> ConfigContext:
    if scope:
        options["scope"] = scope
    return ConfigContext(
        agent=SimpleNamespace(description=description),
        safe_name="quick-fixer",
        harness="codex",
        observal_url="http://localhost:8000",
        mcp_configs=MCP if mcp is None else mcp,
        rules_content=rules,
        skill_configs=[SKILL] if skills is None else skills,
        compatibility_warnings=warnings or [],
        options=options,
    )


def _profile(result: dict) -> dict:
    """The agent file is TOML, so read it the way Codex does."""
    return tomllib.loads(result["agent_profile"]["content"])


@pytest.mark.parametrize(
    ("scope", "agent_path", "config_path"),
    [
        ("project", ".codex/agents/quick-fixer.toml", ".codex/config.toml"),
        ("user", "~/.codex/agents/quick-fixer.toml", "~/.codex/config.toml"),
    ],
)
def test_paths_and_mcp_content_follow_the_registry(scope: str, agent_path: str, config_path: str):
    result = CodexAdapter().format_config(_ctx(scope))

    assert result["agent_profile"]["path"] == agent_path == SPEC["agent_profile"][scope].format(name="quick-fixer")
    assert result["mcp_config"] == {"path": config_path, "content": {"mcp_servers": MCP}}
    assert result["scope"] == scope


def test_scope_defaults_to_the_registry_default():
    result = CodexAdapter().format_config(_ctx(None))

    assert result["scope"] == SPEC["default_scope"] == "project"
    assert result["mcp_config"]["path"] == SPEC["mcp_config"]["project"]


def test_skills_are_passed_through_not_written_as_files():
    result = CodexAdapter().format_config(_ctx())

    assert result["skill_components"] == [SKILL]
    assert set(result) == {"agent_profile", "mcp_config", "scope", "skill_components"}


def test_agent_toml_round_trips_text_that_needs_escaping():
    """Quotes, backslashes, newlines and non-ASCII in the rules must come back unchanged."""
    rules = 'Say "hello"\nUse C:\\temp\\x and a tab\there\nCafé ☕'

    profile = _profile(CodexAdapter().format_config(_ctx(rules=rules)))

    assert profile["name"] == "quick-fixer"
    assert profile["description"] == "Fixes quick bugs"
    assert profile["developer_instructions"] == rules


def test_model_is_written_only_when_one_was_resolved():
    adapter = CodexAdapter()

    assert "model" not in _profile(adapter.format_config(_ctx()))
    assert _profile(adapter.format_config(_ctx(_resolved_model="gpt-5")))["model"] == "gpt-5"


def test_description_is_one_line_and_capped_at_200_characters():
    description = "first line\nsecond line " + "x" * 300

    profile = _profile(CodexAdapter().format_config(_ctx(description=description)))

    assert "\n" not in profile["description"]
    assert profile["description"].startswith("first line second line x")
    assert len(profile["description"]) == 200


@pytest.mark.parametrize("description", [None, ""])
def test_missing_description_falls_back_to_the_agent_name(description: str | None):
    profile = _profile(CodexAdapter().format_config(_ctx(description=description)))

    assert profile["description"] == "quick-fixer"


def test_agent_with_no_components_still_gets_a_profile_and_an_empty_mcp_table():
    result = CodexAdapter().format_config(_ctx(mcp={}, skills=[]))

    assert result["mcp_config"]["content"] == {"mcp_servers": {}}
    assert "skill_components" not in result
    assert "_warnings" not in result
    assert _profile(result)["developer_instructions"] == "# Quick fixer"


def test_compatibility_and_model_warnings_are_combined_in_order():
    ctx = _ctx(warnings=["no hooks"], _model_warnings=["model remapped"])

    assert CodexAdapter().format_config(ctx)["_warnings"] == ["no hooks", "model remapped"]
