# SPDX-FileCopyrightText: 2026 Anuradhatiwari01 <anuradhatiwari2401@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the OpenCode CLI harness adapter.

Covers:
* scanning MCP servers, skills, agents and hooks from a temp home
* scanning a project directory
* capability gating through ``METHOD_FEATURE_MAP``
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from observal_cli.harness import NotSupportedError, ensure_loaded, get_adapter
from observal_cli.harness.base import _check_feature
from observal_cli.harness.opencode import OpenCodeAdapter
from observal_cli.harness.protocol import METHOD_FEATURE_MAP
from observal_shared.harness_registry import HARNESS_REGISTRY

if TYPE_CHECKING:
    from pathlib import Path

GATED_METHODS = ("scan_home", "scan_project", "get_hook_spec", "generate_hook_config", "detect_hooks")


@pytest.fixture(autouse=True)
def _load_adapters():
    ensure_loaded()


def _write_global_config(home: Path, mcp: dict[str, Any], name: str = "opencode.json") -> Path:
    config_dir = home / ".config" / "opencode"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / name
    path.write_text(json.dumps({"mcp": mcp}))
    return path


def _write_skill(skills_dir: Path, name: str, body: str) -> None:
    (skills_dir / name).mkdir(parents=True)
    (skills_dir / name / "SKILL.md").write_text(body)


def _call(adapter: OpenCodeAdapter, method: str, path: Path) -> object:
    args = {
        "scan_home": (path,),
        "scan_project": (path,),
        "get_hook_spec": (),
        "generate_hook_config": ("http://localhost:8000", "test-key"),
        "detect_hooks": (path,),
    }[method]
    return getattr(adapter, method)(*args)


# ── Registration and detection ────────────────────────────────────────────────


def test_adapter_is_registered_as_opencode():
    adapter = get_adapter("opencode")

    assert isinstance(adapter, OpenCodeAdapter)
    assert adapter.harness_name == "opencode"


def test_is_installed_requires_the_opencode_config_directory(tmp_path: Path):
    adapter = OpenCodeAdapter()
    assert adapter.is_installed(tmp_path) is False

    (tmp_path / ".config" / "opencode").mkdir(parents=True)

    assert adapter.is_installed(tmp_path) is True


# ── Home scanning ─────────────────────────────────────────────────────────────


def test_scan_home_without_opencode_directory_is_empty(tmp_path: Path):
    result = OpenCodeAdapter().scan_home(tmp_path)

    assert (result.mcps, result.skills, result.hooks, result.agents) == ([], [], [], [])


def test_scan_home_reads_local_and_remote_mcp_servers(tmp_path: Path):
    _write_global_config(
        tmp_path,
        {
            "listed": {"type": "local", "command": ["npx", "-y", "@scope/server"]},
            "split": {"command": "uvx", "args": ["tool", "--flag"]},
            "remote": {"type": "remote", "url": "https://example.com/mcp"},
            "not-a-server": "ignored",
        },
    )

    mcps = {mcp.name: mcp for mcp in OpenCodeAdapter().scan_home(tmp_path).mcps}

    assert set(mcps) == {"listed", "split", "remote"}
    assert (mcps["listed"].command, mcps["listed"].args) == ("npx", ["-y", "@scope/server"])
    assert (mcps["split"].command, mcps["split"].args) == ("uvx", ["tool", "--flag"])
    assert mcps["remote"].url == "https://example.com/mcp"
    assert all(mcp.source == "opencode:global" for mcp in mcps.values())


def test_scan_home_reads_jsonc_config_with_comments(tmp_path: Path):
    config_dir = tmp_path / ".config" / "opencode"
    config_dir.mkdir(parents=True)
    (config_dir / "opencode.jsonc").write_text(
        '{\n  // local tooling\n  "mcp": {"docs": {"command": ["docs-server"]}}\n}\n'
    )

    mcps = OpenCodeAdapter().scan_home(tmp_path).mcps

    assert [(mcp.name, mcp.command) for mcp in mcps] == [("docs", "docs-server")]


def test_scan_home_survives_malformed_config(tmp_path: Path):
    config_dir = tmp_path / ".config" / "opencode"
    config_dir.mkdir(parents=True)
    (config_dir / "opencode.json").write_text("{ not json")

    assert OpenCodeAdapter().scan_home(tmp_path).mcps == []


def test_scan_home_discovers_skills_with_descriptions(tmp_path: Path):
    skills_dir = tmp_path / ".config" / "opencode" / "skills"
    _write_skill(skills_dir, "helper", "---\nname: helper\ndescription: Does helpful things\n---\nBody")
    _write_skill(skills_dir, "bare", "No frontmatter here")
    (skills_dir / "no-skill-file").mkdir()
    (skills_dir / "stray.md").write_text("not a skill folder")

    skills = {skill.name: skill for skill in OpenCodeAdapter().scan_home(tmp_path).skills}

    assert set(skills) == {"helper", "bare"}
    assert skills["helper"].description == "Does helpful things"
    assert skills["bare"].description == ""
    assert skills["helper"].source == "opencode:global"


