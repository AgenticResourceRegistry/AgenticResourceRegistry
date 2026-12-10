# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""agent pull copies an existing harness config aside before changing it (#2112).

A merge that goes wrong, or a write that replaces the file, would otherwise lose the
user's previous config with no way back.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from observal_cli import agent_hooks, cmd_pull
from observal_cli.errors import CliError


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
    backups: dict[Path, Path | None] = {}

    assert cmd_pull._write_file(path, content, merge_mcp=True, backups=backups) == "merged"

    [backup] = backups_of(path)
    assert backups == {path: backup}
    assert backup.read_text(encoding="utf-8") == before
    assert path.read_text(encoding="utf-8") != before


@pytest.mark.parametrize("content", ["new text\n", {"hooks": {"Stop": []}}])
def test_an_overwrite_backs_up_the_file_it_replaces(tmp_path: Path, content: str | dict):
    path = tmp_path / "agent.json"
    path.write_text("old text\n", encoding="utf-8")
    backups: dict[Path, Path | None] = {}

    assert cmd_pull._write_file(path, content, backups=backups) == "updated"

    assert [backup.read_text(encoding="utf-8") for backup in backups_of(path)] == ["old text\n"]


def test_a_new_file_gets_no_backup(tmp_path: Path):
    path = tmp_path / "mcp.json"
    backups: dict[Path, Path | None] = {}

    assert cmd_pull._write_file(path, {"mcpServers": {}}, merge_mcp=True, backups=backups) == "created"

    assert backups == {path: None}
    assert backups_of(path) == []


def test_a_file_this_pull_created_is_not_backed_up_when_changed_again(tmp_path: Path):
    # The second snippet would otherwise back up Observal's own output from the first.
    path = tmp_path / "settings.json"
    backups: dict[Path, Path | None] = {}

    cmd_pull._write_file(path, {"mcpServers": {"a": {"command": "a"}}}, merge_mcp=True, backups=backups)
    cmd_pull._write_file(path, {"hooks": {"Stop": [{"command": "b"}]}}, merge_mcp=True, backups=backups)

    assert backups_of(path) == []


def test_an_unchanged_file_with_windows_newlines_gets_no_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # On Windows the text-mode write turns each newline into CRLF, so that is what "unchanged" means.
    path = tmp_path / "rules.md"
    path.write_bytes(b"line one\r\nline two\r\n")
    monkeypatch.setattr(os, "linesep", "\r\n")

    cmd_pull._replace_config_text(path, "line one\nline two\n", {})

    assert backups_of(path) == []


def test_an_unchanged_file_gets_no_backup(tmp_path: Path):
    # Pulling the same agent again rewrites the same bytes; a copy per pull would only be clutter.
    path = tmp_path / "rules.md"
    path.write_text("same\n", encoding="utf-8")
    backups: dict[Path, Path | None] = {}

    cmd_pull._write_file(path, "same\n", backups=backups)

    assert backups_of(path) == []


def test_a_file_written_twice_in_one_pull_is_backed_up_once(tmp_path: Path):
    # Claude Code's settings.json takes both MCP servers and hooks; the backup must be the user's file.
    path = tmp_path / "settings.json"
    path.write_text('{"theme": "dark"}\n', encoding="utf-8")
    backups: dict[Path, Path | None] = {}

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

    monkeypatch.setattr(cmd_pull.shutil, "copyfileobj", no_space)

    with pytest.raises(CliError) as caught:
        cmd_pull._write_file_checked(path, {"mcpServers": {"new": {}}}, merge_mcp=True, backups={})

    assert "back up existing configuration" in caught.value.message

    assert path.read_text(encoding="utf-8") == before
    assert backups_of(path) == []


