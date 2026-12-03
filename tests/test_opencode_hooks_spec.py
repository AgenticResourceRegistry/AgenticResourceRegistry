# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the OpenCode hook spec.

OpenCode hooks are not commands. ``build_hooks()`` describes a plugin file and
``get_plugin_source()`` returns the plugin that is installed there, so these
tests cover:
* the shape of the plugin descriptor the CLI adapter hands out
* the declared events staying within the events the harness registry maps
* the plugin source subscribing to every declared event
* ``doctor patch`` installing that source at the declared global path
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from observal_cli.harness_specs.opencode_hooks_spec import (
    HOOKS_SPEC_VERSION,
    OPENCODE_HOOK_EVENTS,
    build_hooks,
    get_plugin_source,
)
from observal_shared.harness_registry import HARNESS_REGISTRY

if TYPE_CHECKING:
    import pytest


class TestBuildHooks:
    """Tests for the plugin descriptor returned by build_hooks()."""

    def test_describes_a_plugin_installed_as_a_file(self) -> None:
        hooks = build_hooks()

        assert hooks["hook_type"] == "plugin"
        assert hooks["install_method"] == "file"

    def test_plugin_paths_point_into_the_opencode_plugin_directories(self) -> None:
        hooks = build_hooks()

        assert hooks["plugin_path"] == ".opencode/plugins/observal-plugin.ts"
        assert hooks["global_plugin_path"] == "~/.config/opencode/plugins/observal-plugin.ts"

    def test_events_are_the_declared_events_in_order(self) -> None:
        hooks = build_hooks()

        assert hooks["events"] == list(OPENCODE_HOOK_EVENTS)

    def test_events_are_a_copy_so_a_caller_cannot_change_the_declaration(self) -> None:
        build_hooks()["events"].append("not.an.event")

        assert "not.an.event" not in build_hooks()["events"]
        assert "not.an.event" not in OPENCODE_HOOK_EVENTS


class TestEventsAgainstRegistry:
    """The spec may only subscribe to events the registry knows how to map."""

    def test_declared_events_are_events_the_registry_maps(self) -> None:
        mapped_events = set(HARNESS_REGISTRY["opencode"]["hook_events_map"].values())

        assert set(OPENCODE_HOOK_EVENTS) <= mapped_events


class TestHooksSpecVersion:
    """HOOKS_SPEC_VERSION is compared as a string against what is installed."""

    def test_version_is_a_non_empty_string(self) -> None:
        assert isinstance(HOOKS_SPEC_VERSION, str)
        assert HOOKS_SPEC_VERSION


class TestPluginSource:
    """Tests for the TypeScript plugin source that build_hooks() points at."""

    def test_source_is_non_empty_text(self) -> None:
        source = get_plugin_source()

        assert isinstance(source, str)
        assert source.strip()

    def test_source_handles_every_declared_event(self) -> None:
        source = get_plugin_source()

        missing = [event for event in OPENCODE_HOOK_EVENTS if f'"{event}"' not in source]

        assert missing == []


class TestDoctorPatch:
    """``doctor patch`` must write the plugin where the spec says it lives."""

    def test_writes_the_plugin_source_at_the_global_plugin_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from observal_cli.cmd_doctor import _patch_opencode

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))

        assert _patch_opencode(dry_run=False) is True

        # If the installer and the spec disagree on the path, OpenCode never loads the plugin.
        installed = Path(build_hooks()["global_plugin_path"]).expanduser()
        assert installed.is_relative_to(tmp_path)
        assert installed.read_text(encoding="utf-8") == get_plugin_source()
