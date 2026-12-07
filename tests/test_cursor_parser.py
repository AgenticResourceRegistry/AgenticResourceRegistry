# SPDX-FileCopyrightText: 2026 Sarthak Bobde <bobdesarthak@gmail.com>
# SPDX-FileCopyrightText: 2026 Olivia Cruz <olivia.cruz150@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Cursor session parser against a fixture of Cursor transcript lines."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.session_parsers import parse_raw_events
from services.session_parsers.cursor import parse_rows

FIXTURE = Path(__file__).parent / "fixtures" / "cursor_session.jsonl"


def _rows() -> list[dict]:
    return [
        {
            "raw_line": line,
            "harness": "cursor",
            "timestamp": "2026-11-13 10:02:00.000",
            "ingested_at": "2026-11-13 10:02:01.000",
        }
        for line in FIXTURE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_fixture_parses_into_events_without_raw_line_fallthrough() -> None:
    rows = _rows()
    assert 5 <= len(rows) <= 10
    assert all(json.loads(row["raw_line"])["role"] in {"user", "assistant"} for row in rows)

    events = parse_rows(rows)

    assert [event["event_name"] for event in events] == [
        "hook_userpromptsubmit",
        "hook_assistant_response",
        "hook_posttooluse",
        "hook_posttooluse",
        "hook_assistant_response",
        "hook_userpromptsubmit",
        "hook_posttooluse",
    ]
    assert {event["service_name"] for event in events} == {"cursor"}


def test_cursor_xml_tags_are_stripped_from_user_text() -> None:
    prompts = [event for event in parse_rows(_rows()) if event["event_name"] == "hook_userpromptsubmit"]

    assert [event["attributes"]["tool_input"] for event in prompts] == [
        "Fix the failing test in utils.py",
        "src/utils.py\nNow run the tests",
    ]
    for event in prompts:
        text = event["attributes"]["tool_input"]
        for tag in ("timestamp", "user_query", "attached_files"):
            assert f"<{tag}>" not in text
            assert f"</{tag}>" not in text
        assert event["body"] == text[:100]


def test_tool_results_are_paired_with_their_tool_use() -> None:
    tool_events = [event for event in parse_rows(_rows()) if event["event_name"] == "hook_posttooluse"]

    paired = {
        event["attributes"]["tool_use_id"]: (
            event["attributes"]["tool_name"],
            json.loads(event["attributes"]["tool_input"]),
            event["attributes"]["tool_response"],
        )
        for event in tool_events
    }
    assert paired == {
        "toolu_cursor_01": ("Read", {"path": "src/utils.py"}, "def add(a, b):\n    return a - b"),
        "toolu_cursor_02": (
            "StrReplace",
            {"path": "src/utils.py", "old_string": "return a - b", "new_string": "return a + b"},
            "The file src/utils.py has been updated.",
        ),
        "toolu_cursor_03": ("Shell", {"command": "pytest tests/test_utils.py"}, "3 passed in 0.12s"),
    }


def test_cursor_rows_dispatch_to_the_cursor_parser() -> None:
    rows = _rows()

    assert parse_raw_events(rows) == parse_rows(rows)


# Preserve the distinct fallback/corpus cases from #2228 with precise metadata
# assertions and mandatory fixture data.
def _stored_row(raw_line: str, *, preview: str = "fallback from storage") -> dict:
    return {
        "raw_line": raw_line,
        "harness": "cursor",
        "timestamp": "2026-11-13 10:02:00.000",
        "ingested_at": "2026-11-13 10:02:01.000",
        "event_type": "_parse_error",
        "content_preview": preview,
        "tool_name": "stored-tool",
        "tool_id": "stored-tool-id",
        "uuid": "stored-uuid",
        "parent_uuid": "stored-parent",
        "content_length": 42,
    }


def _user_json(text: str) -> str:
    return json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": text}]}})


def test_empty_cursor_session_has_no_events() -> None:
    assert parse_rows([]) == []


@pytest.mark.parametrize(
    "raw_line",
    ["", "{not valid json", json.dumps({"role": "system_note", "content": "unknown role"})],
    ids=["empty-raw-line", "malformed-json", "unknown-role"],
)
def test_fallback_preserves_stored_metadata_and_continues(raw_line: str) -> None:
    prompt = _stored_row(_user_json("Keep the prompt"))
    fallback = _stored_row(raw_line)
    assistant = _stored_row(
        json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "Keep the reply"}]}})
    )

    events = parse_rows([prompt, fallback, assistant])

    assert [event["event_name"] for event in events] == [
        "hook_userpromptsubmit",
        "_parse_error",
        "hook_assistant_response",
    ]
    assert events[0]["attributes"]["tool_input"] == "Keep the prompt"
    assert events[2]["attributes"]["tool_response"] == "Keep the reply"
    assert events[1] == {
        "timestamp": fallback["timestamp"],
        "event_name": "_parse_error",
        "body": "fallback from storage",
        "attributes": {
            "tool_name": "stored-tool",
            "tool_id": "stored-tool-id",
            "uuid": "stored-uuid",
            "parent_uuid": "stored-parent",
            "content_length": "42",
        },
        "service_name": "cursor",
    }


def test_fuzzer_corpus_fixture_exercises_fallback_and_tool_pairing() -> None:
    fixture = Path(__file__).resolve().parents[1] / "fuzz" / "corpus" / "session_jsonl_fuzzer" / "cursor.jsonl"
    # Missing or empty corpus data must fail, not silently count as a passed test.
    lines = [line for line in fixture.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines, "Cursor fuzz corpus must not be empty"
    rows = [_stored_row(line, preview=f"corpus row {index}") for index, line in enumerate(lines)]

    events = parse_rows(rows)

    # The corpus intentionally corrupts the opening prompt and ends in an unknown role.
    assert [event["event_name"] for event in events] == [
        "_parse_error",
        "hook_assistant_response",
        "hook_posttooluse",
        "_parse_error",
    ]
    assert all(event["service_name"] == "cursor" for event in events)
    assert events[0]["body"] == "corpus row 0"
    assert events[3]["body"] == "corpus row 3"
    assert events[1]["attributes"]["tool_response"] == "Renaming."
    assert events[1]["attributes"]["input_tokens"] == "90"
    assert events[1]["attributes"]["output_tokens"] == "12"
    assert events[2]["attributes"]["tool_name"] == "edit_file"
    assert events[2]["attributes"]["tool_use_id"] == "call_1"
    assert json.loads(events[2]["attributes"]["tool_input"]) == {"path": "src/main.py"}
    assert events[2]["attributes"]["tool_response"] == "done"
