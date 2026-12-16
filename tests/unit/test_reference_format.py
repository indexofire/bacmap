"""文献引用格式化与 BibTeX/RIS 导出（v1.10.87）。"""

from __future__ import annotations

import pytest

from bacmap.research.reference_format import (
    citation_key,
    format_apa,
    format_vancouver,
    render_bibliography,
    to_bibtex,
    to_ris,
)

REF = {
    "reference_id": "ref-1",
    "doi": "10.1000/x",
    "pmid": "12345",
    "title": "NDM carbapenemase surveillance",
    "authors": "Zhang et al.",
    "journal": "J Clin Microbiol",
    "year": 2025,
    "abstract": "A study with {braces} and \\backslash.",
    "url": "https://example.org/ref",
}


def test_vancouver_apa_and_citation_key():
    assert format_vancouver(REF) == (
        "Zhang et al. NDM carbapenemase surveillance. J Clin Microbiol. 2025."
        " doi:10.1000/x PMID:12345"
    )
    assert format_apa(REF).startswith("Zhang et al. (2025). NDM carbapenemase surveillance.")
    assert citation_key(REF) == "zhang2025ndm"


def test_bibtex_ris_and_markdown_bibliography():
    bib = to_bibtex(REF)
    assert bib.startswith("@article{zhang2025ndm,")
    assert "title = {NDM carbapenemase surveillance}" in bib
    assert "\\{braces\\}" in bib
    assert "note = {bacmap:ref-1}" in bib

    ris = to_ris(REF)
    assert "TY  - JOUR" in ris
    assert "TI  - NDM carbapenemase surveillance" in ris
    assert "DO  - 10.1000/x" in ris
    assert "AN  - 12345" in ris
    assert ris.endswith("ER  -")

    rendered = render_bibliography([REF], "bibtex")
    assert rendered.startswith("@article{zhang2025ndm,")
    assert render_bibliography([REF], "ris").startswith("TY  - JOUR")
    assert render_bibliography([REF], "markdown").startswith(
        "1. Zhang et al. NDM carbapenemase surveillance."
    )


def test_bibtex_duplicate_keys_suffixed() -> None:
    other = {**REF, "reference_id": "ref-2"}
    rendered = render_bibliography([REF, other], "bibtex")
    assert "@article{zhang2025ndm," in rendered
    assert "@article{zhang2025ndma," in rendered


def test_unsupported_format_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported reference format"):
        render_bibliography([REF], "docx")
