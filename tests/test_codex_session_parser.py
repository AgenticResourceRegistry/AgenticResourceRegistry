# SPDX-FileCopyrightText: 2026 Lokesh Selvam <lokeshselvam7025@gmail.com>
# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Codex trace-viewer parser and ingest classifier."""

from __future__ import annotations

import json

import pytest

from services.session_parsers import pairing_context_windows, pairing_state_known, parse_raw_events
from services.session_parsers.ingest_classify import _classify_codex, _preview_codex


def _token_count_row(info: object) -> dict:
    record = {
        "timestamp": "2026-06-01T10:00:09.000Z",
        "type": "event_msg",
        "payload": {"type": "token_count", "info": info, "rate_limits": {"model": "gpt-5-codex"}},
    }
    return {
        "raw_line": json.dumps(record),
        "harness": "codex",
        "timestamp": "2026-06-01 10:00:09.000",
        "ingested_at": "2026-06-01 10:00:10.000",
    }


def test_token_count_reports_input_without_cached_tokens():
    """Codex input_tokens includes cached_input_tokens; the trace view shows them separately."""
    usage = {
        "input_tokens": 12017,
        "cached_input_tokens": 11520,
        "output_tokens": 55,
        "reasoning_output_tokens": 0,
        "total_tokens": 12072,
    }
    events = parse_raw_events([_token_count_row({"last_token_usage": usage})])

    assert [event["event_name"] for event in events] == ["hook_token_usage"]
    assert events[0]["attributes"] == {
        "input_tokens": "497",
        "output_tokens": "55",
        "cache_read_tokens": "11520",
        "model": "gpt-5-codex",
    }


def test_token_count_falls_back_to_total_usage():
    events = parse_raw_events(
        [_token_count_row({"total_token_usage": {"input_tokens": 90, "cached_input_tokens": 40, "output_tokens": 5}})]
    )

    assert events[0]["attributes"]["input_tokens"] == "50"
    assert events[0]["attributes"]["cache_read_tokens"] == "40"


@pytest.mark.parametrize(
    ("info", "input_tokens", "cache_read_tokens"),
    [
        (None, "0", "0"),
        ({"last_token_usage": {"input_tokens": 5, "cached_input_tokens": 9}}, "0", "9"),
        ({"last_token_usage": {"input_tokens": "many", "cached_input_tokens": [1]}}, "0", "0"),
        ({"last_token_usage": {"input_tokens": 25, "cached_input_tokens": -3, "output_tokens": "many"}}, "25", "0"),
    ],
)
def test_token_count_tolerates_malformed_usage(info, input_tokens: str, cache_read_tokens: str):
    events = parse_raw_events([_token_count_row(info)])

    assert events[0]["attributes"]["input_tokens"] == input_tokens
    assert events[0]["attributes"]["cache_read_tokens"] == cache_read_tokens
    assert events[0]["attributes"]["output_tokens"] == "0"


def _user_message(*texts: str) -> dict:
    return {
        "timestamp": "2026-10-18T09:00:00.000Z",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text} for text in texts],
        },
    }


# User turns as Codex 0.163 writes them for `codex exec`: only response_item messages.
ENVIRONMENT = _user_message("<environment_context>\n  <cwd>/home/me/repo</cwd>\n</environment_context>")
AGENTS_MD = _user_message("# AGENTS.md instructions for /home/me/repo\n\n<INSTRUCTIONS>be terse</INSTRUCTIONS>")
PROMPT = _user_message("run the tests before saying it's done")
ECHO = {
    "timestamp": "2026-10-18T09:00:00.001Z",
    "type": "event_msg",
    "payload": {"type": "user_message", "message": "run the tests before saying it's done"},
}
DEVELOPER = {
    "type": "response_item",
    "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "<skills>"}]},
}


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (PROMPT, "user_prompt"),
        (_user_message("<environment_context>...</environment_context>", "fix the parser"), "user_prompt"),
        (ENVIRONMENT, "system"),
        (AGENTS_MD, "system"),
        (_user_message("   "), "system"),
        (ECHO, "system"),
        (DEVELOPER, "system"),
    ],
)
def test_classify_codex_user_messages(line: dict, expected: str):
    assert _classify_codex(line) == expected


CUSTOM_CALL = {
    "type": "response_item",
    "payload": {"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch", "call_id": "c1"},
}
CUSTOM_OUTPUT = {
    "type": "response_item",
    "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "ok"}]},
}


def test_custom_tool_calls_are_tool_events():
    assert (_classify_codex(CUSTOM_CALL), _classify_codex(CUSTOM_OUTPUT)) == ("tool_call", "tool_result")
    rows = [{"raw_line": json.dumps(line), "harness": "codex"} for line in (CUSTOM_CALL, CUSTOM_OUTPUT)]

    call, result = parse_raw_events(rows)

    assert (call["event_name"], call["attributes"]["tool_name"]) == ("hook_pretooluse", "apply_patch")
    assert call["attributes"]["tool_input"] == "*** Begin Patch"
    assert (result["event_name"], result["attributes"]["tool_response"]) == ("hook_posttooluse", "ok")


def test_trace_view_shows_each_typed_prompt_once():
    rows = [{"raw_line": json.dumps(line), "harness": "codex"} for line in (ENVIRONMENT, AGENTS_MD, PROMPT, ECHO)]

    prompts = [event for event in parse_raw_events(rows) if event["event_name"] == "hook_userpromptsubmit"]

    assert [event["attributes"]["tool_input"] for event in prompts] == ["run the tests before saying it's done"]


