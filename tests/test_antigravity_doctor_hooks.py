# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Doctor must replace an Antigravity hook command written by an older CLI, not trust its name.

``observal-telemetry`` was written with an unquoted ``wsl.exe <python>`` command before the
interpreter was quoted. An install made then keeps that command, so patch and check have to compare
the command itself: a name match left a broken hook reported as healthy.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

import pytest

from observal_cli import cmd_doctor
from observal_cli.harness_specs import antigravity_hooks_spec
from observal_cli.shared import utils

if TYPE_CHECKING:
    from pathlib import Path

_NAME = antigravity_hooks_spec._OBSERVAL_HOOK_NAME
_MODULE = "observal_cli.hooks.antigravity_session_push"
_EVENTS = ("PreInvocation", "Stop")


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An Antigravity config folder, with this CLI's interpreter in a path that needs quoting."""
    monkeypatch.setattr(antigravity_hooks_spec, "_under_wsl", lambda: True)
    monkeypatch.setattr(sys, "executable", "/home/me/My Tools/venv/bin/python")
    monkeypatch.setattr(utils, "resolve_antigravity_config_dir", lambda: tmp_path)
    return tmp_path


def _desired() -> dict:
    return antigravity_hooks_spec.build_antigravity_hooks()


def _stale_group() -> dict:
    """What an older CLI wrote: the interpreter path, unquoted and without ``-e``."""
    command = f"wsl.exe {sys.executable} -I -m {_MODULE}"
    return {event: [{"type": "command", "command": command, "timeout": 30}] for event in _EVENTS}


def _write(config_dir: Path, data: dict) -> Path:
    path = config_dir / "hooks.json"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _doctor_check() -> tuple[list[str], list[str]]:
    issues: list[str] = []
    warnings: list[str] = []
    cmd_doctor._check_antigravity(issues, warnings)
    return issues, warnings


def test_patch_rewrites_a_command_written_by_an_older_cli(config_dir: Path):
    path = _write(config_dir, {_NAME: _stale_group()})

    assert cmd_doctor._patch_antigravity(dry_run=False) is True

    assert json.loads(path.read_text(encoding="utf-8")) == _desired()


def test_patch_dry_run_reports_the_rewrite_and_changes_nothing(config_dir: Path):
    path = _write(config_dir, {_NAME: _stale_group()})
    before = path.read_bytes()

    assert cmd_doctor._patch_antigravity(dry_run=True) is True

    assert path.read_bytes() == before


def test_patch_leaves_a_current_command_alone(config_dir: Path):
    path = _write(config_dir, _desired())
    before = path.read_bytes()

    assert cmd_doctor._patch_antigravity(dry_run=False) is False

    assert path.read_bytes() == before


def test_patch_keeps_hooks_that_are_not_ours(config_dir: Path):
    mine = {"type": "command", "command": "my-tool --flag", "timeout": 5}
    path = _write(config_dir, {_NAME: _stale_group(), "my-hooks": {"Stop": [mine]}})

    assert cmd_doctor._patch_antigravity(dry_run=False) is True

    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["my-hooks"] == {"Stop": [mine]}
    assert written[_NAME] == _desired()[_NAME]


def test_patch_installs_when_there_is_no_hooks_file(config_dir: Path):
    assert cmd_doctor._patch_antigravity(dry_run=False) is True

    assert json.loads((config_dir / "hooks.json").read_text(encoding="utf-8")) == _desired()


def test_check_reports_a_command_written_by_an_older_cli(config_dir: Path):
    _write(config_dir, {_NAME: _stale_group()})

    issues, warnings = _doctor_check()

    assert issues == []
    assert len(warnings) == 1
    assert "doctor patch --harness antigravity" in warnings[0]


def test_check_accepts_the_current_command(config_dir: Path):
    _write(config_dir, _desired())

    assert _doctor_check() == ([], [])


def test_check_still_reports_a_missing_hook(config_dir: Path):
    _write(config_dir, {"my-hooks": {}})

    _issues, warnings = _doctor_check()

    assert len(warnings) == 1
