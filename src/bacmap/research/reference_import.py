"""文献导入：BibTeX / RIS 本地解析（v1.10.88）。

- 纯本地解析，不联网；输入文本上限 2 MB、最多 1000 条；
- 解析后逐条走 ``ReferenceService.add_reference``，DOI/PMID 自动去重；
- 缺少标题的条目记入 errors，不阻断其余条目。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from bacmap.research.references import ReferenceService, normalize_doi

MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ENTRIES = 1000

_RIS_LINE = re.compile(r"^([A-Z0-9]{2})\s{2}-\s?(.*)$")


def _import_doi(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    try:
        return normalize_doi(text)
    except ValueError:
        return text


def _strip_braces(value: str) -> str:
    return value.replace("{", "").replace("}", "").strip()


def _read_braced(text: str, start: int, open_char: str, close_char: str) -> tuple[str, int]:
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0:
                return text[start + 1 : index], index + 1
        index += 1
    raise ValueError("unbalanced braces in BibTeX entry")


def _read_bibtex_value(text: str, index: int) -> tuple[str, int]:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    if index >= len(text):
        return "", index
    if text[index] == "{":
        value, index = _read_braced(text, index, "{", "}")
    elif text[index] == '"':
        end = index + 1
        while end < len(text):
            if text[end] == '"' and text[end - 1] != "\\":
                break
            end += 1
        value = text[index + 1 : end]
        index = end + 1 if end < len(text) else end
    else:
        end = index
        while end < len(text) and text[end] not in ",\r\n}":
            end += 1
        value = text[index:end].strip()
        index = end
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    if index < len(text) and text[index] == ",":
        index += 1
    return value, index


def _bibtex_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    index = 0
    while index < len(body):
        while index < len(body) and body[index] in " \t\r\n,":
            index += 1
        if index >= len(body):
            break
        name_start = index
        while index < len(body) and body[index] not in "=, \t\r\n":
            index += 1
        name = body[name_start:index].strip().lower()
        while index < len(body) and body[index] != "=":
            if body[index] == ",":
                break
            index += 1
        if index >= len(body) or body[index] != "=":
            continue
        index += 1
        value, index = _read_bibtex_value(body, index)
        if name:
            fields[name] = value.strip()
    return fields


def parse_bibtex(text: str) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    index = 0
    while True:
        at = text.find("@", index)
        if at < 0:
            break
        cursor = at + 1
        while cursor < len(text) and (text[cursor].isalnum() or text[cursor] in "_-"):
            cursor += 1
        entry_type = text[at + 1 : cursor].lower()
        while cursor < len(text) and text[cursor] not in "{(":
            cursor += 1
        if cursor >= len(text):
            break
        open_char = text[cursor]
        close_char = "}" if open_char == "{" else ")"
        body, next_index = _read_braced(text, cursor, open_char, close_char)
        index = next_index
        if entry_type in {"comment", "preamble", "string"}:
            continue
        comma = body.find(",")
        if comma < 0:
            continue
        fields = _bibtex_fields(body[comma + 1 :])
        title = _strip_braces(fields.get("title", ""))
        if not title:
            refs.append({"title": "", "_error": "missing title"})
            continue
        authors = re.sub(r"\s+and\s+", "; ", fields.get("author", ""), flags=re.IGNORECASE)
        year_raw = re.search(r"\d{4}", fields.get("year", ""))
        doi = _import_doi(fields.get("doi", ""))
        pmid = fields.get("pmid", "").strip()
        refs.append(
            {
                "title": title,
                "authors": _strip_braces(authors),
                "journal": _strip_braces(
                    fields.get("journal")
                    or fields.get("booktitle")
                    or fields.get("publisher")
                    or ""
                ),
                "year": int(year_raw.group(0)) if year_raw else None,
                "doi": doi,
                "pmid": pmid,
                "abstract": _strip_braces(fields.get("abstract", "")),
                "url": fields.get("url", "").strip(),
                "source": "bibtex",
            }
        )
    return refs


def parse_ris(text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, list[str]] = {}
    for raw_line in text.splitlines():
        match = _RIS_LINE.match(raw_line.rstrip())
        if not match:
            continue
        tag, value = match.group(1), match.group(2).strip()
        if tag == "ER":
            records.append(current)
            current = {}
            continue
        current.setdefault(tag, []).append(value)
    if current:
        records.append(current)

    refs: list[dict[str, Any]] = []
    for record in records:
        title = next(
            (value[0] for tag in ("TI", "T1") if (value := record.get(tag))), ""
        )
        if not title:
            refs.append({"title": "", "_error": "missing title"})
            continue
        authors = "; ".join(
            value for tag in ("AU", "A1") for value in record.get(tag, []) if value
        )
        journal = next(
            (value[0] for tag in ("JO", "JF", "T2") if (value := record.get(tag))), ""
        )
        year_raw = next(
            (
                re.search(r"\d{4}", value[0])
                for tag in ("PY", "Y1", "DA")
                if (value := record.get(tag)) and re.search(r"\d{4}", value[0])
            ),
            None,
        )
        doi = _import_doi(
            next((value[0] for tag in ("DO",) if (value := record.get(tag))), "")
        )
        pmid = next(
            (
                value[0]
                for tag in ("AN", "PM")
                if (value := record.get(tag)) and value[0].isdigit()
            ),
            "",
        )
        refs.append(
            {
                "title": title,
                "authors": authors,
                "journal": journal,
                "year": int(year_raw.group(0)) if year_raw else None,
                "doi": doi,
                "pmid": pmid,
                "abstract": next(
                    (value[0] for tag in ("AB", "N2") if (value := record.get(tag))), ""
                ),
                "url": next(
                    (value[0] for tag in ("UR",) if (value := record.get(tag))), ""
                ),
                "source": "ris",
            }
        )
    return refs


def parse_references(text: str, fmt: str = "auto") -> list[dict[str, Any]]:
    if len(text.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ValueError("reference import exceeds 2 MB")
    normalized = fmt.strip().lower()
    if normalized in {"auto", ""}:
        if "@" in text and "{" in text:
            normalized = "bibtex"
        elif re.search(r"^TY\s{2}-", text, flags=re.MULTILINE):
            normalized = "ris"
        else:
            raise ValueError("cannot detect reference format; use bibtex or ris")
    if normalized == "bibtex":
        refs = parse_bibtex(text)
    elif normalized == "ris":
        refs = parse_ris(text)
    else:
        raise ValueError(f"unsupported import format: {fmt}")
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
    service = ReferenceService(home)
    imported: list[dict[str, Any]] = []
    errors: list[str] = []
    deduplicated = 0
    for index, item in enumerate(parsed, start=1):
        if item.get("_error") or not item.get("title"):
            errors.append(f"entry {index}: {item.get('_error', 'missing title')}")
            continue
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
        try:
            result = service.add_reference(
                **payload,
                source=str(item.get("source") or "import"),
                actor=actor,
            )
        except (ValueError, KeyError) as exc:
            errors.append(f"entry {index}: {exc}")
            continue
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