def test_scan_home_discovers_markdown_agents(tmp_path: Path):
    agents_dir = tmp_path / ".config" / "opencode" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "reviewer.md").write_text('---\ndescription: "Reviews code"\nmodel: gpt-5\n---\nBe direct.')
    (agents_dir / "plain.md").write_text("Just a prompt")
    (agents_dir / "notes.txt").write_text("ignored")

    agents = {agent.name: agent for agent in OpenCodeAdapter().scan_home(tmp_path).agents}

    assert set(agents) == {"reviewer", "plain"}
    assert agents["reviewer"].description == "Reviews code"
    assert agents["reviewer"].model_name == "gpt-5"
    assert agents["plain"].description == "Agent: plain"
    assert agents["plain"].model_name == ""


def test_scan_home_discovers_plugin_hooks_by_extension(tmp_path: Path):
    plugins_dir = tmp_path / ".config" / "opencode" / "plugins"
    plugins_dir.mkdir(parents=True)
    for filename in ("alpha.ts", "beta.js", "gamma.mjs", "readme.md"):
        (plugins_dir / filename).write_text("export default {}")

    hooks = OpenCodeAdapter().scan_home(tmp_path).hooks

    assert [hook.name for hook in hooks] == ["alpha", "beta", "gamma"]
    assert all(hook.event == "plugin" and hook.source == "opencode:global" for hook in hooks)


# ── Project scanning ──────────────────────────────────────────────────────────


def test_scan_project_without_opencode_files_is_empty(tmp_path: Path):
    result = OpenCodeAdapter().scan_project(tmp_path)

    assert (result.mcps, result.skills, result.hooks, result.agents) == ([], [], [], [])


def test_scan_project_discovers_every_component_type(tmp_path: Path):
    (tmp_path / "opencode.json").write_text(json.dumps({"mcp": {"proj": {"command": ["proj-server"]}}}))
    root = tmp_path / ".opencode"
    _write_skill(root / "skills", "proj-skill", "---\ndescription: Project scoped\n---\n")
    (root / "agents").mkdir()
    (root / "agents" / "proj-agent.md").write_text("---\ndescription: Project agent\n---\n")
    (root / "plugins").mkdir()
    (root / "plugins" / "proj-plugin.ts").write_text("export default {}")

    result = OpenCodeAdapter().scan_project(tmp_path)

    assert [(mcp.name, mcp.source) for mcp in result.mcps] == [("proj", "opencode:project")]
    assert [(skill.name, skill.description) for skill in result.skills] == [("proj-skill", "Project scoped")]
    assert [agent.name for agent in result.agents] == ["proj-agent"]
    assert [(hook.name, hook.source) for hook in result.hooks] == [("proj-plugin", "opencode:project")]


def test_scan_project_reads_mcp_servers_only_from_the_root_config(tmp_path: Path):
    inner = tmp_path / ".opencode"
    inner.mkdir()
    (inner / "opencode.json").write_text(json.dumps({"mcp": {"hidden": {"command": ["hidden"]}}}))

    assert OpenCodeAdapter().scan_project(tmp_path).mcps == []


# ── Hooks ─────────────────────────────────────────────────────────────────────


def test_detect_hooks_reports_installed_plugin(tmp_path: Path):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / "observal-plugin.ts").write_text("export const ObservalPlugin = {}")

    assert OpenCodeAdapter().detect_hooks(tmp_path) == "installed"


def test_detect_hooks_is_missing_without_an_observal_plugin(tmp_path: Path):
    adapter = OpenCodeAdapter()
    assert adapter.detect_hooks(tmp_path) == "missing"

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / "other.ts").write_text("export default {}")

    assert adapter.detect_hooks(tmp_path) == "missing"


def test_hook_spec_uses_plugin_format_and_opencode_events():
    spec = OpenCodeAdapter().get_hook_spec()

    assert spec.format == "plugin"
    assert {"session.created", "session.idle", "message.updated"} <= set(spec.events)


# ── Capability gating ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("method", GATED_METHODS)
def test_gated_method_runs_when_opencode_has_the_capability(method: str, tmp_path: Path):
    assert METHOD_FEATURE_MAP[method] in HARNESS_REGISTRY["opencode"]["capabilities"]

    _call(OpenCodeAdapter(), method, tmp_path)


@pytest.mark.parametrize("method", GATED_METHODS)
def test_gated_method_raises_without_its_capability(method: str, monkeypatch: pytest.MonkeyPatch):
    adapter = OpenCodeAdapter()
    capabilities = HARNESS_REGISTRY["opencode"]["capabilities"] - {METHOD_FEATURE_MAP[method]}
    monkeypatch.setitem(HARNESS_REGISTRY["opencode"], "capabilities", capabilities)

    with pytest.raises(NotSupportedError) as exc_info:
        _check_feature(adapter.harness_name, method)

    assert exc_info.value.harness_name == "opencode"
    assert exc_info.value.method_name == method


def test_unrelated_capability_does_not_gate_scanning(monkeypatch: pytest.MonkeyPatch):
    capabilities = HARNESS_REGISTRY["opencode"]["capabilities"] - {"skills"}
    monkeypatch.setitem(HARNESS_REGISTRY["opencode"], "capabilities", capabilities)

    for method in GATED_METHODS:
        _check_feature("opencode", method)
