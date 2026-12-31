"""Third-party theme CSS validation.

The console is a local, self-contained UI (ADR-16): a theme may restyle it but
must not be able to reach the network or escape its own ``data-theme`` scope.
This module intentionally accepts a restricted CSS subset:

- only selectors beginning with ``:root[data-theme="<id>"]``,
  ``html[data-theme="<id>"]`` or ``[data-theme="<id>"]``;
- no ``@import``, ``@font-face``, ``@namespace`` or unknown at-rules;
- ``url()`` only for ``data:`` URIs or same-document ``#`` fragments;
- no ``expression(...)`` / ``behavior:`` / ``-moz-binding``;
- no literal ``</style`` (the same CSS is embedded into standalone reports).

The validator is deliberately conservative: a theme that needs a new CSS
feature should extend this module with a test, not bypass it.
"""

from __future__ import annotations

import re
from typing import Any

import tinycss2

from bacmap.application.errors import ValidationFailed

MAX_CSS_BYTES = 512 * 1024
MAX_CSS_DEPTH = 32
_THEME_ID = r"[a-z][a-z0-9-]{1,31}"
_SCOPE_RE = re.compile(
    r"^\s*(?:(?:html|:root))?\s*"
    r"\[\s*data-theme\s*=\s*(?P<quote>[\"']?)"
    r"(?P<id>[a-z][a-z0-9-]{1,31})"
    r"(?P=quote)\s*\]",
    re.IGNORECASE,
)
_AT_RULES = frozenset({"media", "supports", "layer", "container", "keyframes"})
_BAD_IDENTS = frozenset({"expression", "behavior", "-moz-binding"})
_BAD_TEXT = ("javascript:", "vbscript:", "</style", "<!--")
_URL_PREFIXES = ("data:", "#")
_EXTERNAL_URL_PREFIXES = ("http:", "https:", "ftp:", "file:", "ws:", "wss:", "//")
_DYNAMIC_URL_FUNCS = frozenset({"var", "env", "attr"})


def _normalize_url_candidate(value: str) -> str:
    """Strip WHATWG URL-ignorable C0/DEL controls and ASCII tabs/newlines."""
    cleaned = "".join(ch for ch in value if ord(ch) > 0x1F and ord(ch) != 0x7F)
    return cleaned.strip().lower()


def _tokens_text(tokens: list[Any]) -> str:
    return tinycss2.serialize(tokens).strip()


def _split_selectors(prelude: list[Any]) -> list[list[Any]]:
    """Split a selector prelude on top-level commas.

    ``tinycss2`` represents brackets/parentheses as single block tokens, so a
    comma inside ``:is(...)`` or an attribute value is not top-level.
    """
    groups: list[list[Any]] = []
    current: list[Any] = []
    for token in prelude:
        if token.type == "literal" and token.value == ",":
            groups.append(current)
            current = []
        else:
            current.append(token)
    groups.append(current)
    return groups


def _check_selector(prelude: list[Any], theme_id: str) -> None:
    for group in _split_selectors(prelude):
        text = _tokens_text(group)
        if not text:
            raise ValidationFailed("theme CSS contains an empty selector")
        match = _SCOPE_RE.match(text)
        if not match or match.group("id").lower() != theme_id:
            raise ValidationFailed(
                f"theme selector must start with [data-theme=\"{theme_id}\"]: {text[:120]!r}"
            )
        _walk_value(group, theme_id)


def _check_url(value: str, theme_id: str) -> None:
    text = value.strip()
    if len(text) >= 2 and text[0] in {"\"", "'"} and text[-1] == text[0]:
        text = text[1:-1].strip()
    low = _normalize_url_candidate(text)
    if any(marker in low for marker in _BAD_TEXT):
        raise ValidationFailed(
            f"theme CSS URL contains forbidden text (theme {theme_id})"
        )
    if not low.startswith(_URL_PREFIXES):
        raise ValidationFailed(
            f"theme CSS may only use data: or # URLs (theme {theme_id}): {text[:120]!r}"
        )


_URL_FUNCS = frozenset(
    {"image-set", "-webkit-image-set", "cross-fade", "-webkit-cross-fade", "image", "src"}
)


def _walk_function_token(
    token: Any,
    theme_id: str,
    *,
    depth: int,
    in_url_func: bool,
) -> None:
    lower = str(getattr(token, "lower_name", "") or "")
    if lower in _BAD_IDENTS:
        raise ValidationFailed(f"theme CSS uses forbidden function: {lower!r}")
    if in_url_func and lower in _DYNAMIC_URL_FUNCS:
        raise ValidationFailed(
            f"theme CSS may not use {lower}() inside URL functions"
        )
    args = getattr(token, "arguments", None) or []
    if lower == "url":
        non_ws = [a for a in args if a.type != "whitespace"]
        if len(non_ws) != 1 or non_ws[0].type != "string":
            raise ValidationFailed(
                "theme CSS url() must contain a single quoted data:/fragment URL"
            )
        _check_url(str(non_ws[0].value or ""), theme_id)
    elif lower in _URL_FUNCS:
        _walk_value(args, theme_id, depth=depth + 1, in_url_func=True)
    elif in_url_func and lower == "type":
        # image-set(..., type("image/png")) carries a MIME type string, not a URL,
        # but must still reject dynamic substitution and external/forbidden strings.
        non_ws = [a for a in args if a.type != "whitespace"]
        if len(non_ws) != 1 or non_ws[0].type != "string":
            raise ValidationFailed(
                "theme CSS type() inside image-set() must contain a single string"
            )
        _walk_value(non_ws, theme_id, depth=depth + 1, in_url_func=False)
    else:
        _walk_value(args, theme_id, depth=depth + 1, in_url_func=in_url_func)


