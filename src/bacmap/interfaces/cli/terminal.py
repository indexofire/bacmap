"""Safe terminal output helpers for the CLI.

Untrusted values (sample metadata, imported references, run provenance, paths)
must not be able to change terminal layout/behavior: Rich markup is escaped
before being handed to a Rich ``Console``/table and C0/C1/DEL control characters
(including ESC) are rendered as visible ``\\xNN`` escapes instead of being sent
to the terminal.  Plain ``print`` paths go through :func:`safe_print` so they
get the control-character sanitisation too; they do not parse Rich markup, so
literal ``[..]`` text is preserved there.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, TextIO

# C0 controls except newline/tab, DEL (0x7f), and C1 controls (0x80-0x9f).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_JSON_CONTROL_RE = re.compile(r"[\x7f-\x9f]")


def sanitize_terminal_text(value: Any, *, multiline: bool = True) -> str:
    """Render control characters as visible escapes so they cannot reach a TTY.

    Newlines and tabs are preserved by default because callers print multi-line
    reports/markdown.  ``multiline=False`` also escapes them for single-line
    fields if needed.
    """
    text = str(value)
    pattern = _CONTROL_RE if multiline else re.compile(r"[\x00-\x1f\x7f-\x9f]")
    return pattern.sub(lambda match: f"\\x{ord(match.group(0)):02x}", text)


def escape_rich(value: Any) -> str:
    """Sanitize controls then escape Rich markup for use inside Rich strings/cells."""
    from rich.markup import escape

    return escape(sanitize_terminal_text(value))


def rich_text(value: Any) -> Any:
    """Return a Rich ``Text`` renderable that never parses markup/control codes."""
    from rich.text import Text

    return Text(sanitize_terminal_text(value))


def safe_console_print(console: Any, value: Any, **kwargs: Any) -> None:
    """Print a plain string through a Rich Console without markup interpretation."""
    if isinstance(value, str):
        console.print(rich_text(value), **kwargs)
    else:
        console.print(value, **kwargs)


def safe_print(
    *values: Any,
    sep: str = " ",
    end: str = "\n",
    file: TextIO | None = None,
    flush: bool = False,
) -> None:
    """Drop-in ``print`` that neutralises terminal control sequences."""
    text = sep.join(sanitize_terminal_text(value) for value in values)
    print(text, end=sanitize_terminal_text(end), file=file, flush=flush)


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_json_value(item) for item in value)
    return value


def safe_print_json(
    data: Any,
    *,
    indent: int | None = 2,
    default: Any = None,
    file: TextIO | None = None,
    flush: bool = False,
) -> None:
    """Serialize RFC 8259 JSON, normalizing non-finite floats and DEL/C1 controls."""
    raw = json.dumps(
        _sanitize_json_value(data),
        ensure_ascii=False,
        indent=indent,
        default=default,
        allow_nan=False,
    )
    safe = _JSON_CONTROL_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", raw)
    print(safe, file=file, flush=flush)


__all__ = [
    "escape_rich",
    "rich_text",
    "safe_console_print",
    "safe_print",
    "safe_print_json",
    "sanitize_terminal_text",
]