def test_an_unreadable_config_stops_the_pull_before_any_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "mcp.json"
    path.write_text("{}\n", encoding="utf-8")
    real_read_bytes = Path.read_bytes

    def unreadable(self):
        if self == path:
            raise PermissionError(13, "Permission denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    with pytest.raises(cmd_pull.ConfigBackupError, match="cannot read"):
        cmd_pull._replace_config_text(path, "[]\n", {})

    assert path.read_text(encoding="utf-8") == "{}\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_the_backup_is_private_while_it_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # shutil.copy2 wrote the content under the umask and fixed the mode afterwards, so a 0600
    # config holding tokens was briefly readable by other users through its backup.
    path = tmp_path / "mcp.json"
    path.write_text('{"mcpServers": {"a": {"env": {"TOKEN": "secret"}}}}\n', encoding="utf-8")
    path.chmod(0o600)
    modes: list[int] = []
    real_copy = cmd_pull.shutil.copyfileobj

    def watch(source, target):
        modes.append(os.fstat(target.fileno()).st_mode & 0o777)
        real_copy(source, target)

    monkeypatch.setattr(cmd_pull.shutil, "copyfileobj", watch)

    cmd_pull._replace_config_text(path, "{}\n", {})

    assert modes == [0o600]


def test_the_backup_never_reuses_a_file_already_at_its_path(tmp_path: Path):
    path = tmp_path / "mcp.json"
    path.write_text("{}\n", encoding="utf-8")
    squatter = tmp_path / "mcp.json.observal-backup-x"
    squatter.write_text("not ours\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        cmd_pull._copy_aside(path, squatter)

    assert squatter.read_text(encoding="utf-8") == "not ours\n"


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


def _pull_prompt(tmp_path: Path) -> list[tuple[str, str]]:
    adapter = MagicMock()
    adapter.reports_sessions_outside_pull.return_value = False
    written, failed = cmd_pull.write_install_snippet(
        {"prompt_files": [{"path": ".github/prompts/a.prompt.md", "content": "new\n"}]},
        harness="cursor",
        adapter=adapter,
        target_dir=tmp_path,
        agent_id="agent-uuid",
        is_user_scope=False,
        dry_run=False,
    )
    assert failed == []
    return written


def test_pull_reports_the_backup_of_a_prompt_file_it_replaces(tmp_path: Path):
    prompt = tmp_path / ".github" / "prompts" / "a.prompt.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("old\n", encoding="utf-8")

    [(path, status)] = _pull_prompt(tmp_path)

    [backup] = backups_of(prompt)
    assert path == str(prompt)
    assert status == f"updated, backup {backup}"
    assert backup.read_text(encoding="utf-8") == "old\n"


def test_pull_reports_a_new_prompt_file_as_created_without_a_backup(tmp_path: Path):
    prompt = tmp_path / ".github" / "prompts" / "a.prompt.md"

    assert _pull_prompt(tmp_path) == [(str(prompt), "created")]

    assert backups_of(prompt) == []


def _hook_request(path: Path, original: dict | None, data: dict) -> SimpleNamespace:
    """What _apply_agent_hooks needs from a request: the settings path and a plan to write."""
    plan = SimpleNamespace(changed=True, original=original, data=data)
    return SimpleNamespace(path=path, plan=lambda: plan)


def test_claude_code_settings_are_backed_up_before_the_hooks_replace_them(tmp_path: Path):
    settings = tmp_path / "settings.json"
    before = '{"permissions": {"allow": ["Bash(ls)"]}}\n'
    settings.write_text(before, encoding="utf-8")
    written: list[tuple[str, str]] = []

    cmd_pull._apply_agent_hooks(_hook_request(settings, json.loads(before), {"hooks": {}}), written, [])

    [backup] = backups_of(settings)
    assert written == [(str(settings), f"updated, backup {backup}")]
    assert backup.read_text(encoding="utf-8") == before
    assert json.loads(settings.read_text(encoding="utf-8")) == {"hooks": {}}


def test_new_claude_code_settings_get_no_backup(tmp_path: Path):
    settings = tmp_path / "settings.json"
    written: list[tuple[str, str]] = []

    cmd_pull._apply_agent_hooks(_hook_request(settings, None, {"hooks": {}}), written, [])

    assert written == [(str(settings), "created")]
    assert backups_of(settings) == []


def test_a_failed_settings_backup_leaves_the_settings_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = tmp_path / "settings.json"
    before = '{"permissions": {}}\n'
    settings.write_text(before, encoding="utf-8")

    def refuse(path: Path, backup: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cmd_pull, "_copy_aside", refuse)

    with pytest.raises(CliError):
        cmd_pull._apply_agent_hooks(_hook_request(settings, json.loads(before), {"hooks": {}}), [], [])

    assert settings.read_text(encoding="utf-8") == before


def _fail_the_replace(monkeypatch: pytest.MonkeyPatch) -> None:
    def disk_full(_path: Path, _content: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cmd_pull, "_atomic_write_text", disk_full)


def test_a_failed_write_does_not_leave_a_backup_the_user_was_never_told_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "mcp.json"
    before = '{"mcpServers": {"mine": {"command": "a"}}}\n'
    path.write_text(before, encoding="utf-8")
    _fail_the_replace(monkeypatch)

    backups: dict[Path, Path | None] = {}
    with pytest.raises(CliError):
        cmd_pull._write_file_checked(path, {"mcpServers": {"new": {}}}, merge_mcp=True, backups=backups)

    # The file is untouched, so a copy of it would only be clutter that the error message never mentions.
    assert path.read_text(encoding="utf-8") == before
    assert backups_of(path) == []
    assert path not in backups


def test_a_failed_second_write_keeps_the_backup_the_first_one_made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "mcp.json"
    before = '{"mcpServers": {"mine": {"command": "a"}}}\n'
    path.write_text(before, encoding="utf-8")
    backups: dict[Path, Path | None] = {}
    cmd_pull._write_file_checked(path, {"mcpServers": {"one": {}}}, merge_mcp=True, backups=backups)
    [first] = backups_of(path)

    _fail_the_replace(monkeypatch)
    with pytest.raises(CliError):
        cmd_pull._write_file_checked(path, {"mcpServers": {"two": {}}}, merge_mcp=True, backups=backups)

    # By now the file already holds Observal's first change, so this copy is the only record of the user's original.
    assert backups_of(path) == [first]
    assert backups[path] == first
    assert json.loads(first.read_text(encoding="utf-8")) == json.loads(before)


def test_a_failed_settings_write_does_not_leave_a_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = tmp_path / "settings.json"
    before = '{"permissions": {}}\n'
    settings.write_text(before, encoding="utf-8")

    def refuse(_path: Path, _data: dict) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(agent_hooks, "write_settings", refuse)

    with pytest.raises(CliError):
        cmd_pull._apply_agent_hooks(_hook_request(settings, json.loads(before), {"hooks": {}}), [], [])

    assert settings.read_text(encoding="utf-8") == before
    assert backups_of(settings) == []