def _walk_value(
    tokens: list[Any],
    theme_id: str,
    *,
    depth: int = 0,
    in_url_func: bool = False,
) -> None:
    if depth > MAX_CSS_DEPTH:
        raise ValidationFailed("theme CSS nesting is too deep")
    for token in tokens:
        kind = token.type
        if kind == "error":
            raise ValidationFailed(
                f"theme CSS contains an invalid token: {getattr(token, 'message', '')}"
            )
        if kind == "url":
            _check_url(str(token.value or ""), theme_id)
        elif kind == "ident" and str(token.value or "").lower() in _BAD_IDENTS:
            raise ValidationFailed(f"theme CSS uses forbidden identifier: {token.value!r}")
        elif kind == "string":
            text = str(token.value or "")
            if in_url_func:
                _check_url(text, theme_id)
                continue
            low = _normalize_url_candidate(text)
            if any(marker in low for marker in _BAD_TEXT):
                raise ValidationFailed("theme CSS contains a forbidden string value")
            if low.startswith(_EXTERNAL_URL_PREFIXES):
                raise ValidationFailed("theme CSS contains an external URL string")
        elif kind == "function":
            _walk_function_token(
                token, theme_id, depth=depth, in_url_func=in_url_func
            )
        elif kind.endswith(" block"):
            _walk_value(token.content, theme_id, depth=depth + 1, in_url_func=in_url_func)


def _check_declarations(content: list[Any], theme_id: str) -> None:
    try:
        declarations = tinycss2.parse_declaration_list(
            content, skip_comments=True, skip_whitespace=True
        )
    except Exception as exc:  # pragma: no cover - tinycss2 parse errors are rare
        raise ValidationFailed(f"theme CSS declarations are invalid: {exc}") from exc
    for declaration in declarations:
        if declaration.type == "error":
            raise ValidationFailed(f"theme CSS declaration error: {declaration.message}")
        if declaration.type != "declaration":
            raise ValidationFailed("theme CSS contains an unsupported rule")
        prop_name = str(
            getattr(declaration, "lower_name", None) or getattr(declaration, "name", "")
        ).lower()
        if prop_name in _BAD_IDENTS:
            raise ValidationFailed(f"theme CSS uses forbidden property: {prop_name!r}")
        _walk_value(declaration.value, theme_id)


def _check_rules(rules: list[Any], theme_id: str, *, depth: int = 0) -> None:
    if depth > MAX_CSS_DEPTH:
        raise ValidationFailed("theme CSS nesting is too deep")
    for rule in rules:
        if rule.type == "error":
            raise ValidationFailed(f"theme CSS error: {rule.message}")
        if rule.type == "qualified-rule":
            _check_selector(rule.prelude, theme_id)
            _check_declarations(rule.content, theme_id)
            continue
        if rule.type == "at-rule":
            keyword = str(rule.at_keyword or "").lower()
            if keyword not in _AT_RULES:
                raise ValidationFailed(f"theme CSS uses unsupported @{keyword or 'rule'}")
            if keyword == "keyframes":
                prelude_tokens = [
                    tok
                    for tok in rule.prelude
                    if tok.type not in {"whitespace", "comment"}
                ]
                if (
                    len(prelude_tokens) != 1
                    or prelude_tokens[0].type != "ident"
                    or not str(prelude_tokens[0].value or "").startswith(f"{theme_id}-")
                ):
                    name = _tokens_text(rule.prelude)
                    raise ValidationFailed(
                        f"@keyframes names must start with {theme_id!r}: {name[:80]!r}"
                    )
                if rule.content is not None:
                    for child in tinycss2.parse_rule_list(
                        rule.content, skip_comments=True, skip_whitespace=True
                    ):
                        if child.type == "error":
                            raise ValidationFailed(f"theme CSS error: {child.message}")
                        if child.type != "qualified-rule":
                            raise ValidationFailed("theme @keyframes contains an invalid rule")
                        _check_declarations(child.content, theme_id)
                continue
            if rule.prelude:
                _walk_value(rule.prelude, theme_id, depth=depth + 1)
            if rule.content is not None:
                _check_rules(
                    tinycss2.parse_rule_list(
                        rule.content, skip_comments=True, skip_whitespace=True
                    ),
                    theme_id,
                    depth=depth + 1,
                )
            continue
        raise ValidationFailed("theme CSS contains an unsupported CSS token")


def validate_theme_css(css: str, theme_id: str) -> None:
    """Raise :class:`ValidationFailed` when ``css`` is not a safe theme."""
    if not re.fullmatch(_THEME_ID, theme_id):
        raise ValidationFailed(f"invalid theme id: {theme_id!r}")
    if not css.strip():
        raise ValidationFailed("theme CSS is empty")
    if len(css.encode("utf-8")) > MAX_CSS_BYTES:
        raise ValidationFailed("theme CSS is too large")
    low = css.lower()
    for marker in _BAD_TEXT:
        if marker in low:
            raise ValidationFailed(f"theme CSS contains forbidden text: {marker!r}")
    try:
        rules = tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True)
    except RecursionError as exc:
        raise ValidationFailed("theme CSS nesting is too deep") from exc
    except Exception as exc:  # pragma: no cover - tinycss2 is lenient
        raise ValidationFailed(f"theme CSS could not be parsed: {exc}") from exc
    try:
        _check_rules(rules, theme_id)
    except RecursionError as exc:
        raise ValidationFailed("theme CSS nesting is too deep") from exc
