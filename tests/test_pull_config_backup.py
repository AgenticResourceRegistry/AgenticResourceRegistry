# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""agent pull copies an existing harness config aside before changing it (#2112).

A merge that goes wrong, or a write that replaces the file, would otherwise lose the
user's previous config with no way back.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from observal_cli import cmd_pull
from observal_cli.errors import CliError

if TYPE_CHECKING:
    from pathlib import Path


def backups_of(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.observal-backup-*"))


@pytest.mark.parametrize(
    ("name", "before", "content"),
    [
        ("mcp.json", '{"mcpServers": {"mine": {"command": "a"}}}\n', {"mcpServers": {"new": {"command": "b"}}}),
        ("config.toml", '[mcp_servers.mine]\ncommand = "a"\n', {"mcp_servers": {"new": {"command": "b"}}}),
        ("config.yaml", "extensions:\n  mine:\n    cmd: a\n", {"extensions": {"new": {"cmd": "b"}}}),
    ],
)
def test_a_merge_backs_up_the_file_it_changes(tmp_path: Path, name: str, before: str, content: dict):
    path = tmp_path / name
    path.write_text(before, encoding="utf-8")
    backups: dict[Path, Path] = {}

    assert cmd_pull._write_file(path, content, merge_mcp=True, backups=backups) == "merged"

    [backup] = backups_of(path)
    assert backups == {path: backup}
    assert backup.read_text(encoding="utf-8") == before
    assert path.read_text(encoding="utf-8") != before


@pytest.mark.parametrize("content", ["new text\n", {"hooks": {"Stop": []}}])
def test_an_overwrite_backs_up_the_file_it_replaces(tmp_path: Path, content: str | dict):
    path = tmp_path / "agent.json"
    path.write_text("old text\n", encoding="utf-8")
    backups: dict[Path, Path] = {}

    assert cmd_pull._write_file(path, content, backups=backups) == "updated"

    assert [backup.read_text(encoding="utf-8") for backup in backups_of(path)] == ["old text\n"]


def test_a_new_file_gets_no_backup(tmp_path: Path):
    path = tmp_path / "mcp.json"
    backups: dict[Path, Path] = {}

    assert cmd_pull._write_file(path, {"mcpServers": {}}, merge_mcp=True, backups=backups) == "created"

    assert backups == {}
    assert backups_of(path) == []


def test_an_unchanged_file_gets_no_backup(tmp_path: Path):
    # Pulling the same agent again rewrites the same bytes; a copy per pull would only be clutter.
    path = tmp_path / "rules.md"
    path.write_text("same\n", encoding="utf-8")
    backups: dict[Path, Path] = {}

    cmd_pull._write_file(path, "same\n", backups=backups)

    assert backups_of(path) == []


def test_a_file_written_twice_in_one_pull_is_backed_up_once(tmp_path: Path):
    # Claude Code's settings.json takes both MCP servers and hooks; the backup must be the user's file.
    path = tmp_path / "settings.json"
    path.write_text('{"theme": "dark"}\n', encoding="utf-8")
    backups: dict[Path, Path] = {}

    cmd_pull._write_file(path, {"mcpServers": {"a": {"command": "a"}}}, merge_mcp=True, backups=backups)
    cmd_pull._write_file(path, {"hooks": {"Stop": [{"command": "b"}]}}, merge_mcp=True, backups=backups)

    [backup] = backups_of(path)
    assert json.loads(backup.read_text(encoding="utf-8")) == {"theme": "dark"}


def test_a_failed_backup_stops_the_pull_and_leaves_the_file_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "mcp.json"
    before = '{"mcpServers": {"mine": {"command": "a"}}}\n'
    path.write_text(before, encoding="utf-8")

    def no_space(_source, _target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cmd_pull.shutil, "copy2", no_space)

    with pytest.raises(CliError) as caught:
        cmd_pull._write_file_checked(path, {"mcpServers": {"new": {}}}, merge_mcp=True, backups={})

    assert "back up existing configuration" in caught.value.message

    assert path.read_text(encoding="utf-8") == before
    assert backups_of(path) == []


def test_the_backup_keeps_the_original_permissions(tmp_path: Path):
    # Configs can hold MCP tokens, so the copy must not be more readable than the original.
    path = tmp_path / "mcp.json"
    path.write_text("{}\n", encoding="utf-8")
    path.chmod(0o600)

    cmd_pull._write_file(path, {"mcpServers": {"a": {}}}, merge_mcp=True, backups={})

    [backup] = backups_of(path)
    assert backup.stat().st_mode & 0o777 == 0o600


def _pull(tmp_path: Path, *, dry_run: bool) -> list[tuple[str, str]]:
    adapter = MagicMock()
    adapter.reports_sessions_outside_pull.return_value = False
    written, failed = cmd_pull.write_install_snippet(
        {"mcp_config": {"path": ".mcp.json", "content": {"mcpServers": {"new": {"command": "b"}}}}},
        harness="cursor",
        adapter=adapter,
        target_dir=tmp_path,
        agent_id="agent-uuid",
        is_user_scope=False,
        dry_run=dry_run,
    )
    assert failed == []
    return written


def test_pull_reports_where_the_backup_went(tmp_path: Path):
    config = tmp_path / ".mcp.json"
    config.write_text('{"mcpServers": {"mine": {"command": "a"}}}\n', encoding="utf-8")

    [(path, status)] = _pull(tmp_path, dry_run=False)

    [backup] = backups_of(config)
    assert path == str(config)
    assert status == f"merged, backup {backup}"


def test_dry_run_makes_no_backup(tmp_path: Path):
    config = tmp_path / ".mcp.json"
    config.write_text('{"mcpServers": {}}\n', encoding="utf-8")

    assert _pull(tmp_path, dry_run=True) == [(str(config), "would write")]

    assert backups_of(config) == []


def test_the_backup_name_stays_out_of_harness_globs(tmp_path: Path):
    # Kiro loads every *.json in its hooks folder and Claude Code every *.md agent; a copy must match neither.
    path = tmp_path / "observal.json"
    path.write_text("{}\n", encoding="utf-8")

    cmd_pull._write_file(path, "[]\n", backups={})

    assert list(tmp_path.glob("*.json")) == [path]
    assert len(backups_of(path)) == 1
