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

from observal_cli.cmd_doctor import _cleanup_codex, _cleanup_cursor, _patch_codex, _patch_cursor
from observal_cli.harness import ensure_loaded
from observal_cli.shared.hook_ownership import is_observal_hook_handler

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
            '"C:/Python/python.exe" -I -c "import sys;sys.path.insert(0,\'C:/trusted/source\');'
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
    assert is_observal_hook_handler({"command": command}) is ours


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
        assert is_observal_hook_handler({"command": f"{command} --harness codex"}), command


@pytest.mark.parametrize(
    "command",
    [
        'echo "python -m observal_cli.hooks.audit"',
        "python -c \"print('python -m observal_cli.hooks.audit')\"",
        "echo \"runpy.run_module('observal_cli.hooks.session_push')\"",
        'python -m other_tool --description "python -m observal_cli.hooks.session_push"',
        'python other_tool.py "-m observal_cli.hooks.session_push"',
        "python -c \"import runpy;print('foreign');runpy.run_module('observal_cli.hooks.session_push',run_name='__main__')\"",
        "python -m observal_cli.hooks.session_push && foreign_tool",
        "foreign_tool; python -m observal_cli.hooks.session_push",
        "python -m observal_cli.hooks.session_push | foreign_tool",
        "python -c \"exec('import observal_cli.hooks.session_push')\"",
        # Something after our module that the launcher does not write makes the handler the user's:
        # deleting it would delete their part too.
        # A shell newline is executable syntax, even if shlex can flatten the
        # second command into an otherwise valid launcher argument.
        f"{OURS} --harness cursor\npython -m my_company.session_push",
        f"{OURS} --harness cursor\r\npython -m my_company.session_push",
        f"{OURS} --harness\nmy_company_tool",
        f"{OURS} --harness\r\nmy_company_tool",
        f"{OURS} --harness\rmy_company_tool",
        f"{OURS} --harness codex " + "\\\n" + "my_company_tool",
        # Preserve unknown multiline forms rather than trying to execute/repair them.
        f"FOO=literal\n{OURS} --harness codex",
        "& 'python' '-m' 'observal_cli.hooks.session_push' --harness\nmy_company_tool",
        f'AUDIT_ID="$(my_tool)" {OURS} --harness codex',
        f'{OURS} --harness codex "$(my_tool)"',
        f'{OURS} --harness codex "`my_tool`"',
        f"{OURS} --harness codex $(my_tool session_push)",
        f"{OURS} --harness codex `my_tool`",
        f"{OURS} --harness codex $HOME",
        f'{OURS} --harness "$(my_tool)"',
        f"{OURS} --harness codex --extra-flag value",
        f"{OURS} --harness codex extra-word",
        f"{OURS} --harness",
        f"{OURS} --placement standalone --harness",
        # The same before it: an assignment with an expansion is not a value the launcher writes.
        f"FOO=$(my_tool) {OURS} --harness codex",
        f"FOO=`my_tool` {OURS} --harness codex",
        # And after the Windows -c form.
        (
            '"C:/Python/python.exe" -I -c "import runpy;'
            "runpy.run_module('observal_cli.hooks.session_push',run_name='__main__')\" --harness codex $(my_tool)"
        ),
    ],
)
@pytest.mark.parametrize("harness", ["cursor", "codex"])
@pytest.mark.parametrize("operation", ["patch", "cleanup"])
def test_ambiguous_foreign_handlers_survive(command, harness, operation, tmp_path):
    foreign = {"command": command, "type": "command", "timeout": 17}
    path = tmp_path / f".{harness}" / "hooks.json"
    event = "stop" if harness == "cursor" else "Stop"
    entries = [foreign] if harness == "cursor" else [{"matcher": "*", "hooks": [foreign], "custom": "keep"}]
    write_json(path, {"hooks": {event: entries}})
    functions = {
        ("cursor", "patch"): _patch_cursor,
        ("cursor", "cleanup"): _cleanup_cursor,
        ("codex", "patch"): _patch_codex,
        ("codex", "cleanup"): _cleanup_codex,
    }
    functions[harness, operation](dry_run=False)
    result = read_hooks(path)[event]
    assert result[0] == entries[0]
    assert not is_observal_hook_handler(foreign)


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("env", [None, {"OBSERVAL_AGENT_ID": "fixture-agent"}])
def test_real_generated_platform_forms_are_owned(installed, env, monkeypatch):
    from observal_cli.shared import launcher

    monkeypatch.setattr(launcher, "importable_in_isolation", lambda: installed)
    module = "observal_cli.hooks.session_push"
    for command in (
        launcher.module_command(module, env),
        launcher.windows_module_command(module, env),
        launcher.windows_powershell_module_command(module, env),
    ):
        assert is_observal_hook_handler({"command": f"{command} --harness codex"}), command


