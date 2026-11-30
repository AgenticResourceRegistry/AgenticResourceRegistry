# SPDX-FileCopyrightText: 2026 ningsiyuan1024 <255516746+ningsiyuan1024@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the OpenCode session trace reader."""

from __future__ import annotations

import json

from services.session_parsers.opencode import parse_rows

_SESSION_JSONL = (
    '{"type":"user","timestamp":"2026-01-01T00:00:00.000Z",'
    '"message":{"role":"user","content":[{"type":"text","text":"Summarise the changelog"}]}}\n'
    '{"type":"assistant","timestamp":"2026-01-01T00:00:01.000Z",'
    '"message":{"role":"assistant","model":"claude-sonnet-4","usage":{"input_tokens":310,"output_tokens":24},'
    '"content":[{"type":"text","text":"Reading CHANGELOG.md."},'
    '{"type":"tool_use","id":"toolu_oc1","name":"read","input":{"filePath":"CHANGELOG.md"}}]}}\n'
    '{"type":"user","timestamp":"2026-01-01T00:00:02.000Z",'
    '"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_oc1",'
    '"content":[{"type":"text","text":"## 1.11.0"}]}]}}'
)


def _rows(jsonl: str) -> list[dict]:
    return [{"raw_line": line, "harness": "opencode"} for line in jsonl.splitlines()]


def test_parse_session_normalizes_text_tools_and_usage():
    events = parse_rows(_rows(_SESSION_JSONL))

    assert [event["event_name"] for event in events] == [
        "hook_userpromptsubmit",
        "hook_assistant_response",
        "hook_posttooluse",
    ]
    assert all(event["service_name"] == "opencode" for event in events)
    prompt, assistant, tool = events
    assert prompt["attributes"]["tool_input"] == "Summarise the changelog"
    assert assistant["attributes"]["tool_response"] == "Reading CHANGELOG.md."
    assert assistant["attributes"]["input_tokens"] == "310"
    assert assistant["attributes"]["output_tokens"] == "24"
    assert assistant["attributes"]["model"] == "claude-sonnet-4"
    assert tool["attributes"]["tool_name"] == "read"
    assert tool["attributes"]["tool_use_id"] == "toolu_oc1"
    assert json.loads(tool["attributes"]["tool_input"]) == {"filePath": "CHANGELOG.md"}
    assert tool["attributes"]["tool_response"] == "## 1.11.0"


def test_parse_empty_session_has_no_events():
    assert parse_rows(_rows("")) == []


def test_parse_session_falls_back_for_malformed_json_and_continues():
    rows = _rows(_SESSION_JSONL)
    bad_row = {
        "raw_line": '{"type":"assistant","message":',
        "harness": "opencode",
        "event_type": "_parse_error",
        "timestamp": "2026-01-01 00:00:00.500",
        "content_preview": "",
    }
    rows.insert(1, bad_row)

    events = parse_rows(rows)

    assert [event["event_name"] for event in events] == [
        "hook_userpromptsubmit",
        "_parse_error",
        "hook_assistant_response",
        "hook_posttooluse",
    ]
    _, fallback, assistant, tool = events
    assert fallback["timestamp"] == bad_row["timestamp"]
    assert fallback["service_name"] == "opencode"
    assert fallback["body"] == bad_row["content_preview"]
    assert assistant["attributes"]["tool_response"] == "Reading CHANGELOG.md."
    assert assistant["attributes"]["input_tokens"] == "310"
    assert assistant["attributes"]["output_tokens"] == "24"
    assert tool["attributes"]["tool_response"] == "## 1.11.0"
