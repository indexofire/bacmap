"""BibTeX / RIS 本地导入与去重（v1.10.88）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bacmap.research.reference_import import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_ENTRIES,
    import_references,
    parse_references,
)
from bacmap.research.references import ReferenceService

BIBTEX = """
@article{zhang2025,
  title = {{NDM} carbapenemase surveillance},
  author = {Zhang, Wei and Li, Ming},
  journal = {J Clin Microbiol},
  year = {2025},
  doi = {https://doi.org/10.1000/bib},
  abstract = {Nested {braces} handled},
  url = {https://example.org/bib}
}
@article{no-title, author = {Nobody}}
"""

RIS = """TY  - JOUR
TI  - RIS reference title
AU  - Zhang W
AU  - Li M
JO  - JCM
PY  - 2024
DO  - 10.1000/ris
AN  - 998877
UR  - https://example.org/ris
ER  -
"""


def test_parse_bibtex_fields_and_missing_title():
    refs = parse_references(BIBTEX, "auto")
    assert len(refs) == 2
    first = refs[0]
    assert first["title"] == "NDM carbapenemase surveillance"
    assert first["authors"] == "Zhang, Wei; Li, Ming"
    assert first["journal"] == "J Clin Microbiol"
    assert first["year"] == 2025
    assert first["doi"] == "10.1000/bib"
    assert first["abstract"] == "Nested braces handled"
    assert first["source"] == "bibtex"
    assert refs[1]["_error"] == "missing title"


def test_parse_ris_fields():
    refs = parse_references(RIS, "auto")
    assert len(refs) == 1
    ref = refs[0]
    assert ref["title"] == "RIS reference title"
    assert ref["authors"] == "Zhang W; Li M"
    assert ref["journal"] == "JCM"
    assert ref["year"] == 2024
    assert ref["doi"] == "10.1000/ris"
    assert ref["pmid"] == "998877"
    assert ref["source"] == "ris"


def test_import_deduplicates_and_reports_errors(tmp_path: Path):
    first = import_references(tmp_path, BIBTEX, fmt="auto", actor="t")
    assert first["parsed"] == 2
    assert first["imported"] == 1
    assert first["deduplicated"] == 0
    assert len(first["errors"]) == 1

    second = import_references(tmp_path, BIBTEX, fmt="auto", actor="t")
    assert second["imported"] == 1
    assert second["deduplicated"] == 1
    stored = ReferenceService(tmp_path).list_references("NDM")
    assert len(stored) == 1
    assert stored[0].doi == "10.1000/bib"


def test_import_rejects_unknown_format(tmp_path: Path):
    with pytest.raises(ValueError, match="cannot detect"):
        import_references(tmp_path, "not a reference file")
    with pytest.raises(ValueError, match="unsupported import format"):
        import_references(tmp_path, BIBTEX, fmt="docx")


def test_import_rejects_oversized_input(tmp_path: Path):
    oversized = "x" * (MAX_IMPORT_BYTES + 1)
    with pytest.raises(ValueError, match="reference import exceeds 2 MB"):
        parse_references(oversized, "bibtex")
    with pytest.raises(ValueError, match="reference import exceeds 2 MB"):
        import_references(tmp_path, oversized, fmt="bibtex")
    assert parse_references(" " * MAX_IMPORT_BYTES, "bibtex") == []


def test_import_enforces_entry_limit(tmp_path: Path):
    entry = "@article{k, title={T}}"
    at_limit = "\n".join([entry] * MAX_IMPORT_ENTRIES)
    refs = parse_references(at_limit, "bibtex")
    assert len(refs) == MAX_IMPORT_ENTRIES

    over_limit = "\n".join([entry] * (MAX_IMPORT_ENTRIES + 1))
    message = f"too many references: {MAX_IMPORT_ENTRIES + 1} > {MAX_IMPORT_ENTRIES}"
    with pytest.raises(ValueError, match=message):
        parse_references(over_limit, "bibtex")
    with pytest.raises(ValueError, match=message):
        import_references(tmp_path, over_limit, fmt="bibtex")


def test_malformed_and_empty_input_handling(tmp_path: Path):
    with pytest.raises(
        ValueError, match="cannot detect reference format; use bibtex or ris"
    ):
        parse_references("", "auto")
    with pytest.raises(
        ValueError, match="cannot detect reference format; use bibtex or ris"
    ):
        parse_references("   \n\t", "auto")
    assert parse_references("", "bibtex") == []
    assert parse_references("", "ris") == []

    unbalanced = "@article{broken, title={unclosed"
    with pytest.raises(ValueError, match="unbalanced braces in BibTeX entry"):
        parse_references(unbalanced, "bibtex")
    with pytest.raises(ValueError, match="unbalanced braces in BibTeX entry"):
        parse_references(unbalanced, "auto")
    with pytest.raises(ValueError, match="unbalanced braces in BibTeX entry"):
        import_references(tmp_path, unbalanced, fmt="bibtex")

    with pytest.raises(ValueError, match="no references found"):
        parse_references("not RIS content", "ris")
    missing_title = "TY  - JOUR\nAU  - Zhang W\nER  -\n"
    assert parse_references(missing_title, "ris") == [
        {"title": "", "_error": "missing title"}
    ]
    imported = import_references(tmp_path, missing_title, fmt="ris")
    assert imported["parsed"] == 1
    assert imported["imported"] == 0
    assert imported["errors"] == ["entry 1: missing title"]