# The launcher writes sys.executable into the hook, so a CLI running under PyPy writes a PyPy path.
# install_detector already accepts these names; ownership has to as well, or doctor treats its own
# hook as another tool's.
PYPY_EXECUTABLES = [
    "/usr/bin/pypy",
    "/opt/pypy/bin/pypy3",
    "/opt/pypy/bin/pypy3.11",
    "/opt/my pypy/bin/pypy3.11",
    "C:/pypy3.11-v7.3.20-win64/pypy3.exe",
]


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("executable", PYPY_EXECUTABLES)
def test_every_form_the_launcher_writes_under_pypy_counts_as_ours(executable, installed, monkeypatch):
    import sys

    from observal_cli.shared import launcher

    monkeypatch.setattr(sys, "executable", executable)
    monkeypatch.setattr(launcher, "importable_in_isolation", lambda: installed)
    module = "observal_cli.hooks.session_push"
    for command in (
        launcher.module_command(module),
        launcher.windows_module_command(module, None),
        launcher.windows_powershell_module_command(module, None),
    ):
        assert is_observal_hook_handler({"command": f"{command} --harness codex"}), command


@pytest.mark.parametrize("harness", ["cursor", "codex"])
def test_patch_and_cleanup_under_pypy_neither_pile_up_nor_leave_our_handler(harness, tmp_path, monkeypatch):
    import sys

    from observal_cli.shared import launcher

    monkeypatch.setattr(sys, "executable", "/opt/pypy/bin/pypy3.11")
    monkeypatch.setattr(launcher, "importable_in_isolation", lambda: True)
    path = tmp_path / f".{harness}" / "hooks.json"
    patch = _patch_cursor if harness == "cursor" else _patch_codex
    cleanup = _cleanup_cursor if harness == "cursor" else _cleanup_codex
    path.parent.mkdir(parents=True, exist_ok=True)

    assert patch(dry_run=False) is True
    once = path.read_bytes()
    patch(dry_run=False)
    assert path.read_bytes() == once, "a second patch added another copy of our own handler"

    assert cleanup(dry_run=False) is True
    assert "observal_cli.hooks" not in path.read_text(encoding="utf-8")


_WINDOWS_C = (
    '"C:/Python/python.exe" -I -c "import runpy;'
    "runpy.run_module('observal_cli.hooks.session_push',run_name='__main__')\""
)


@pytest.mark.parametrize(
    "tail",
    [
        "",
        " --harness codex",
        " --harness claude-code",
        " --harness copilot-cli",
        " --harness copilot --json-response",
        " --harness kiro --placement standalone",
        " --harness kiro --placement inline",
        # Older CLIs wrote these.
        " --url http://localhost:8000/api/v1/telemetry/hooks",
        " --url http://localhost:8000/api/v1/telemetry/hooks --agent-name my-agent",
    ],
)
@pytest.mark.parametrize(
    "head",
    [
        OURS,
        STALE,
        _WINDOWS_C,
        # shlex.quote single-quotes a value with a $ or a parenthesis, so the shell never expands it.
        "PYTHONPATH='/tmp/a$b (x86)' OBSERVAL_AGENT_ID=abc " + OURS,
    ],
)
def test_every_tail_the_launcher_writes_still_counts_as_ours(head, tail):
    assert is_observal_hook_handler({"command": head + tail}), head + tail


@pytest.mark.parametrize("name", ["pypyfoo", "mypy", "pypy-wrapper", "pypy3.", "pypy3.11.x", "xpypy3"])
def test_a_name_that_only_looks_like_pypy_stays_foreign(name):
    command = f"/opt/bin/{name} -I -m observal_cli.hooks.session_push --harness codex"

    assert not is_observal_hook_handler({"command": command})


@pytest.mark.parametrize("harness", ["cursor", "codex"])
def test_patch_is_idempotent_and_dry_run_preserves_bytes(harness, tmp_path):
    path = tmp_path / f".{harness}" / "hooks.json"
    patch = _patch_cursor if harness == "cursor" else _patch_codex
    cleanup = _cleanup_cursor if harness == "cursor" else _cleanup_codex
    path.parent.mkdir(parents=True, exist_ok=True)
    assert patch(dry_run=False) is True
    before = path.read_bytes()
    patch(dry_run=False)
    assert path.read_bytes() == before
    patch(dry_run=True)
    cleanup(dry_run=True)
    assert path.read_bytes() == before


