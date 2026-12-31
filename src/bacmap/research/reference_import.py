"""文献导入：BibTeX / RIS 本地解析（v1.10.88）。

- 纯本地解析，不联网；输入文本上限 2 MB、最多 1000 条；
- 解析后逐条走 ``ReferenceService.add_reference``，DOI/PMID 自动去重；
- 缺少标题/字段级语法错误的条目记入 errors，不阻断其余条目；条目级括号
  不平衡仍按严格错误拒绝整批输入；
- 解析字段统一归一化换行/控制字符，DOI/PMID 按规范校验。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from bacmap.research.reference_format import normalize_pmid, sanitize_inline
from bacmap.research.references import add_reference_in_store, normalize_doi
from bacmap.research.store import ResearchObjectStore, research_transaction

MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ENTRIES = 1000

_RIS_LINE = re.compile(r"^([A-Z0-9]{2})[ \t]{2}-[ \t]?(.*)$")
_BIBTEX_HEADER = re.compile(r"@([A-Za-z][A-Za-z0-9_-]*)\s*([{(])")
_BIBTEX_DETECT = re.compile(
    r"^[ \t]*@[A-Za-z][A-Za-z0-9_-]*[ \t]*[{(]", re.MULTILINE
)
_RIS_DETECT = re.compile(r"^TY[ \t]{2}-[ \t]*\w+", re.MULTILINE)


class _BibtexEntryError(ValueError):
    """Field-level BibTeX error isolated to a single entry."""


def _import_doi(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    try:
        return normalize_doi(text)
    except ValueError:
        return text


def _strip_braces(value: str) -> str:
    """Strip TeX grouping braces and decode the escapes emitted by the exporter."""
    result: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\":
            if value.startswith("\\textbackslash{}", index):
                result.append("\\")
                index += len("\\textbackslash{}")
                continue
            if index + 1 < length:
                nxt = value[index + 1]
                if nxt in "{}%&_#$":
                    result.append(nxt)
                else:
                    result.append(char)
                    result.append(nxt)
                index += 2
                continue
            result.append(char)
            index += 1
            continue
        if char not in "{}":
            result.append(char)
        index += 1
    return "".join(result)


def _mark_dead_states(
    dead_states: bytearray,
    visited_unquoted: list[int],
    visited_in_quote: list[int],
    bit_unquoted: int,
    bit_in_quote: int,
) -> None:
    for pos in visited_unquoted:
        dead_states[pos] |= bit_unquoted
    for pos in visited_in_quote:
        dead_states[pos] |= bit_in_quote


def _scan_braced(  # noqa: C901 — BibTeX 嵌套括号与引号状态机
    text: str,
    start: int,
    open_char: str,
    close_char: str,
    *,
    track_quotes: bool,
    dead_states: bytearray | None = None,
) -> tuple[str, int] | None:
    depth = 0
    brace_depth = 0
    quote_brace_depth = 0
    in_quotes = False
    index = start
    length = len(text)
    memo = dead_states if track_quotes else None
    visited_unquoted: list[int] = []
    visited_in_quote: list[int] = []
    bit_unquoted = 4 if open_char == "(" else 1
    bit_in_quote = 8 if open_char == "(" else 2
    while index < length:
        if memo is not None and depth == 1 and brace_depth == 0:
            if in_quotes:
                if quote_brace_depth == 0:
                    if memo[index] & bit_in_quote:
                        _mark_dead_states(
                            memo,
                            visited_unquoted,
                            visited_in_quote,
                            bit_unquoted,
                            bit_in_quote,
                        )
                        return None
                    visited_in_quote.append(index)
            else:
                if memo[index] & bit_unquoted:
                    _mark_dead_states(
                        memo,
                        visited_unquoted,
                        visited_in_quote,
                        bit_unquoted,
                        bit_in_quote,
                    )
                    return None
                visited_unquoted.append(index)
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if open_char == "(":
            if in_quotes:
                if char == "{":
                    quote_brace_depth += 1
                elif char == "}":
                    if quote_brace_depth > 0:
                        quote_brace_depth -= 1
                elif char == '"' and quote_brace_depth == 0:
                    in_quotes = False
            elif track_quotes and char == '"' and brace_depth == 0:
                in_quotes = True
                quote_brace_depth = 0
            elif char == "{":
                brace_depth += 1
            elif char == "}":
                if brace_depth > 0:
                    brace_depth -= 1
            elif brace_depth == 0:
                if char == open_char:
                    depth += 1
                elif char == close_char:
                    depth -= 1
                    if depth == 0:
                        return text[start + 1 : index], index + 1
        elif in_quotes:
            if char == "{":
                quote_brace_depth += 1
            elif char == "}":
                if quote_brace_depth > 0:
                    quote_brace_depth -= 1
            elif char == '"' and quote_brace_depth == 0:
                in_quotes = False
        elif track_quotes and char == '"' and depth == 1:
            in_quotes = True
            quote_brace_depth = 0
        else:
            if char == open_char:
                depth += 1
            elif char == close_char:
                depth -= 1
                if depth == 0:
                    return text[start + 1 : index], index + 1
        index += 1
    if memo is not None:
        _mark_dead_states(
            memo, visited_unquoted, visited_in_quote, bit_unquoted, bit_in_quote
        )
    return None


def _read_braced(
    text: str,
    start: int,
    open_char: str,
    close_char: str,
    *,
    respect_quotes: bool = True,
    dead_states: bytearray | None = None,
) -> tuple[str, int]:
    if respect_quotes:
        found = _scan_braced(
            text,
            start,
            open_char,
            close_char,
            track_quotes=True,
            dead_states=dead_states,
        )
        if found is not None:
            return found
    # Either field-level braced values (where `"` is literal) or an unclosed quote
    # inside a malformed entry that swallowed the closing delimiter.
    fallback = _scan_braced(text, start, open_char, close_char, track_quotes=False)
    if fallback is not None:
        return fallback
    raise ValueError("unbalanced braces in BibTeX entry")


def _read_quoted_bibtex_value(text: str, start: int) -> tuple[str, int]:
    end = start + 1
    depth = 0
    length = len(text)
    while end < length:
        char = text[end]
        if char == "\\":
            end += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                raise _BibtexEntryError("unbalanced braces in BibTeX quoted value")
        elif char == '"' and depth == 0:
            return text[start + 1 : end], end + 1
        end += 1
    raise _BibtexEntryError("unclosed quote in BibTeX entry")


def _read_bare_bibtex_value(text: str, start: int) -> tuple[str, int]:
    end = start
    length = len(text)
    while end < length:
        char = text[end]
        if char == "\\":
            end += 2
            continue
        if char in ",#\r\n}":
            break
        end += 1
    return text[start:end].strip(), min(end, length)


def _read_single_bibtex_atom(text: str, index: int) -> tuple[str, int]:
    length = len(text)
    while index < length and text[index] in " \t\r\n":
        index += 1
    if index >= length:
        return "", index
    if text[index] == "{":
        try:
            return _read_braced(text, index, "{", "}", respect_quotes=False)
        except ValueError as exc:
            raise _BibtexEntryError(str(exc)) from exc
    if text[index] == '"':
        return _read_quoted_bibtex_value(text, index)
    return _read_bare_bibtex_value(text, index)


def _read_bibtex_value(text: str, index: int) -> tuple[str, int]:
    length = len(text)
    parts: list[str] = []
    while True:
        part, index = _read_single_bibtex_atom(text, index)
        parts.append(part)
        while index < length and text[index] in " \t\r\n":
            index += 1
        if index < length and text[index] == "#":
            index += 1
            continue
        break
    if index < length and text[index] == ",":
        index += 1
    return "".join(parts), index


def _bibtex_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    index = 0
    length = len(body)
    while index < length:
        while index < length and body[index] in " \t\r\n,":
            index += 1
        if index >= length:
            break
        name_start = index
        while index < length and body[index] not in "=, \t\r\n":
            index += 1
        name = body[name_start:index].strip().lower()
        if not name:
            index += 1
            continue
        while index < length and body[index] in " \t\r\n":
            index += 1
        if index >= length or body[index] != "=":
            raise _BibtexEntryError(f"malformed BibTeX field: {name}")
        index += 1
        value, index = _read_bibtex_value(body, index)
        fields[name] = value.strip()
    return fields


def _split_bibtex_authors(value: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
            index += 1
            continue
        if char == "}":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and value[index : index + 3].lower() == "and":
            before = index == 0 or value[index - 1].isspace()
            after = index + 3 >= length or value[index + 3].isspace()
            if before and after:
                parts.append(value[start:index])
                start = index + 3
                index += 3
                continue
        index += 1
    parts.append(value[start:])
    return [part.strip() for part in parts if part.strip()]


def _bibtex_record(fields: dict[str, str]) -> dict[str, Any]:
    title = sanitize_inline(_strip_braces(fields.get("title", "")))
    if not title:
        return {"title": "", "_error": "missing title"}
    authors_list: list[str] = []
    for part in _split_bibtex_authors(fields.get("author", "")):
        author = sanitize_inline(_strip_braces(part))
        if author:
            authors_list.append(author)
    journal_raw = (
        fields.get("journal")
        or fields.get("booktitle")
        or fields.get("publisher")
        or ""
    )
    journal = sanitize_inline(_strip_braces(journal_raw))
    year_raw = re.search(r"\d{4}", sanitize_inline(fields.get("year", "")))
    doi = _import_doi(sanitize_inline(_strip_braces(fields.get("doi", ""))))
    pmid_raw = sanitize_inline(_strip_braces(fields.get("pmid", "")))
    pmid = ""
    if pmid_raw:
        try:
            pmid = normalize_pmid(pmid_raw)
        except ValueError as exc:
            raise _BibtexEntryError(f"invalid PMID: {pmid_raw}") from exc
    abstract = sanitize_inline(_strip_braces(fields.get("abstract", "")))
    url = sanitize_inline(_strip_braces(fields.get("url", "")))
    return {
        "title": title,
        "authors": "; ".join(authors_list),
        "journal": journal,
        "year": int(year_raw.group(0)) if year_raw else None,
        "doi": doi,
        "pmid": pmid,
        "abstract": abstract,
        "url": url,
        "source": "bibtex",
    }


def parse_bibtex(text: str) -> list[dict[str, Any]]:
    text = text.lstrip("\ufeff")
    refs: list[dict[str, Any]] = []
    dead_states = bytearray(len(text))
    index = 0
    while True:
        at = text.find("@", index)
        if at < 0:
            break
        match = _BIBTEX_HEADER.match(text, at)
        if match is None:
            index = at + 1
            continue
        entry_type = match.group(1).lower()
        open_char = match.group(2)
        close_char = "}" if open_char == "{" else ")"
        open_index = match.end() - 1
        body, next_index = _read_braced(
            text, open_index, open_char, close_char, dead_states=dead_states
        )
        index = next_index
        if entry_type in {"comment", "preamble", "string"}:
            continue
        comma = body.find(",")
        if comma < 0:
            refs.append(
                {"title": "", "_error": "malformed BibTeX entry: missing key"}
            )
            continue
        try:
            fields = _bibtex_fields(body[comma + 1 :])
            refs.append(_bibtex_record(fields))
        except _BibtexEntryError as exc:
            refs.append({"title": "", "_error": str(exc)})
    return refs


def _first_ris_value(record: dict[str, list[str]], *tags: str) -> str:
    for tag in tags:
        values = record.get(tag)
        if values and values[0]:
            return values[0]
    return ""


def _first_ris_year(record: dict[str, list[str]]) -> int | None:
    for tag in ("PY", "Y1", "DA"):
        values = record.get(tag)
        if values:
            match = re.search(r"\d{4}", values[0])
            if match:
                return int(match.group(0))
    return None


_RIS_CONTINUATION_TAGS = frozenset({"TI", "T1", "AB", "N2"})


def parse_ris(text: str) -> list[dict[str, Any]]:
    text = text.lstrip("\ufeff")
    records: list[dict[str, list[str]]] = []
    current: dict[str, list[str]] = {}
    last_tag: str | None = None
    for raw_line in text.splitlines():
        stripped_right = raw_line.rstrip()
        match = _RIS_LINE.match(stripped_right)
        if not match:
            cont = sanitize_inline(stripped_right)
            if cont and last_tag in _RIS_CONTINUATION_TAGS and current.get(last_tag):
                current[last_tag][-1] = f"{current[last_tag][-1]} {cont}".strip()
            continue
        tag, parsed_value = match.group(1), sanitize_inline(match.group(2))
        if tag == "TY" and current:
            records.append(current)
            current = {}
            last_tag = None
        if tag == "ER":
            if current:
                records.append(current)
                current = {}
            last_tag = None
            continue
        current.setdefault(tag, []).append(parsed_value)
        last_tag = tag
    if current:
        records.append(current)

    refs: list[dict[str, Any]] = []
    for record in records:
        title = _first_ris_value(record, "TI", "T1")
        if not title:
            refs.append({"title": "", "_error": "missing title"})
            continue
        authors = "; ".join(
            author
            for tag in ("AU", "A1")
            for author in record.get(tag, [])
            if author
        )
        journal = _first_ris_value(record, "JO", "JF", "T2")
        year = _first_ris_year(record)
        doi = _import_doi(_first_ris_value(record, "DO"))
        pmid = ""
        for tag in ("PM", "AN"):
            for raw in record.get(tag, []):
                if not raw:
                    continue
                try:
                    pmid = normalize_pmid(raw)
                except ValueError:
                    continue
                break
            if pmid:
                break
        refs.append(
            {
                "title": title,
                "authors": authors,
                "journal": journal,
                "year": year,
                "doi": doi,
                "pmid": pmid,
                "abstract": _first_ris_value(record, "AB", "N2"),
                "url": _first_ris_value(record, "UR"),
                "source": "ris",
            }
        )
    return refs


def parse_references(text: str, fmt: str = "auto") -> list[dict[str, Any]]:
    if len(text.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ValueError("reference import exceeds 2 MB")
    text = text.lstrip("\ufeff")
    normalized = fmt.strip().lower()
    has_bibtex = _BIBTEX_DETECT.search(text) is not None
    has_ris = _RIS_DETECT.search(text) is not None
    if normalized in {"auto", ""}:
        if has_bibtex and has_ris:
            raise ValueError(
                "ambiguous reference format: both BibTeX and RIS markers found; "
                "specify format explicitly"
            )
        if has_bibtex:
            normalized = "bibtex"
        elif has_ris:
            normalized = "ris"
        else:
            raise ValueError("cannot detect reference format; use bibtex or ris")
    if normalized == "bibtex":
        refs = parse_bibtex(text)
    elif normalized == "ris":
        refs = parse_ris(text)
    else:
        raise ValueError(f"unsupported import format: {fmt}")
    if text.strip() and not refs:
        raise ValueError(f"no references found in {normalized} input")
    if len(refs) > MAX_IMPORT_ENTRIES:
        raise ValueError(f"too many references: {len(refs)} > {MAX_IMPORT_ENTRIES}")
    return refs


def import_references(
    home: Path | str,
    text: str,
    *,
    fmt: str = "auto",
    actor: str = "cli",
) -> dict[str, Any]:
    parsed = parse_references(text, fmt)
    imported: list[dict[str, Any]] = []
    errors: list[str] = []
    deduplicated = 0
    candidates: list[tuple[int, dict[str, Any]]] = []
    for index, item in enumerate(parsed, start=1):
        if item.get("_error") or not item.get("title"):
            errors.append(f"entry {index}: {item.get('_error', 'missing title')}")
            continue
        candidates.append((index, item))
    if candidates:
        with research_transaction(home) as conn:  # noqa: SIM117
            with ResearchObjectStore(home, conn=conn) as store:
                for index, item in candidates:
                    payload = {
                        key: value
                        for key, value in item.items()
                        if key
                        in {
                            "title",
                            "doi",
                            "pmid",
                            "authors",
                            "journal",
                            "year",
                            "abstract",
                            "url",
                        }
                    }
                    conn.execute("SAVEPOINT ref_import_item")
                    try:
                        result = add_reference_in_store(
                            store,
                            **payload,
                            source=str(item.get("source") or "import"),
                            actor=actor,
                        )
                    except (ValueError, KeyError) as exc:
                        conn.execute("ROLLBACK TO SAVEPOINT ref_import_item")
                        conn.execute("RELEASE SAVEPOINT ref_import_item")
                        errors.append(f"entry {index}: {exc}")
                        continue
                    conn.execute("RELEASE SAVEPOINT ref_import_item")
                    if result.get("deduplicated"):
                        deduplicated += 1
                    imported.append(
                        {
                            "reference_id": result["reference_id"],
                            "title": result["title"],
                            "deduplicated": bool(result.get("deduplicated")),
                        }
                    )
    return {
        "parsed": len(parsed),
        "imported": len(imported),
        "deduplicated": deduplicated,
        "errors": errors,
        "references": imported,
    }
