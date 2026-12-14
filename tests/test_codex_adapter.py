# SPDX-FileCopyrightText: 2026 whalefal1
# SPDX-License-Identifier: Apache-2.0

"""Tests for Codex CLI resource discovery and capability checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from observal_cli.harness.base import _check_feature
from observal_cli.harness.codex import CodexAdapter
from observal_cli.harness.protocol import HeadlessRequest, NotSupportedError
from observal_cli.layer import _discover_files
from observal_shared.harness_registry import HARNESS_REGISTRY


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".codex").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    return tmp_path


def test_scans_keep_user_and_project_servers_separate(home: Path):
    project = home / "project"
    (project / ".codex").mkdir(parents=True)
    (home / ".codex/config.toml").write_text('[mcp.servers.local]\ncommand = "python"\nargs = ["server.py"]\n')
    (project / ".codex/config.toml").write_text('[mcp.servers.remote]\nurl = "https://example.org/mcp"\n')
    adapter = CodexAdapter()

    (local,) = adapter.scan_home(home).mcps
    (remote,) = adapter.scan_project(project).mcps

    assert (local.name, local.command, local.args, local.source) == ("local", "python", ["server.py"], "codex:global")
    assert (remote.name, remote.url, remote.source) == ("remote", "https://example.org/mcp", "codex:project")


@pytest.mark.parametrize("content", [None, "[broken"])
def test_home_scan_handles_missing_or_invalid_config(home: Path, content: str | None):
    if content is not None:
        (home / ".codex/config.toml").write_text(content)

    assert CodexAdapter().scan_home(home).mcps == []


def test_inventory_reads_native_mcp_servers(home: Path):
    (home / ".codex/config.toml").write_text('[mcp_servers.docs]\nurl = "https://example.org/docs"\n')

    (entry,) = CodexAdapter().discover_home(home).evidence

    assert entry.component.name == "docs"
    assert entry.component.url == "https://example.org/docs"


def test_bundled_skill_targets_the_shared_user_directory(home: Path):
    plan = CodexAdapter().plan_bundled_skill_install("review", home, frozenset({"codex"}))

    assert plan is not None
    assert plan.target == home / ".agents/skills/review/SKILL.md"


@pytest.mark.parametrize(
    ("command", "expected"),
    [("python -m observal_cli.hooks.session_push --harness codex", "installed"), ("echo done", "missing")],
)
def test_detect_hooks_distinguishes_observal_from_other_commands(home: Path, command: str, expected: str):
    config_dir = home / ".codex"
    group = {"hooks": [{"type": "command", "command": command}]}
    (config_dir / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [group]}}))

    assert CodexAdapter().detect_hooks(config_dir) == expected


@pytest.mark.parametrize(
    ("feature", "method"),
    [
        ("mcp_servers", "scan_home"),
        ("mcp_servers", "scan_project"),
        ("hooks", "get_hook_spec"),
        ("hooks", "generate_hook_config"),
        ("hooks", "detect_hooks"),
    ],
)
def test_capability_gate_rejects_disabled_feature(monkeypatch: pytest.MonkeyPatch, feature: str, method: str):
    harness = CodexAdapter().harness_name
    spec = HARNESS_REGISTRY[harness]
    _check_feature(harness, method)
    monkeypatch.setitem(spec, "capabilities", spec["capabilities"] - {feature})

    with pytest.raises(NotSupportedError, match=f"codex does not support {method}"):
        _check_feature(harness, method)


# Codex project skills are discovered by the layer scanner, outside scan_project().
def test_layer_discovers_project_skill(home: Path):
    project = home / "project"
    skill = project / ".agents/skills/review/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: review\ndescription: Review changes\n---\n")
    skill.with_name("notes.md").write_text("Not a skill manifest")

    files = _discover_files(CodexAdapter().harness_name, str(project))

    assert files == [(skill.resolve(), f"project:{skill.relative_to(project)}")]


def test_headless_command_rejects_disabled_capability(home: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = CodexAdapter()
    request = HeadlessRequest(
        agent_name="review",
        instructions="Review changes",
        message="Check this diff",
        workdir=home,
        scratch_dir=home,
        session_id="test",
    )
    monkeypatch.setitem(HARNESS_REGISTRY[adapter.harness_name], "headless_run", False)

    with pytest.raises(NotSupportedError, match="codex does not support headless_command"):
        adapter.headless_command(request)
