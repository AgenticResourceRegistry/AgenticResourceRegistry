# SPDX-FileCopyrightText: 2026 shivv23
# SPDX-License-Identifier: Apache-2.0

"""Behavioral tests for the standalone POSIX installer."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX installer")

INSTALL_SCRIPT = Path(__file__).resolve().parents[1] / "install.sh"


def _write_command_shims(tmp_path: Path, *, sudo_available: bool) -> tuple[Path, Path]:
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    # Missing-sudo cases must not accidentally discover the host's real sudo.
    for command in ("uname", "mktemp", "rm", "grep", "head", "cut", "awk", "mv", "chmod", "sed", "mkdir", "dirname"):
        executable = shutil.which(command)
        assert executable is not None
        (shim_dir / command).symlink_to(executable)
    curl = shim_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'case "$*" in *checksums.txt) exit 22 ;; esac\n'
        'while [ "$#" -gt 0 ]; do\n'
        '    if [ "$1" = "-o" ]; then shift; output="$1"; fi\n'
        "    shift\n"
        "done\n"
        'printf "test-observal-binary" > "$output"\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    if sudo_available:
        sudo = shim_dir / "sudo"
        sudo.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$SUDO_MARKER"\n'
            'command_name="$1"\n'
            "shift\n"
            'if [ "$command_name" = "mkdir" ]; then\n'
            "    for target do :; done\n"
            '    chmod u+w "$(dirname "$target")"\n'
            'elif [ "$command_name" = "mv" ]; then\n'
            "    for target do :; done\n"
            '    directory=$(dirname "$target")\n'
            '    chmod u+w "$directory"\n'
            '    "$command_name" "$@"\n'
            "    status=$?\n"
            '    chmod u-w "$directory"\n'
            '    exit "$status"\n'
            "fi\n"
            'exec "$command_name" "$@"\n',
            encoding="utf-8",
        )
        sudo.chmod(0o755)
    return shim_dir, tmp_path / "sudo-calls"


def _run_installer(
    tmp_path: Path, bin_dir: Path, *, use_environment: bool, sudo_available: bool = True
) -> subprocess.CompletedProcess[str]:
    shim_dir, sudo_marker = _write_command_shims(tmp_path, sudo_available=sudo_available)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": os.pathsep.join((str(shim_dir), os.environ.get("PATH", ""))) if sudo_available else str(shim_dir),
        "OBSERVAL_BASE_URL": "https://example.invalid/release",
        "OBSERVAL_VERSION": "1.2.3",
        "SUDO_MARKER": str(sudo_marker),
    }
    Path(env["HOME"]).mkdir()
    args = ["--version", "1.2.3"]
    if use_environment:
        env["OBSERVAL_BIN_DIR"] = str(bin_dir)
    else:
        args.extend(("--bin-dir", str(bin_dir)))
    result = subprocess.run(
        [shutil.which("bash") or "bash", str(INSTALL_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=30,
    )
    return result


@pytest.mark.parametrize("use_environment", [False, True], ids=["flag", "environment"])
@pytest.mark.parametrize("precreate_directory", [False, True], ids=["missing", "existing"])
def test_custom_install_directory_installs_without_sudo(tmp_path, use_environment, precreate_directory):
    bin_dir = tmp_path / "custom bin" / "nested"
    if precreate_directory:
        bin_dir.mkdir(parents=True)

    result = _run_installer(tmp_path, bin_dir, use_environment=use_environment)

    assert result.returncode == 0, result.stderr
    binary = bin_dir / "observal"
    assert binary.read_bytes() == b"test-observal-binary"
    assert os.access(binary, os.X_OK)
    metadata = json.loads((tmp_path / "home" / ".observal" / "install.json").read_text(encoding="utf-8"))
    assert metadata["path"] == str(binary)
    assert not (tmp_path / "sudo-calls").exists()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="requires an unprivileged user")
def test_missing_privileged_install_directory_uses_sudo_to_create_it(tmp_path):
    parent = tmp_path / "protected"
    parent.mkdir()
    parent.chmod(0o555)
    bin_dir = parent / "nested"

    result = _run_installer(tmp_path, bin_dir, use_environment=False)

    assert result.returncode == 0, result.stderr
    assert (bin_dir / "observal").read_bytes() == b"test-observal-binary"
    assert (tmp_path / "sudo-calls").read_text(encoding="utf-8").splitlines() == [f"mkdir -p {bin_dir}"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="requires an unprivileged user")
def test_existing_unwritable_install_directory_uses_sudo_for_move_and_chmod(tmp_path):
    bin_dir = tmp_path / "protected bin"
    bin_dir.mkdir()
    binary = bin_dir / "observal"
    binary.write_bytes(b"previous-binary")
    bin_dir.chmod(0o555)
    try:
        result = _run_installer(tmp_path, bin_dir, use_environment=False)

        assert result.returncode == 0, result.stderr
        assert binary.read_bytes() == b"test-observal-binary"
        assert os.access(binary, os.X_OK)
        calls = (tmp_path / "sudo-calls").read_text(encoding="utf-8").splitlines()
        assert len(calls) == 2
        assert calls[0].startswith("mv ") and calls[0].endswith(str(binary))
        assert calls[1] == f"chmod +x {binary}"
        assert bin_dir.stat().st_mode & 0o777 == 0o555
    finally:
        bin_dir.chmod(0o755)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="requires an unprivileged user")
@pytest.mark.parametrize("precreate_directory", [False, True], ids=["create", "install"])
def test_missing_sudo_refuses_without_replacing_an_existing_binary(tmp_path, precreate_directory):
    parent = tmp_path / "protected"
    parent.mkdir()
    bin_dir = parent / "nested"
    binary = bin_dir / "observal"
    if precreate_directory:
        bin_dir.mkdir()
        binary.write_bytes(b"previous-binary")
        bin_dir.chmod(0o555)
    parent.chmod(0o555)
    try:
        result = _run_installer(tmp_path, bin_dir, use_environment=False, sudo_available=False)

        assert result.returncode != 0
        expected = (
            f"Installing to {bin_dir} requires sudo, but sudo is not available"
            if precreate_directory
            else f"Cannot create {bin_dir} and sudo is not available"
        )
        assert expected in result.stderr
        assert not (tmp_path / "sudo-calls").exists()
        assert not (tmp_path / "home" / ".observal" / "install.json").exists()
        if precreate_directory:
            assert binary.read_bytes() == b"previous-binary"
        else:
            assert not bin_dir.exists()
    finally:
        parent.chmod(0o755)
        if bin_dir.exists():
            bin_dir.chmod(0o755)


def test_install_directory_path_must_be_a_directory(tmp_path):
    bin_dir = tmp_path / "not-a-directory"
    bin_dir.write_text("file", encoding="utf-8")

    result = _run_installer(tmp_path, bin_dir, use_environment=False)

    assert result.returncode != 0
    assert f"Install path exists and is not a directory: {bin_dir}" in result.stderr
    assert not (tmp_path / "sudo-calls").exists()
