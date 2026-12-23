# SPDX-FileCopyrightText: 2026 Sachin Jain <jains99@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Cursor CLI harness adapter (observal_cli/harness/cursor.py)."""

from __future__ import annotations

import json

import pytest

from observal_cli.harness import (
    DiscoveredHook,
    DiscoveredMcp,
    DiscoveredSkill,
    NotSupportedError,
    ScanResult,
    ensure_loaded,
    get_adapter,
)
from observal_cli.harness.base import _check_feature
from observal_shared.harness_registry import HARNESS_REGISTRY


@pytest.fixture(autouse=True)
def _load_adapters():
    ensure_loaded()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _mcp_servers() -> str:
    return json.dumps(
        {
            "mcpServers": {
                "local": {"command": "npx", "args": ["-y", "server"]},
                "remote": {"url": "https://example.com/mcp"},
            }
        }
    )


def test_cursor_adapter_registered():
    adapter = get_adapter("cursor")

    assert adapter.harness_name == "cursor"
    assert adapter.home_markers == (".cursor",)


def test_scan_home_empty_home(tmp_path):
    result = get_adapter("cursor").scan_home(home=tmp_path)

    assert isinstance(result, ScanResult)
    assert result.mcps == []


def test_scan_home_reads_global_mcp_servers(tmp_path):
    _write(tmp_path / ".cursor" / "mcp.json", _mcp_servers())

    result = get_adapter("cursor").scan_home(home=tmp_path)
    servers = {mcp.name: mcp for mcp in result.mcps}

    assert set(servers) == {"local", "remote"}
    assert servers["local"].command == "npx"
    assert servers["local"].args == ["-y", "server"]
    assert servers["local"].source == "cursor:global"
    assert servers["remote"].url == "https://example.com/mcp"


def test_scan_home_ignores_malformed_mcp_json(tmp_path):
    _write(tmp_path / ".cursor" / "mcp.json", "{not json")

    result = get_adapter("cursor").scan_home(home=tmp_path)

    assert result.mcps == []


def test_scan_project_reads_project_mcp_servers(tmp_path):
    project = tmp_path / "project"
    _write(project / ".cursor" / "mcp.json", _mcp_servers())

    result = get_adapter("cursor").scan_project(project)
    servers = {mcp.name: mcp for mcp in result.mcps}

    assert set(servers) == {"local", "remote"}
    assert servers["local"].source == "cursor:project"


def test_discover_home_finds_mcp_servers_skills_and_hooks(tmp_path):
    home = tmp_path / "home"
    _write(home / ".cursor" / "mcp.json", _mcp_servers())
    _write(
        home / ".cursor" / "skills" / "my-skill" / "SKILL.md",
        "---\ndescription: A test skill\n---\nBody here.\n",
    )
    _write(
        home / ".cursor" / "hooks.json",
        json.dumps({"hooks": {"preToolUse": [{"command": "observal-push"}]}}),
    )

    result = get_adapter("cursor").discover_home(home)
    components = [evidence.component for evidence in result.evidence]

    mcps = {c.name for c in components if isinstance(c, DiscoveredMcp)}
    skills = {c.name for c in components if isinstance(c, DiscoveredSkill)}
    hooks = {c.name: c for c in components if isinstance(c, DiscoveredHook)}

    assert mcps == {"local", "remote"}
    assert skills == {"my-skill"}
    assert "cursor/preToolUse" in hooks
    assert hooks["cursor/preToolUse"].event == "preToolUse"


def test_discover_project_finds_project_skills_and_hooks(tmp_path):
    project = tmp_path / "project"
    _write(
        project / ".cursor" / "skills" / "proj-skill" / "SKILL.md",
        "---\ndescription: A project skill\n---\nBody here.\n",
    )
    _write(
        project / ".cursor" / "hooks.json",
        json.dumps({"hooks": {"tool_call": [{"command": "observal-push"}]}}),
    )

    result = get_adapter("cursor").discover_project(project)
    components = [evidence.component for evidence in result.evidence]

    assert any(isinstance(c, DiscoveredSkill) and c.name == "proj-skill" for c in components)
    assert any(isinstance(c, DiscoveredHook) and c.event == "tool_call" for c in components)


def test_capability_gating_matches_cursor_features():
    adapter = get_adapter("cursor")
    registry = HARNESS_REGISTRY["cursor"]
    gated_methods = ("scan_home", "scan_project", "get_hook_spec", "generate_hook_config", "detect_hooks")

    assert registry["capabilities"] == {"hooks", "mcp_servers"}
    for method in gated_methods:
        _check_feature(adapter.harness_name, method)


def test_capability_gating_raises_when_feature_is_missing(tmp_path, monkeypatch):
    registry = HARNESS_REGISTRY["cursor"]
    adapter = get_adapter("cursor")

    monkeypatch.setitem(registry, "capabilities", set())
    with pytest.raises(NotSupportedError, match="cursor does not support scan_home"):
        adapter.scan_home(home=tmp_path)
    with pytest.raises(NotSupportedError, match="cursor does not support scan_project"):
        adapter.scan_project(tmp_path)
    with pytest.raises(NotSupportedError, match="cursor does not support get_hook_spec"):
        adapter.get_hook_spec()
    with pytest.raises(NotSupportedError, match="cursor does not support generate_hook_config"):
        adapter.generate_hook_config(observal_url="http://localhost:8000", api_key="test-key")
    with pytest.raises(NotSupportedError, match="cursor does not support detect_hooks"):
        adapter.detect_hooks(tmp_path)


def test_hook_methods_are_gated_when_only_mcp_is_supported(tmp_path, monkeypatch):
    registry = HARNESS_REGISTRY["cursor"]
    adapter = get_adapter("cursor")

    monkeypatch.setitem(registry, "capabilities", {"mcp_servers"})
    assert adapter.scan_home(home=tmp_path).mcps == []
    with pytest.raises(NotSupportedError, match="cursor does not support get_hook_spec"):
        adapter.get_hook_spec()
    with pytest.raises(NotSupportedError, match="cursor does not support detect_hooks"):
        adapter.detect_hooks(tmp_path)
