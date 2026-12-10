# SPDX-FileCopyrightText: 2026 Observal Contributors
# SPDX-License-Identifier: Apache-2.0

"""Conservative ownership checks for generated and legacy Python hook launchers.

Never execute shell/Python text. Unknown wrappers, compound commands and dynamic
bootstrap code remain foreign: cleanup must preserve an ambiguous handler.
"""

from __future__ import annotations

import ast
import re
import shlex
import sys

# The launcher writes sys.executable, so a CLI running under PyPy writes pypy, pypy3 or pypy3.11.
# install_detector accepts the same names.
_PYTHON = re.compile(r"(?:python|pypy)(?:w|[0-9]+(?:\.[0-9]+)*)?(?:\.exe)?", re.IGNORECASE)
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PS_TOKEN = re.compile(r"'(?:[^']|'')*'|[A-Za-z0-9_./:\\=-]+")
_FLAGS = {"-I", "-P", "-E", "-s", "-u", "-B"}
_MAX_COMMAND = 16 * 1024
# What the launchers write after the module, including older CLIs' forms. Cleanup removes a whole
# handler, so a tail with anything else in it is the user's: matching it would delete their part too.
_TAIL_FLAGS = {"--json-response"}
_TAIL_VALUED = {"--harness", "--placement", "--url", "--agent-name"}
_TAIL_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")


def _tokens(command: str) -> list[str] | None:
    if command.lstrip().startswith("&"):
        # The PowerShell generator quotes every argv element with literal single
        # quotes, escaping apostrophes by doubling them (not POSIX escaping).
        rest = command.lstrip()[1:]
        tokens = []
        while rest.strip():
            rest = rest.lstrip()
            match = _PS_TOKEN.match(rest)
            if not match or (match.end() < len(rest) and not rest[match.end()].isspace()):
                return None
            token = match.group()
            tokens.append(token[1:-1].replace("''", "'") if token.startswith("'") else token)
            rest = rest[match.end() :]
        return tokens
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _expands(command: str) -> bool:
    """Whether a shell would substitute something: a ``$`` or backtick outside single quotes.

    ``shlex.quote`` single-quotes any value that holds one, so the launchers never write one bare.
    The tokens alone cannot tell a quoted ``$`` from an expansion, so this reads the raw text.
    """
    # Native cmd.exe does not expand $name in a quoted interpreter path.
    # Restrict this exception to the Windows generator's drive-qualified form
    # on Windows; POSIX must still reject the same expansion-shaped text.
    if sys.platform == "win32":
        interpreter = re.match(r'\s*"([A-Za-z]:/[^"\r\n]+)"(?=\s)', command)
        if interpreter and _PYTHON.fullmatch(interpreter[1].rsplit("/", 1)[-1]):
            if any(marker in interpreter[1] for marker in ("$(", "${", "`", "%", "!")):
                return True
            command = command[interpreter.end() :]
    quote = ""
    escaped = False
    for char in command:
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
            elif quote == '"' and char in "$`":
                return True
        elif char in "'\"":
            quote = char
        elif char in "$`":
            return True
    return False


def _tail(tokens: list[str]) -> bool:
    """Whether everything after the module is an argument the launchers write."""
    index = 0
    while index < len(tokens):
        if tokens[index] in _TAIL_FLAGS:
            index += 1
        elif tokens[index] in _TAIL_VALUED and index + 1 < len(tokens) and _TAIL_VALUE.fullmatch(tokens[index + 1]):
            index += 2
        else:
            return False
    return True


def _module(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("observal_cli.hooks.")
        and all(part.isidentifier() for part in value.split("."))
    )


