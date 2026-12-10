# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Cursor server adapter: which files a pulled agent is written to, and what they hold."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from observal_shared.harness_registry import HARNESS_REGISTRY
from services.harness import ConfigContext
from services.harness.cursor import CursorAdapter

SPEC = HARNESS_REGISTRY["cursor"]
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
    platform: str = "",
    **options,
) -> ConfigContext:
    if scope:
        options["scope"] = scope
    return ConfigContext(
        agent=SimpleNamespace(description=description),
        safe_name="quick-fixer",
        harness="cursor",
        observal_url="http://localhost:8000",
        mcp_configs=MCP if mcp is None else mcp,
        rules_content=rules,
        skill_configs=[SKILL] if skills is None else skills,
        compatibility_warnings=warnings or [],
        platform=platform,
        options=options,
    )


@pytest.mark.parametrize(
    ("scope", "config_path"),
    [("project", ".cursor/mcp.json"), ("user", "~/.cursor/mcp.json")],
)
def test_mcp_config_goes_under_the_registry_key_for_each_scope(scope: str, config_path: str):
    result = CursorAdapter().format_config(_ctx(scope))

    assert result["mcp_config"] == {"path": config_path, "content": {"mcpServers": MCP}}
    assert result["mcp_config"]["path"] == SPEC["mcp_config"][scope]
    assert result["scope"] == scope


@pytest.mark.parametrize(
    ("scope", "agent_path"),
    [("project", ".cursor/agents/quick-fixer.md"), ("user", "~/.cursor/agents/quick-fixer.md")],
)
def test_agent_profile_is_markdown_with_front_matter_then_the_rules(scope: str, agent_path: str):
    profile = CursorAdapter().format_config(_ctx(scope))["agent_profile"]

    # The adapter spells the path out itself, so check it still agrees with the registry.
    assert profile["path"] == agent_path == SPEC["agent_profile"][scope].format(name="quick-fixer")
    assert profile["content"] == (
        "---\nname: quick-fixer\ndescription: 'Fixes quick bugs'\nmodel: inherit\n---\n\n# Quick fixer"
    )


def test_resolved_model_replaces_inherit_in_the_front_matter():
    content = CursorAdapter().format_config(_ctx(_resolved_model="gpt-5"))["agent_profile"]["content"]

    assert "\nmodel: gpt-5\n" in content
    assert "inherit" not in content


def test_description_is_one_line_and_capped_at_200_characters():
    description = "first line\nsecond line " + "x" * 300

    content = CursorAdapter().format_config(_ctx(description=description))["agent_profile"]["content"]

    expected = ("first line second line " + "x" * 300)[:200]
    assert content.splitlines()[2] == f"description: {expected!r}"


@pytest.mark.parametrize("description", [None, ""])
def test_missing_description_falls_back_to_the_agent_name(description: str | None):
    content = CursorAdapter().format_config(_ctx(description=description))["agent_profile"]["content"]

    assert content.splitlines()[2] == "description: 'quick-fixer'"


@pytest.mark.parametrize(
    ("scope", "hooks_path"),
    [("project", ".cursor/hooks.json"), ("user", "~/.cursor/hooks.json")],
)
def test_hooks_file_is_merged_into_the_users_own_and_runs_session_push(scope: str, hooks_path: str):
    hooks = CursorAdapter().format_config(_ctx(scope))["hooks_config"]

    assert hooks["path"] == hooks_path == SPEC["hooks"][scope]
    assert hooks["merge"] is True
    assert hooks["content"]["version"] == 1
    assert set(hooks["content"]["hooks"]) == {"beforeSubmitPrompt", "stop"}
    for entries in hooks["content"]["hooks"].values():
        (entry,) = entries
        assert entry["type"] == "command"
        assert "observal_cli.hooks.session_push" in entry["command"]
        assert "--harness cursor" in entry["command"]


def test_hook_command_uses_plain_python_on_windows():
    hooks = CursorAdapter().format_config(_ctx(platform="win32"))["hooks_config"]["content"]["hooks"]

    assert hooks["stop"][0]["command"] == "python -m observal_cli.hooks.session_push --harness cursor"


def test_skills_are_passed_through_as_skill_components_not_written_as_files():
    result = CursorAdapter().format_config(_ctx())

    assert result["skill_components"] == [SKILL]
    assert set(result) == {"mcp_config", "scope", "agent_profile", "hooks_config", "skill_components"}


def test_scope_defaults_to_the_registry_default():
    result = CursorAdapter().format_config(_ctx(None))

    assert result["scope"] == SPEC["default_scope"] == "project"
    assert result["agent_profile"]["path"] == ".cursor/agents/quick-fixer.md"


def test_agent_with_no_components_still_gets_a_profile_and_hooks():
    result = CursorAdapter().format_config(_ctx(mcp={}, skills=[]))

    assert result["mcp_config"]["content"] == {"mcpServers": {}}
    assert "skill_components" not in result
    assert "hook_files" not in result
    assert "_warnings" not in result
    assert result["agent_profile"]["content"].endswith("\n\n# Quick fixer")
    assert result["hooks_config"]["merge"] is True


def test_compatibility_warnings_are_passed_through():
    result = CursorAdapter().format_config(_ctx(warnings=["no skills in Cursor"]))

    assert result["_warnings"] == ["no skills in Cursor"]
