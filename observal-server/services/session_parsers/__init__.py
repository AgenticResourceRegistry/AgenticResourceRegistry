# SPDX-FileCopyrightText: 2026 Shaan Narendran <shaannaren06@gmail.com>
# SPDX-FileCopyrightText: 2026 Vishnu Muthiah <vishnu.muthiah04@gmail.com>
# SPDX-FileCopyrightText: 2026 Dheirav <dheirav2005@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Session JSONL parsers -- READ path (raw ClickHouse rows -> frontend events).

Dispatches to format-specific parsers based on the ``session_parser`` key in
``observal_shared.harness_registry.HARNESS_REGISTRY``. Read/meta dispatch is **strict**:
an unknown harness raises ``KeyError`` so new harnesses cannot silently fall through
to a wrong parser. Insight transcript normalization preserves historical unknown
harness rows for the existing generic formatter.

When adding a new harness:
  1. Add its entry to ``observal_shared/harness_registry.py`` with a ``"session_parser"`` key.
  2. If the harness needs a new parser, add a module under ``session_parsers/`` and
     register it in ``_PARSERS`` below.
  3. If the harness re-uses an existing format (e.g. Claude Code), point its
     ``"session_parser"`` at the existing parser ID.

Public API
----------
parse_raw_events(rows, context)  -- consumed by api/routes/sessions.py
pairing_context_windows(harness), pairing_state_known(harness, context, requested)  -- earlier rows an incremental read passes as context
meta_records(harness, entries)  -- consumed by services/insights/session_meta_extractor.py
transcript_rows(harness, rows)  -- consumed by services/insights/transcript.py
"""

from __future__ import annotations

from collections.abc import Callable

from .antigravity import parse_rows as _parse_antigravity
from .claude_code import meta_records as _claude_code_meta
from .claude_code import parse_rows as _parse_claude_code
from .codex import has_pairing_reset as _codex_has_pairing_reset
from .codex import meta_records as _codex_meta
from .codex import parse_rows as _parse_codex
from .codex import transcript_rows as _codex_transcript
from .copilot_cli import parse_rows as _parse_copilot_cli
from .cursor import parse_rows as _parse_cursor
from .goose import parse_rows as _parse_goose
from .kiro import meta_records as _kiro_meta
from .kiro import parse_rows as _parse_kiro
from .kiro import transcript_rows as _kiro_transcript
from .opencode import parse_rows as _parse_opencode
from .pi import parse_rows as _parse_pi

# Maps session_parser ID -> parse_rows callable.
# Add new entries here when implementing a new JSONL format.
_ParseFn = Callable[[list[dict]], list[dict]]
_PARSERS: dict[str, _ParseFn] = {
    "claude-code": _parse_claude_code,
    "codex": _parse_codex,
    "copilot-cli": _parse_copilot_cli,
    "cursor": _parse_cursor,
    "goose": _parse_goose,
    "kiro": _parse_kiro,
    "opencode": _parse_opencode,
    "pi": _parse_pi,
    "antigravity": _parse_antigravity,
}

# Parsers that pair a line with an earlier one (Codex echoes a prompt as a second event).
# An incremental read passes stored rows before its cursor as context, so a pair split across
# two reads is still recognised. The context rows produce no events. The parser needs them back
# to a line that resets pairing, or to the start of the session; a suffix cut at an arbitrary row
# can pair a new prompt with an old one. The sizes are tried in order, and the last is a limit.
_CONTEXT_PARSERS: dict[str, Callable[..., list[dict]]] = {"codex": _parse_codex}
_PAIRING_CONTEXT_WINDOWS: dict[str, tuple[int, ...]] = {"codex": (20, 200)}
_PAIRING_RESETS: dict[str, Callable[[list[dict]], bool]] = {"codex": _codex_has_pairing_reset}


def _parser_id(harness: str) -> str | None:
    from observal_shared.harness_registry import HARNESS_REGISTRY

    return HARNESS_REGISTRY[harness]["session_parser"]  # KeyError = unknown harness


def pairing_context_windows(harness: str) -> tuple[int, ...]:
    """Row counts to try, in order, when fetching context before an incremental cursor; empty if none."""
    from observal_shared.harness_registry import HARNESS_REGISTRY

    spec = HARNESS_REGISTRY.get(harness)
    return _PAIRING_CONTEXT_WINDOWS.get(spec["session_parser"] or "", ()) if spec else ()


def pairing_state_known(harness: str, context: list[dict], requested: int) -> bool:
    """Whether *context* (oldest first, fetched with a limit of *requested*) is enough for the parser.

    It is when the fetch reached the start of the session, or holds a line that resets pairing.
    """
    if len(context) < requested:
        return True
    from observal_shared.harness_registry import HARNESS_REGISTRY

    spec = HARNESS_REGISTRY.get(harness)
    reset = _PAIRING_RESETS.get(spec["session_parser"] or "") if spec else None
    return reset(context) if reset else True


def parse_raw_events(rows: list[dict], context: list[dict] | None = None) -> list[dict]:
    """Parse raw_line JSONL rows into normalised frontend events.

    Looks up the harness from the first row, resolves the ``session_parser`` key
    from ``harness_registry``, and dispatches to the matching parser. *context* is
    earlier rows, in order, that a pairing parser may read but never renders.

    Raises ``KeyError`` for unregistered harnesses or unimplemented parsers.
    """
    if not rows:
        return []
    parser_id = _parser_id(rows[0].get("harness", ""))
    if parser_id is None:
        return []
    if context and parser_id in _CONTEXT_PARSERS:
        return _CONTEXT_PARSERS[parser_id](rows, context=context)
    parser = _PARSERS[parser_id]  # KeyError = unimplemented parser
    return parser(rows)


# Maps session_parser ID -> converter from parsed transcript lines to the
# Pi-style records the insight meta extractor reads. Pi lines already have that
# shape; other formats are not yet
# converted, so their sessions report only a time range.
_MetaFn = Callable[[list[dict]], list[dict]]
_META_RECORDS: dict[str, _MetaFn] = {
    "claude-code": _claude_code_meta,
    "codex": _codex_meta,
    "kiro": _kiro_meta,
}


def meta_records(harness: str, entries: list[dict]) -> list[dict]:
    """Return *entries* (parsed transcript lines) as insight meta records for *harness*."""
    from observal_shared.harness_registry import HARNESS_REGISTRY

    parser_id = HARNESS_REGISTRY[harness]["session_parser"]  # KeyError = unknown harness
    convert = _META_RECORDS.get(parser_id or "")
    return convert(entries) if convert else entries


_TRANSCRIPT_ROWS: dict[str, _MetaFn] = {"kiro": _kiro_transcript, "codex": _codex_transcript}


def transcript_rows(harness: str, rows: list[dict]) -> list[dict]:
    """Expand native transcript records when a parser needs multi-event formatting."""
    from observal_shared.harness_registry import HARNESS_REGISTRY

    parser_id = HARNESS_REGISTRY.get(harness, {}).get("session_parser")
    convert = _TRANSCRIPT_ROWS.get(parser_id or "")
    return convert(rows) if convert else rows