def _event_message(text: str) -> dict:
    return {"type": "event_msg", "payload": {"type": "user_message", "message": text}}


def _trace_prompts(*lines: dict) -> list[str]:
    rows = [{"raw_line": json.dumps(line), "harness": "codex"} for line in lines]
    return [
        event["attributes"]["tool_input"]
        for event in parse_raw_events(rows)
        if event["event_name"] == "hook_userpromptsubmit"
    ]


def test_trace_view_shows_a_prompt_recorded_only_as_an_event():
    # Issue #2217: with no response_item to pair with, the event is the only record of the prompt.
    assert _trace_prompts(_event_message("explain the retry policy")) == ["explain the retry policy"]


def test_trace_view_shows_an_echo_once_whichever_side_comes_first():
    assert _trace_prompts(ECHO, PROMPT) == ["run the tests before saying it's done"]


def test_trace_view_keeps_the_same_event_only_prompt_in_separate_turns():
    turn = {"type": "turn_context", "payload": {}}
    prompt = _event_message("try again")

    assert _trace_prompts(prompt, turn, prompt) == ["try again", "try again"]


def test_trace_view_keeps_an_unpaired_prompt_beside_a_paired_one():
    assert _trace_prompts(PROMPT, ECHO, _event_message("now commit it")) == [
        "run the tests before saying it's done",
        "now commit it",
    ]


def test_event_only_injected_context_is_not_a_prompt():
    assert _trace_prompts(_event_message("<environment_context>...</environment_context>")) == []


def test_an_incremental_read_pairs_an_echo_with_the_prompt_before_its_cursor():
    # The prompt was in the previous read and only its echo is new: it must not show as a second prompt.
    context = [{"raw_line": json.dumps(PROMPT), "harness": "codex"}]
    rows = [{"raw_line": json.dumps(ECHO), "harness": "codex"}]

    events = parse_raw_events(rows, context=context)

    assert [event["event_name"] for event in events] == ["system"]


def test_context_rows_produce_no_events_and_keep_a_new_unpaired_prompt():
    context = [{"raw_line": json.dumps(PROMPT), "harness": "codex"}, {"raw_line": json.dumps(ECHO), "harness": "codex"}]
    rows = [{"raw_line": json.dumps(_event_message("now commit it")), "harness": "codex"}]

    events = parse_raw_events(rows, context=context)

    assert [event["attributes"].get("tool_input") for event in events] == ["now commit it"]


def _stored(*lines: dict) -> list[dict]:
    return [{"raw_line": json.dumps(line), "harness": "codex"} for line in lines]


def _prompts_shown(rows: list[dict], context: list[dict]) -> list[str]:
    return [
        event["attributes"]["tool_input"]
        for event in parse_raw_events(rows, context=context)
        if event["event_name"] == "hook_userpromptsubmit"
    ]


def test_an_incremental_read_does_not_repeat_a_prompt_whose_echo_came_first_and_was_already_shown():
    # Read 1 ended on the echo, which was the only record of the prompt then, so it was shown.
    # Read 2 brings the response item for the same prompt: a full read shows one prompt, and so must the two reads.
    assert _prompts_shown(_stored(ECHO), context=_stored(PROMPT)) == []
    assert _prompts_shown(_stored(PROMPT), context=_stored(ECHO)) == []


def test_an_incremental_read_keeps_a_new_prompt_that_repeats_the_text_of_an_earlier_pair():
    # The earlier pair already consumed its echo, so this event is a new prompt, not another echo.
    token = {"type": "event_msg", "payload": {"type": "token_count", "info": {}}}
    earlier = _stored(ECHO, PROMPT, *[token] * 19)

    assert _prompts_shown(_stored(ECHO), context=earlier) == ["run the tests before saying it's done"]


def test_a_context_row_that_is_not_json_does_not_shift_the_pairing_boundary():
    # session_events keeps raw_line verbatim, so a row before the cursor can be text that is not JSON.
    # It is not a line of the transcript, so it must not move where the earlier read is taken to end.
    broken = [{"raw_line": "not json {", "harness": "codex"}]
    blank = [{"raw_line": "", "harness": "codex"}]

    assert _prompts_shown(_stored(PROMPT), context=[*broken, *_stored(ECHO)]) == []
    assert _prompts_shown(_stored(PROMPT), context=[*_stored(ECHO), *broken]) == []
    assert _prompts_shown(_stored(PROMPT), context=[*blank, *_stored(ECHO)]) == []


def test_pairing_state_needs_context_back_to_a_reset_or_the_session_start():
    token = {"type": "event_msg", "payload": {"type": "token_count", "info": {}}}
    turn = {"type": "turn_context", "payload": {}}
    tool = {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": "c"}}

    assert pairing_context_windows("codex") == (20, 200)
    assert pairing_context_windows("claude-code") == ()
    assert pairing_state_known("codex", _stored(PROMPT), 20)  # fewer rows than asked: the session start
    assert not pairing_state_known("codex", _stored(PROMPT, *[token] * 19), 20)  # a message may be waiting
    assert pairing_state_known("codex", _stored(PROMPT, turn, *[token] * 18), 20)
    assert pairing_state_known("codex", _stored(PROMPT, tool, *[token] * 18), 20)
    assert pairing_state_known("codex", _stored(*[token] * 20), 20) is False  # no reset in sight


def test_prompt_preview_skips_injected_context_blocks():
    line = _user_message("<environment_context>...</environment_context>", "fix the parser")

    assert _preview_codex(line, "user_prompt") == "fix the parser"
    assert _preview_codex(ENVIRONMENT, "system").startswith("<environment_context>")