def _literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    # Windows bootstrap paths/env values are data-only hex strings, not eval.
    return (
        isinstance(node, ast.Call)
        and not node.args
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "decode"
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Attribute)
        and isinstance(node.func.value.func.value, ast.Name)
        and node.func.value.func.value.id == "bytes"
        and node.func.value.func.attr == "fromhex"
        and len(node.func.value.args) == 1
        and not node.func.value.keywords
        and isinstance(node.func.value.args[0], ast.Constant)
        and isinstance(node.func.value.args[0].value, str)
        and len(node.func.value.args[0].value) % 2 == 0
        and re.fullmatch(r"[0-9a-fA-F]*", node.func.value.args[0].value) is not None
    )


def _bootstrap(code: str) -> bool:
    tree = ast.parse(code)
    imports: set[str] = set()
    for index, statement in enumerate(tree.body):
        if isinstance(statement, ast.Import):
            if any(alias.name not in {"os", "sys", "runpy"} or alias.asname for alias in statement.names):
                return False
            imports.update(alias.name for alias in statement.names)
            continue
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            if (
                "os" in imports
                and isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Attribute)
                and isinstance(target.value.value, ast.Name)
                and target.value.value.id == "os"
                and target.value.attr == "environ"
                and _literal(target.slice)
                and _literal(statement.value)
            ):
                continue
            return False
        if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
            return False
        call = statement.value
        if not isinstance(call.func, ast.Attribute):
            return False
        if (
            "sys" in imports
            and isinstance(call.func.value, ast.Attribute)
            and isinstance(call.func.value.value, ast.Name)
            and call.func.value.value.id == "sys"
            and call.func.value.attr == "path"
            and call.func.attr == "insert"
            and len(call.args) == 2
            and isinstance(call.args[0], ast.Constant)
            and type(call.args[0].value) is int
            and call.args[0].value == 0
            and _literal(call.args[1])
            and not call.keywords
        ):
            continue
        if (
            "runpy" not in imports
            or not isinstance(call.func.value, ast.Name)
            or call.func.value.id != "runpy"
            or call.func.attr != "run_module"
            or index != len(tree.body) - 1
            or len(call.args) != 1
            or not isinstance(call.args[0], ast.Constant)
            or not _module(call.args[0].value)
        ):
            return False
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        return (
            len(keywords) == len(call.keywords)
            and set(keywords) <= {"run_name", "alter_sys"}
            and isinstance(keywords.get("run_name"), ast.Constant)
            and keywords["run_name"].value == "__main__"
            and (
                "alter_sys" not in keywords
                or (isinstance(keywords["alter_sys"], ast.Constant) and keywords["alter_sys"].value is True)
            )
        )
    return False


def is_observal_hook_handler(handler: object) -> bool:
    """Recognize an actual known launcher, never an invocation-shaped string mention."""
    if not isinstance(handler, dict) or not isinstance(handler.get("command"), str):
        return False
    command = handler["command"]
    # Never flatten a multiline shell command into launcher arguments. Even a
    # known flag's "value" can be a separate executable after LF/CRLF. Preserve
    # ambiguous multiline forms, including quoted data and continuations.
    if not command or len(command) > _MAX_COMMAND or "\n" in command or "\r" in command or _expands(command):
        return False
    try:
        tokens = _tokens(command)
        if not tokens:
            return False
        # Older Windows launchers used set "KEY=value" && before Python.
        while len(tokens) >= 3 and tokens[0].lower() == "set" and _ENV.match(tokens[1]) and tokens[2] == "&&":
            tokens = tokens[3:]
        while tokens and _ENV.match(tokens[0]):
            tokens = tokens[1:]
        if not tokens or any(token and all(char in ";&|<>" for char in token) for token in tokens):
            return False
        if not _PYTHON.fullmatch(tokens[0].replace("\\", "/").rsplit("/", 1)[-1]):
            return False
        tokens = tokens[1:]
        while tokens and tokens[0] in _FLAGS:
            tokens = tokens[1:]
        if len(tokens) < 2:
            return False
        if tokens[0] == "-m":
            return _module(tokens[1]) and _tail(tokens[2:])
        return tokens[0] == "-c" and _bootstrap(tokens[1]) and _tail(tokens[2:])
    except (ValueError, SyntaxError, RecursionError):
        return False
