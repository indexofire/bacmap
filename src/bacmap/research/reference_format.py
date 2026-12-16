"""文献引用格式化与导出（v1.10.87）。

支持 Vancouver/APA 文本引用以及 BibTeX/RIS/Markdown 导出。只处理本地登记的
元数据，不联网抓取；导出是确定性的字符串转换，不做引用匹配/查重之外的推断。
"""

from __future__ import annotations

import re
from typing import Any

Format = str  # "vancouver" | "apa" | "bibtex" | "ris" | "markdown"


def _get(ref: Any, key: str, default: Any = "") -> Any:
    if isinstance(ref, dict):
        return ref.get(key, default)
    return getattr(ref, key, default)


def _clean(value: Any) -> str:
    return str(value if value is not None else "").strip()


_BIBTEX_ESCAPES = {
    "\\": "\\textbackslash{}",
    "{": "\\{",
    "}": "\\}",
    "%": "\\%",
    "&": "\\&",
    "_": "\\_",
    "#": "\\#",
    "$": "\\$",
}


def _bibtex_escape(value: Any) -> str:
    text = _clean(value).replace("\n", " ").replace("\r", " ")
    # Single pass so braces/backslashes inserted by escaping are not re-escaped.
    return "".join(_BIBTEX_ESCAPES.get(char, char) for char in text)


def _bibtex_authors(value: Any) -> str:
    authors = _clean(value)
    if ";" not in authors:
        return authors
    return " and ".join(part.strip() for part in authors.split(";") if part.strip())


def _ris_escape(value: Any) -> str:
    return _clean(value).replace("\n", " ").replace("\r", " ")


def citation_key(ref: Any) -> str:
    """Deterministic ASCII key like ``zhang2025ndm`` (fallback ``ref<hash>``)."""
    authors = _clean(_get(ref, "authors"))
    year = _clean(_get(ref, "year"))
    title = _clean(_get(ref, "title"))
    surname = ""
    if authors:
        first = authors.split(";")[0].split(",")[0].strip()
        first = re.sub(r"\bet\s+al\.?$", "", first, flags=re.IGNORECASE).strip()
        words = [word for word in re.split(r"\s+", first) if word]
        if words:
            surname = words[0]
    title_word = ""
    for word in re.split(r"[^A-Za-z0-9]+", title):
        if word:
            title_word = word
            break
    base = re.sub(r"[^A-Za-z0-9]", "", f"{surname}{year}{title_word}").lower()
    if not base:
        ref_id = re.sub(r"[^A-Za-z0-9]", "", _clean(_get(ref, "reference_id")))
        base = f"ref{ref_id[-8:] or 'unnamed'}".lower()
    return base


def format_vancouver(ref: Any) -> str:
    authors = _clean(_get(ref, "authors")).rstrip(".") or "Anon"
    title = _clean(_get(ref, "title")).rstrip(".")
    journal = _clean(_get(ref, "journal")).rstrip(".")
    year = _clean(_get(ref, "year"))
    doi = _clean(_get(ref, "doi"))
    pmid = _clean(_get(ref, "pmid"))
    url = _clean(_get(ref, "url"))
    parts = [f"{authors}. {title}."]
    if journal:
        parts.append(f"{journal}.")
    if year:
        parts.append(f"{year}.")
    if doi:
        parts.append(f"doi:{doi}")
    if pmid:
        parts.append(f"PMID:{pmid}")
    if url and not doi:
        parts.append(url)
    return " ".join(parts)


def format_apa(ref: Any) -> str:
    authors = _clean(_get(ref, "authors")) or "Anonymous"
    year = _clean(_get(ref, "year")) or "n.d."
    title = _clean(_get(ref, "title")).rstrip(".")
    journal = _clean(_get(ref, "journal")).rstrip(".")
    doi = _clean(_get(ref, "doi"))
    url = _clean(_get(ref, "url"))
    text = f"{authors} ({year}). {title}."
    if journal:
        text += f" {journal}."
    if doi:
        text += f" https://doi.org/{doi}"
    elif url:
        text += f" {url}"
    return text


def to_bibtex(ref: Any, *, key: str | None = None) -> str:
    entry_key = key or citation_key(ref)
    fields: list[tuple[str, str]] = [
        ("title", _bibtex_escape(_get(ref, "title"))),
        ("author", _bibtex_escape(_bibtex_authors(_get(ref, "authors")))),
        ("journal", _bibtex_escape(_get(ref, "journal"))),
        ("year", _clean(_get(ref, "year"))),
        ("doi", _bibtex_escape(_get(ref, "doi"))),
        ("pmid", _bibtex_escape(_get(ref, "pmid"))),
        ("url", _bibtex_escape(_get(ref, "url"))),
        ("abstract", _bibtex_escape(_get(ref, "abstract"))),
        ("note", f"bacmap:{_clean(_get(ref, 'reference_id'))}"),
    ]
    body = ",\n".join(
        f"  {name} = {{{value}}}" for name, value in fields if value
    )
    return f"@article{{{entry_key},\n{body}\n}}"


def to_ris(ref: Any) -> str:
    lines = ["TY  - JOUR", f"TI  - {_ris_escape(_get(ref, 'title'))}"]
    authors = _clean(_get(ref, "authors"))
    if authors:
        for author in re.split(r"\s*;\s*", authors):
            if author:
                lines.append(f"AU  - {_ris_escape(author)}")
    for tag, key in (
        ("JO", "journal"),
        ("PY", "year"),
        ("DO", "doi"),
        ("UR", "url"),
        ("AB", "abstract"),
        ("ID", "reference_id"),
    ):
        value = _clean(_get(ref, key))
        if value:
            lines.append(f"{tag}  - {_ris_escape(value)}")
    pmid = _clean(_get(ref, "pmid"))
    if pmid:
        lines.append(f"AN  - {pmid}")
    lines.append("ER  -")
    return "\n".join(lines)


def render_bibliography(refs: list[Any], fmt: Format = "markdown") -> str:
    normalized = fmt.strip().lower()
    if normalized in {"vancouver", "text", "md", "markdown"}:
        lines = []
        for index, ref in enumerate(refs, start=1):
            lines.append(f"{index}. {format_vancouver(ref)}")
        return "\n".join(lines) + ("\n" if lines else "")
    if normalized == "apa":
        lines = [f"- {format_apa(ref)}" for ref in refs]
        return "\n".join(lines) + ("\n" if lines else "")
    if normalized == "bibtex":
        used: dict[str, int] = {}
        entries: list[str] = []
        for ref in refs:
            base = citation_key(ref)
            count = used.get(base, 0)
            used[base] = count + 1
            key = base if count == 0 else f"{base}{chr(ord('a') + count - 1)}"
            entries.append(to_bibtex(ref, key=key))
        return "\n\n".join(entries) + ("\n" if entries else "")
    if normalized == "ris":
        return "\n\n".join(to_ris(ref) for ref in refs) + ("\n" if refs else "")
    raise ValueError(f"unsupported reference format: {fmt}")
