# SPDX-FileCopyrightText: 2026 Himanshu Khandelwal
# SPDX-License-Identifier: Apache-2.0

"""Tests for the GitHub Copilot (VS Code) CLI harness adapter.

Covers what ``test_copilot_integration.py`` leaves out:
* MCP scan edge cases in home and project scope
* rich discovery of ``.vscode/mcp.json``
* the MCP-only scan depth
* capability and headless gating
* the hook spec and hook detection from a ``.vscode`` config dir
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from observal_cli.discovery.models import AdapterDiscoveryResult, DiagnosticCode, DiscoveryScope
from observal_cli.harness import METHOD_FEATURE_MAP, NotSupportedError, ScanResult
from observal_cli.harness.base import _check_feature
from observal_cli.harness.copilot import CopilotAdapter
from observal_cli.harness.protocol import HeadlessRequest
from observal_shared.harness_registry import HARNESS_REGISTRY

SCOPES = ["home", "project"]


@pytest.fixture(autouse=True)
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``Path.home`` at an empty directory so no test reads the real one."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _write(path: Path, content: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def _write_mcp_config(root: Path, content: object) -> Path:
    return _write(root / ".vscode" / "mcp.json", content)


def _scan(scope: str, root: Path) -> ScanResult:
    adapter = CopilotAdapter()
    return adapter.scan_home(root) if scope == "home" else adapter.scan_project(root)


def _discover(scope: str, root: Path) -> AdapterDiscoveryResult:
    adapter = CopilotAdapter()
    return adapter.discover_home(root) if scope == "home" else adapter.discover_project(root)


@pytest.mark.parametrize("scope", SCOPES)
class TestMcpScan:
    """scan_home() and scan_project() read the same ``.vscode/mcp.json`` shapes."""

    @pytest.mark.parametrize("key", ["servers", "mcpServers"])
    def test_reads_stdio_server_under_either_key(self, tmp_path: Path, scope: str, key: str) -> None:
        _write_mcp_config(tmp_path, {key: {"files": {"command": "npx", "args": ["-y", "files-mcp"]}}})

        mcps = _scan(scope, tmp_path).mcps

        assert [(mcp.name, mcp.command, mcp.args, mcp.url) for mcp in mcps] == [
            ("files", "npx", ["-y", "files-mcp"], None)
        ]

    def test_reads_url_server_without_command(self, tmp_path: Path, scope: str) -> None:
        _write_mcp_config(tmp_path, {"servers": {"remote": {"type": "http", "url": "https://example.com/mcp"}}})

        mcps = _scan(scope, tmp_path).mcps

        assert [(mcp.name, mcp.command, mcp.args, mcp.url) for mcp in mcps] == [
            ("remote", None, [], "https://example.com/mcp")
        ]

    def test_source_names_the_scope(self, tmp_path: Path, scope: str) -> None:
        _write_mcp_config(tmp_path, {"servers": {"files": {"command": "npx"}}})

        mcps = _scan(scope, tmp_path).mcps

        assert [mcp.source for mcp in mcps] == ["copilot:global" if scope == "home" else "copilot:project"]

    def test_malformed_json_returns_empty_result(self, tmp_path: Path, scope: str) -> None:
        _write_mcp_config(tmp_path, "{not json")

        assert _scan(scope, tmp_path) == ScanResult()

    def test_non_dict_server_entries_are_skipped(self, tmp_path: Path, scope: str) -> None:
        servers = {"text": "npx", "array": ["npx"], "empty": None, "valid": {"command": "node"}}
        _write_mcp_config(tmp_path, {"servers": servers})

        assert [mcp.name for mcp in _scan(scope, tmp_path).mcps] == ["valid"]

    def test_skills_hooks_and_agents_are_not_scanned(self, tmp_path: Path, scope: str) -> None:
        """Copilot scans are MCP-only, even when its other files are present."""
        _write_mcp_config(tmp_path, {"servers": {"files": {"command": "npx"}}})
        hooks = {"hooks": {"Stop": [{"type": "command", "command": "echo done"}]}}
        skill = "---\nname: helper\ndescription: Helps\n---\n"
        for config_dir in (".github", ".copilot"):
            _write(tmp_path / config_dir / "skills" / "helper" / "SKILL.md", skill)
            _write(tmp_path / config_dir / "hooks" / "hooks.json", hooks)
        _write(tmp_path / ".github" / "agents" / "reviewer.agent.md", "---\nname: reviewer\n---\nReview.")

        result = _scan(scope, tmp_path)

        assert [mcp.name for mcp in result.mcps] == ["files"]
        assert result.skills == []
        assert result.hooks == []
        assert result.agents == []


@pytest.mark.parametrize("scope", SCOPES)
class TestMcpDiscovery:
    """discover_home() and discover_project() return evidence for ``.vscode/mcp.json``."""

    @pytest.mark.parametrize("key", ["servers", "mcpServers"])
    def test_returns_mcps_with_scope_and_source(self, tmp_path: Path, scope: str, key: str) -> None:
        servers = {
            "files": {"command": "npx", "args": ["-y", "files-mcp"]},
            "remote": {"type": "http", "url": "https://example.com/mcp"},
        }
        config_path = _write_mcp_config(tmp_path, {key: servers})

        result = _discover(scope, tmp_path)

        assert [(item.component.name, item.component.command, item.component.url) for item in result.evidence] == [
            ("files", "npx", None),
            ("remote", None, "https://example.com/mcp"),
        ]
        expected_source = "copilot:global" if scope == "home" else "copilot:project"
        expected_scope = DiscoveryScope.USER if scope == "home" else DiscoveryScope.PROJECT
        assert {item.component.source for item in result.evidence} == {expected_source}
        assert {item.scope for item in result.evidence} == {expected_scope}
        assert {item.source_path for item in result.evidence} == {config_path}
        assert result.diagnostics == []

    def test_malformed_json_reports_a_diagnostic(self, tmp_path: Path, scope: str) -> None:
        _write_mcp_config(tmp_path, "{not json")

        result = _discover(scope, tmp_path)

        assert result.evidence == []
        assert [item.code for item in result.diagnostics] == [DiagnosticCode.METADATA_MALFORMED]


class TestGating:
    """Operations Copilot does not support raise NotSupportedError."""

    def test_headless_command_is_not_supported(self, tmp_path: Path) -> None:
        request = HeadlessRequest(
            agent_name="reviewer",
            instructions="Review code.",
            message="Review src/",
            workdir=tmp_path,
            scratch_dir=tmp_path,
            session_id="11111111-1111-1111-1111-111111111111",
        )

        assert not HARNESS_REGISTRY["copilot"].get("headless_run")
        with pytest.raises(NotSupportedError, match="copilot does not support headless_command"):
            CopilotAdapter().headless_command(request)

    @pytest.mark.parametrize("dropped", ["mcp_servers", "hooks"])
    def test_dropping_a_capability_gates_only_its_methods(self, monkeypatch: pytest.MonkeyPatch, dropped: str) -> None:
        # CopilotAdapter's overrides do not run the gate themselves, so check it directly.
        registry = HARNESS_REGISTRY["copilot"]
        monkeypatch.setitem(registry, "capabilities", registry["capabilities"] - {dropped})

        for method, capability in METHOD_FEATURE_MAP.items():
            if capability == dropped:
                with pytest.raises(NotSupportedError, match=f"copilot does not support {method}"):
                    _check_feature("copilot", method)
            else:
                _check_feature("copilot", method)


class TestHooks:
    """Hook spec and hook detection from a ``.vscode`` config dir."""

    def test_hook_spec_lists_events_and_markers(self) -> None:
        spec = CopilotAdapter().get_hook_spec()

        assert spec.events == ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]
        assert spec.format == "command"
        assert spec.markers == ["observal", "OBSERVAL"]

    @pytest.mark.parametrize(
        ("hooks_dir", "command", "expected"),
        [
            (".github/hooks", "python -m observal_cli.hooks.session_push --harness copilot", "installed"),
            (".github/hooks", "echo done", "missing"),
            (".vscode", "python -m observal_cli.hooks.session_push --harness copilot", "missing"),
        ],
    )
    def test_vscode_config_dir_resolves_to_github_hooks(
        self, tmp_path: Path, hooks_dir: str, command: str, expected: str
    ) -> None:
        project = tmp_path / "project"
        (project / ".vscode").mkdir(parents=True)
        _write(project / hooks_dir / "observal.json", {"hooks": {"Stop": [{"type": "command", "command": command}]}})

        assert CopilotAdapter().detect_hooks(project / ".vscode") == expected
