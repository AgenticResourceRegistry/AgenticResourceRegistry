# SPDX-FileCopyrightText: 2026 shivv23 <shivamkumar0423@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for embedded server configuration generation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from observal_cli.server import config_gen

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _redis_value(value: Path) -> str:
    """Match the escaping Redis needs inside a quoted config value."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def test_generate_redis_conf_quotes_paths_with_spaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home with space"
    config_dir = home / "config"
    log_dir = home / "logs"
    run_dir = home / "run"
    data_dir = home / "data"
    config_dir.mkdir(parents=True)

    monkeypatch.setattr(config_gen, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(config_gen, "LOG_DIR", log_dir)
    monkeypatch.setattr(config_gen, "RUN_DIR", run_dir)
    monkeypatch.setattr(config_gen, "get_data_paths", lambda: {"redis": data_dir})

    content = config_gen.generate_redis_conf().read_text()

    assert f'pidfile "{_redis_value(run_dir / "redis.pid")}"' in content
    assert f'dir "{_redis_value(data_dir)}"' in content
    assert f'logfile "{_redis_value(log_dir / "redis.log")}"' in content