@pytest.mark.parametrize("harness", ["cursor", "codex"])
def test_complete_quoted_invocations_do_not_count_as_installed_hooks(harness, tmp_path):
    path = tmp_path / f".{harness}" / "hooks.json"
    events = ["beforeSubmitPrompt", "stop"] if harness == "cursor" else ["UserPromptSubmit", "Stop"]
    foreign = {"command": f'echo "python -m observal_cli.hooks.session_push --harness {harness}"'}
    value = [foreign] if harness == "cursor" else [{"hooks": [foreign]}]
    write_json(path, {"hooks": {event: value for event in events}})
    patch = _patch_cursor if harness == "cursor" else _patch_codex

    assert patch(dry_run=False) is True
    for entries in read_hooks(path).values():
        handlers = entries if harness == "cursor" else [h for group in entries for h in group["hooks"]]
        assert foreign in handlers
        assert sum(is_observal_hook_handler(h) for h in handlers) == 1


@pytest.mark.parametrize("harness", ["cursor", "codex"])
def test_patch_preserves_an_unsupported_event_structure(harness, tmp_path):
    path = tmp_path / f".{harness}" / "hooks.json"
    event = "stop" if harness == "cursor" else "Stop"
    write_json(path, {"hooks": {event: {"custom": "preserve"}}})
    before = path.read_bytes()
    patch = _patch_cursor if harness == "cursor" else _patch_codex

    assert patch(dry_run=False) is False
    assert path.read_bytes() == before


@pytest.mark.parametrize("value", [None, "foreign", {"custom": "preserve"}])
def test_codex_patch_preserves_malformed_matcher_groups(value, tmp_path):
    path = tmp_path / ".codex/hooks.json"
    odd = {"matcher": "*", "hooks": value, "metadata": "preserve"}
    write_json(path, {"hooks": {"Stop": [odd]}})

    assert _patch_codex(dry_run=False) is True
    assert read_hooks(path)["Stop"][0] == odd


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("executable", ["C:/Users/a$b/venv/Scripts/python.exe", "C:/Users/a$b/PyPy/pypy3.exe"])
def test_native_windows_literal_dollar_interpreters_are_owned(installed, executable, monkeypatch):
    import sys

    from observal_cli.shared import launcher

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", executable)
    monkeypatch.setattr(launcher, "importable_in_isolation", lambda: installed)
    module = "observal_cli.hooks.session_push"
    for command in (
        launcher.module_command(module, {"OBSERVAL_AGENT_ID": "fixture"}),
        launcher.windows_module_command(module),
        launcher.windows_powershell_module_command(module),
    ):
        assert is_observal_hook_handler({"command": command + " --harness codex"}), command


@pytest.mark.parametrize("harness", ["cursor", "codex"])
def test_native_windows_dollar_path_patch_and_cleanup_are_idempotent(harness, tmp_path, monkeypatch):
    import sys

    from observal_cli.shared import launcher

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", "C:/Users/a$b/venv/Scripts/python.exe")
    monkeypatch.setattr(launcher, "importable_in_isolation", lambda: True)
    path = tmp_path / f".{harness}" / "hooks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    patch = _patch_cursor if harness == "cursor" else _patch_codex
    cleanup = _cleanup_cursor if harness == "cursor" else _cleanup_codex
    assert patch(dry_run=False) is True
    once = path.read_bytes()
    assert patch(dry_run=False) is False
    assert path.read_bytes() == once
    assert cleanup(dry_run=False) is True
    assert "observal_cli.hooks" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_windows_shaped_dollar_path_does_not_hide_a_posix_expansion(platform, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", platform)
    command = '"C:/Users/a$b/venv/Scripts/python.exe" -I -m observal_cli.hooks.session_push --harness codex'
    assert not is_observal_hook_handler({"command": command})


@pytest.mark.parametrize("path", ["a$(foreign_tool)", "a${USER}", "a`foreign_tool`", "a%USER%", "a!USER!"])
def test_native_windows_interpreter_exception_preserves_dynamic_or_ambiguous_paths(path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "win32")
    command = f'"C:/Users/{path}/python.exe" -I -m observal_cli.hooks.session_push --harness codex'
    assert not is_observal_hook_handler({"command": command})
