# SPDX-FileCopyrightText: 2026 Vishnu Muthiah <vishnu.muthiah04@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Keep the server's transitive dependency security floor in sync with its lock."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

SERVER = Path(__file__).resolve().parents[1] / "observal-server"


def test_filelock_constraint_excludes_affected_releases() -> None:
    project = tomllib.loads((SERVER / "pyproject.toml").read_text(encoding="utf-8"))
    constraints = {
        requirement.name: requirement
        for requirement in map(Requirement, project["tool"]["uv"]["constraint-dependencies"])
    }
    floor = constraints["filelock"].specifier

    assert Version("4.2.4") not in floor
    assert Version("4.3.2") not in floor
    assert Version("4.3.3") in floor


def test_filelock_lock_matches_the_constraint_and_security_floor() -> None:
    project = tomllib.loads((SERVER / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((SERVER / "uv.lock").read_text(encoding="utf-8"))
    constraint = next(
        requirement
        for requirement in map(Requirement, project["tool"]["uv"]["constraint-dependencies"])
        if requirement.name == "filelock"
    )
    package = next(package for package in lock["package"] if package["name"] == "filelock")
    locked = Version(package["version"])

    assert locked >= Version("4.3.3")
    assert locked in constraint.specifier
    assert {"name": "filelock", "specifier": str(constraint.specifier)} in lock["manifest"]["constraints"]
