"""Input hardening shared by both backends.

Every string a tool receives ends up inside a GDB/MI command line, and GDB
reads its stdin line by line. A stray newline therefore splits one command
into two (the second one unchecked and unanswered); an unescaped quote or
backslash silently changes what GDB parses; and a CLI command that opens a
block (`commands`, `python`, `if` ...) makes GDB swallow every following MI
command as part of that block, which hangs the session for good. These
helpers stop all of that at the boundary, with an error message that says
what to do instead.
"""

from __future__ import annotations

import math
import re
from typing import Any

#: C0 control characters other than tab. A newline or carriage return ends a
#: GDB command line early; NUL truncates it.
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def _show(value: object, limit: int = 80) -> str:
    """repr() for an error message, cut short: the value may be megabytes."""
    text = repr(value)
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} chars)"


def single_line(value: Any, field: str) -> str:
    """Reject anything that would not survive as part of one GDB command line."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string, got {type(value).__name__}")
    bad = _CONTROL.search(value)
    if bad:
        raise ValueError(
            f"{field} must be a single line without control characters "
            f"(found {bad.group()!r} at position {bad.start()}). GDB reads one "
            "command per line, so a newline would split it into two commands."
        )
    return value


def mi_quote(value: Any, field: str) -> str:
    """Quote `value` as a GDB/MI c-string argument: `"..."` with `\\` and `"` escaped.

    Quoting is what lets an argument contain spaces (`&buf[1] + 4`),
    backslashes (Windows paths) or double quotes (string literals in a
    breakpoint condition) without GDB splitting or mangling it.
    """
    text = single_line(value, field)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# -- CLI commands that make GDB wait for more input ------------------------
#
# Each entry is (full command name, shortest abbreviation GDB accepts for it,
# when it blocks). The abbreviations were read off a real gdb 15.1 with
# `help <prefix>`; explicit aliases are listed separately because they are not
# prefixes of the full name.
#
#   "always"  -- opens a block (or an interactive program) whatever follows
#   "bare"    -- blocks only when given no inline argument

_BLOCK_COMMANDS: tuple[tuple[str, str, str], ...] = (
    ("commands", "comm", "always"),
    ("define", "define", "always"),
    ("document", "doc", "always"),
    ("if", "if", "always"),
    ("while", "while", "always"),
    ("while-stepping", "while-", "always"),
    ("actions", "ac", "always"),
    ("edit", "ed", "always"),
    ("guile-repl", "guile-", "always"),
    ("python-interactive", "python-", "bare"),
    ("python", "py", "bare"),
    ("guile", "gu", "bare"),
    ("shell", "she", "bare"),
    ("compile", "compi", "bare"),
    ("expression", "expr", "bare"),
)

_BLOCK_ALIASES = {
    "pi": "bare",
    "gr": "always",
    "ws": "always",
    "stepping": "always",
    "!": "bare",
}

#: Leading words that just run the rest of the line as a command.
_PASSTHROUGH = ("server",)

#: For `compile` / `expression`: options and the `code` subcommand do not
#: count as inline code -- `compile -raw code` still opens a block.
_COMPILE_NOISE = {"-r", "-raw", "--", "code"}


def _blocking_mode(word: str) -> str | None:
    if word in _BLOCK_ALIASES:
        return _BLOCK_ALIASES[word]
    if word.startswith("!"):
        # `!ls` runs `ls` inline; only a bare `!` starts a shell.
        return None
    for name, shortest, mode in _BLOCK_COMMANDS:
        if name.startswith(word) and len(word) >= len(shortest):
            return mode
    return None


def check_console_command(command: Any, field: str = "command") -> str:
    """Refuse CLI commands that would leave GDB waiting for more input.

    In MI mode GDB answers a block-opening command (`commands 1`, `python`,
    `define foo`, `if x`, ...) by reading the *following lines of its stdin*
    as the block body -- which are the next MI commands. Nothing answers, and
    the session never recovers. Interactive ones (`python-interactive`,
    `shell`, `edit`) cannot even be closed with `end`.
    """
    text = single_line(command, field).strip()
    words = text.split()
    while words and words[0] in _PASSTHROUGH:
        words = words[1:]
    if not words:
        return text
    head, rest = words[0], words[1:]
    if head.startswith("!") and head != "!":
        rest = [head[1:], *rest]
        head = "!"
    mode = _blocking_mode(head)
    if mode is None:
        return text
    if head.startswith("compi") or head.startswith("expr"):
        rest = [w for w in rest if w not in _COMPILE_NOISE]
    if mode == "bare" and rest:
        return text
    raise ValueError(
        f"{_show(text)} would make GDB wait for more input (a multi-line block or an "
        "interactive prompt), which hangs the session. Use a one-line form "
        "instead -- e.g. 'python print(1)', 'shell ls', 'compile code x = 1;' -- "
        "or put the block in a file and run it with 'source FILE'."
    )


# -- numbers -----------------------------------------------------------------


def finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number, got {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number, got {_show(value)}")
    return number


def bounded_float(value: Any, field: str, lo: float, hi: float) -> float:
    number = finite_number(value, field)
    if not lo <= number <= hi:
        raise ValueError(f"{field} must be between {lo:g} and {hi:g}, got {_show(value)}")
    return number


def bounded_int(value: Any, field: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise ValueError(f"{field} must be an integer, got {_show(value)}")
    if not lo <= value <= hi:
        raise ValueError(f"{field} must be between {lo} and {hi}, got {_show(value)}")
    return value


def reject_non_finite(value: Any, path: str = "arguments") -> None:
    """Walk a JSON-ish structure and reject NaN / +-Infinity anywhere in it.

    JSON Schema's `minimum`/`maximum` cannot catch NaN (every comparison with
    it is false), and an infinite timeout is a wait that never ends.
    """
    # Iterative, so a pathologically nested argument cannot blow the stack.
    stack: list[tuple[Any, str]] = [(value, path)]
    while stack:
        item, where = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError(f"{where} must be a finite number, got {_show(item)}")
        if isinstance(item, dict):
            stack.extend((v, f"{where}.{k}") for k, v in item.items())
        elif isinstance(item, (list, tuple)):
            stack.extend((v, f"{where}[{i}]") for i, v in enumerate(item))
