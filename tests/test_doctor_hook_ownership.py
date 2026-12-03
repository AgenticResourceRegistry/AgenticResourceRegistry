# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""doctor patch and cleanup only touch Observal's own hooks in shared hooks.json files.

Cursor and Codex keep one hooks.json for every tool. Patch and cleanup used to treat any
command containing "session_push" as Observal's, so another tool's hook with a module of
that name was deleted without warning.
"""

import json
from pathlib import Path

import pytest

from observal_cli.cmd_doctor import _cleanup_codex, _cleanup_cursor, _is_observal_push, _patch_codex, _patch_cursor
from observal_cli.harness import ensure_loaded

OTHER = "python -m my_company.session_push --harness internal"
OURS = "/usr/bin/python3 -I -m observal_cli.hooks.session_push"
# What an older CLI wrote before the interpreter flags changed.
STALE = "python3 -m observal_cli.hooks.session_push"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    ensure_loaded()
    return tmp_path


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def read_hooks(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["hooks"]


def test_cursor_patch_replaces_our_stale_entry_and_keeps_another_tools(tmp_path: Path):
    hooks_path = tmp_path / ".cursor/hooks.json"
    other = {"command": OTHER, "type": "command"}
    write_json(hooks_path, {"hooks": {"stop": [other, {"command": f"{STALE} --harness cursor", "type": "command"}]}})

    assert _patch_cursor(dry_run=False) is True

    commands = [entry["command"] for entry in read_hooks(hooks_path)["stop"]]
    assert commands[0] == OTHER
    assert len(commands) == 2
    assert "hooks.session_push --harness cursor" in commands[1] and not commands[1].startswith(STALE)


def test_cursor_cleanup_keeps_another_tools_session_push_hook(tmp_path: Path):
    hooks_path = tmp_path / ".cursor/hooks.json"
    other = {"command": OTHER}
    write_json(hooks_path, {"hooks": {"stop": [other, {"command": f"{OURS} --harness cursor"}]}})

    assert _cleanup_cursor(dry_run=False) is True

    assert read_hooks(hooks_path)["stop"] == [other]


def test_cursor_cleanup_reports_nothing_when_only_another_tools_hook_is_there(tmp_path: Path):
    hooks_path = tmp_path / ".cursor/hooks.json"
    write_json(hooks_path, {"hooks": {"stop": [{"command": OTHER}]}})

    assert _cleanup_cursor(dry_run=False) is False

    assert read_hooks(hooks_path)["stop"] == [{"command": OTHER}]


def test_codex_patch_replaces_our_stale_handler_and_keeps_another_tools_in_the_same_group(tmp_path: Path):
    hooks_path = tmp_path / ".codex/hooks.json"
    other = {"type": "command", "command": OTHER}
    stale = {"type": "command", "command": f"{STALE} --harness codex"}
    write_json(hooks_path, {"hooks": {"Stop": [{"hooks": [other, stale]}]}})

    assert _patch_codex(dry_run=False) is True

    groups = read_hooks(hooks_path)["Stop"]
    assert groups[0] == {"hooks": [other]}
    commands = [hook["command"] for group in groups for hook in group["hooks"]]
    assert stale["command"] not in commands
    assert sum("hooks.session_push --harness codex" in command for command in commands) == 1


def test_codex_cleanup_removes_only_our_handler_from_a_mixed_group(tmp_path: Path):
    hooks_path = tmp_path / ".codex/hooks.json"
    other = {"type": "command", "command": OTHER}
    ours = {"type": "command", "command": f"{OURS} --harness codex"}
    other_group = {"matcher": "*", "hooks": [{"type": "command", "command": OTHER}]}
    write_json(hooks_path, {"hooks": {"Stop": [{"matcher": "*", "hooks": [other, ours]}, other_group]}})

    assert _cleanup_codex(dry_run=False) is True

    assert read_hooks(hooks_path)["Stop"] == [{"matcher": "*", "hooks": [other]}, other_group]


def test_codex_cleanup_drops_a_group_left_empty(tmp_path: Path):
    hooks_path = tmp_path / ".codex/hooks.json"
    other_group = {"hooks": [{"type": "command", "command": OTHER}]}
    ours_group = {"hooks": [{"type": "command", "command": f"{OURS} --harness codex"}]}
    write_json(hooks_path, {"hooks": {"Stop": [other_group, ours_group], "UserPromptSubmit": [ours_group]}})

    assert _cleanup_codex(dry_run=False) is True

    assert read_hooks(hooks_path) == {"Stop": [other_group]}


@pytest.mark.parametrize(
    ("command", "ours"),
    [
        (OURS, True),
        (STALE, True),
        # The Windows launcher runs the module from -c code when it has to set the package root.
        (
            '"C:/Python/python.exe" -I -c "import sys;sys.path.insert(0,x);'
            "import runpy;runpy.run_module('observal_cli.hooks.session_push',run_name='__main__')\"",
            True,
        ),
        (OTHER, False),
        # Mentioning the package is not running it.
        ("python -c \"print('observal_cli.hooks.audit')\"", False),
        ("echo observal_cli.hooks.session_push", False),
    ],
)
def test_ownership_follows_the_module_the_command_runs(command: str, ours: bool):
    assert _is_observal_push({"command": command}) is ours


def test_codex_cleanup_leaves_a_group_without_a_hooks_list_alone(tmp_path: Path):
    hooks_path = tmp_path / ".codex/hooks.json"
    odd_group = {"matcher": "*", "command": OTHER}
    ours_group = {"hooks": [{"type": "command", "command": f"{OURS} --harness codex"}]}
    write_json(hooks_path, {"hooks": {"Stop": [odd_group, ours_group]}})

    assert _cleanup_codex(dry_run=False) is True

    assert read_hooks(hooks_path) == {"Stop": [odd_group]}


@pytest.mark.parametrize("env", [None, {"OBSERVAL_HOOK_TEST": "1"}])
def test_every_command_the_launcher_writes_counts_as_ours(env: dict[str, str] | None):
    from observal_cli.shared import launcher

    module = "observal_cli.hooks.session_push"
    # With an env the Windows form switches from -m to -c code, so both shapes are covered.
    for command in (launcher.posix_module_command(module), launcher.windows_module_command(module, env)):
        assert _is_observal_push({"command": f"{command} --harness codex"}), command
