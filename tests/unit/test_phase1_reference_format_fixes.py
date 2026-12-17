"""Phase 1 fixes for reference parsing, formatting and online lookup."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from bacmap.research import reference_lookup
from bacmap.research.reference_format import (
    format_apa,
    format_vancouver,
    normalize_pmid,
    render_bibliography,
    to_bibtex,
    to_ris,
)
from bacmap.research.reference_import import (
    import_references,
    parse_references,
)
from bacmap.research.reference_lookup import (
    LiteratureDisabledError,
    literature_online_available,
    lookup_doi,
    lookup_pmid,
    lookup_reference,
)
from bacmap.research.references import ReferenceService
from bacmap.tools.spec import DataClass


def test_bibtex_parser_escaped_braces_quotes_and_top_level_authors():
    text = (
        "@article{a,\n"
        r"  title = {A \{ B \} C}," + "\n"
        "  year = {2025},\n"
        "  author = {Smith, J. and {World Health and Safety Organization} and Doe, A.}\n"
        "}\n"
        "@article{b,\n"
        '  title = "Quoted {nested {title}} with \\"escaped\\" quote ok",\n'
        "  year = {2024}\n"
        "}\n"
    )
    refs = parse_references(text, "bibtex")
    assert len(refs) == 2
    first, second = refs
    assert first["title"] == "A { B } C"
    assert first["year"] == 2025
    assert first["authors"] == (
        "Smith, J.; World Health and Safety Organization; Doe, A."
    )
    assert second["title"].startswith("Quoted nested title with")
    assert second["title"].endswith("quote ok")
    assert second["year"] == 2024


def test_bibtex_parser_isolates_malformed_entries_but_rejects_unbalanced(tmp_path: Path):
    text = (
        "@article{good1, title={First}, year={2020}}\n"
        '@article{bad, title = "unterminated, year = {2021}}\n'
        "@article{good2, title={Second}, year={2022}}\n"
    )
    refs = parse_references(text, "bibtex")
    assert [ref["title"] for ref in refs if not ref.get("_error")] == [
        "First",
        "Second",
    ]
    failures = [ref["_error"] for ref in refs if ref.get("_error")]
    assert len(failures) == 1
    assert "unclosed quote" in failures[0]

    imported = import_references(tmp_path, text, fmt="bibtex", actor="t")
    assert imported["parsed"] == 3
    assert imported["imported"] == 2
    assert len(imported["errors"]) == 1
    assert "unclosed quote" in imported["errors"][0]

    with pytest.raises(ValueError, match="unbalanced braces in BibTeX entry"):
        parse_references("@article{broken, title={unclosed", "bibtex")


def test_bibtex_export_unique_keys_roundtrip_and_raw_identifiers():
    base = {
        "reference_id": "ref-x",
        "authors": "Zhang A",
        "year": "2025",
        "title": "x",
        "doi": "10.1000/a_b&c",
        "url": "https://example.org/a_b?x=1&y=2%25",
        "pmid": "PMID: 123456",
        "journal": "J_CM",
        "abstract": r"a\b {braces} & 100%",
    }
    natural = {**base, "reference_id": "ref-natural", "title": "xa"}
    refs = [{**base, "reference_id": "ref-1"}, {**base, "reference_id": "ref-2"}, natural]
    rendered = render_bibliography(refs, "bibtex")
    keys = re.findall(r"@article\{([^,]+),", rendered)
    assert len(keys) == 3
    assert len(set(keys)) == 3
    assert all(re.fullmatch(r"[A-Za-z0-9]+", key) for key in keys)

    many = [
        {**base, "reference_id": f"ref-{index}", "title": "x"}
        for index in range(28)
    ]
    many_rendered = render_bibliography(many, "bibtex")
    many_keys = re.findall(r"@article\{([^,]+),", many_rendered)
    assert len(many_keys) == 28
    assert len(set(many_keys)) == 28
    assert all(re.fullmatch(r"[A-Za-z0-9]+", key) for key in many_keys)
    assert "zhang2025xaa" in many_keys

    exported = to_bibtex(refs[0])
    assert "doi = {10.1000/a_b&c}" in exported
    assert "url = {https://example.org/a_b?x=1&y=2%25}" in exported
    assert "pmid = {123456}" in exported
    reparsed = parse_references(exported, "bibtex")[0]
    assert reparsed["title"] == refs[0]["title"]
    assert reparsed["authors"] == refs[0]["authors"]
    assert reparsed["journal"] == refs[0]["journal"]
    assert reparsed["abstract"] == refs[0]["abstract"]
    assert reparsed["doi"] == refs[0]["doi"]
    assert reparsed["url"] == refs[0]["url"]
    assert reparsed["pmid"] == "123456"


def test_reference_formats_neutralize_newlines_and_control_chars():
    ref = {
        "reference_id": "ref-1",
        "title": "Legit\n\n## Forged section\nclaim\twith\x00ctrl",
        "authors": "Zhang\n## Forged author\r\nLi M",
        "journal": "J\n## Forged journal",
        "year": "2025\n## Forged year",
        "doi": "10.1000/x\n## Forged doi",
        "pmid": "123\n## Forged pmid",
        "url": "https://example.org/a\n## Forged url",
        "abstract": "line one\nline two",
    }
    vancouver = format_vancouver(ref)
    apa = format_apa(ref)
    markdown = render_bibliography([ref], "markdown")
    for text in (vancouver, apa):
        assert "\n" not in text
        assert "\r" not in text
        assert "\x00" not in text
    assert len(markdown.splitlines()) == 1
    assert not any(line.lstrip().startswith("#") for line in markdown.splitlines())
    assert "Forged section" in markdown
    assert "\n##" not in markdown

    bib = to_bibtex(ref)
    assert "\n## Forged" not in bib
    parsed_bib = parse_references(bib, "bibtex")[0]
    assert "\n" not in parsed_bib["title"]
    assert "\x00" not in parsed_bib["title"]
    assert parsed_bib["title"] == "Legit ## Forged section claim withctrl"
    assert parsed_bib["authors"] == "Zhang ## Forged author Li M"
    assert parsed_bib["journal"] == "J ## Forged journal"
    assert parsed_bib["pmid"] == ""

    ris = to_ris(ref)
    assert all(
        line == "ER  -"
        or line.startswith(
            ("TY  - ", "TI  - ", "AU  - ", "JO  - ", "PY  - ", "DO  - ",
             "UR  - ", "AB  - ", "ID  - ")
        )
        for line in ris.splitlines()
    )
    parsed_ris = parse_references(ris, "ris")[0]
    assert "\n" not in parsed_ris["title"]
    assert parsed_ris["title"] == "Legit ## Forged section claim withctrl"


def test_reference_import_normalizes_embedded_newlines(tmp_path: Path):
    bib = (
        "@article{k,\n"
        "  title = {Line one\n\n## Forged section},\n"
        "  author = {Doe, J.\nand Roe, R.},\n"
        "  journal = {J\nInfect},\n"
        "  year = {2025}\n"
        "}\n"
    )
    refs = parse_references(bib, "bibtex")
    assert refs[0]["title"] == "Line one ## Forged section"
    assert refs[0]["authors"] == "Doe, J.; Roe, R."
    assert refs[0]["journal"] == "J Infect"
    imported = import_references(tmp_path, bib, fmt="bibtex", actor="t")
    assert imported["imported"] == 1
    stored = ReferenceService(tmp_path).get_reference(imported["references"][0]["reference_id"])
    assert stored.title == "Line one ## Forged section"
    assert "\n" not in stored.title

    ris = "TY  - JOUR\nTI  - Line\tone\x01control\nAU  - Zhang W\nPY  - 2024\nER  -\n"
    parsed_ris = parse_references(ris, "ris")[0]
    assert parsed_ris["title"] == "Line onecontrol"


def test_auto_format_detection_strong_markers_conflict_and_zero_entries():
    ris = (
        "TY  - JOUR\n"
        "TI  - Contact a@b.cn about {braces} in title\n"
        "AU  - Zhang W\n"
        "PY  - 2024\n"
        "ER  -\n"
    )
    refs = parse_references(ris, "auto")
    assert len(refs) == 1
    assert refs[0]["title"] == "Contact a@b.cn about {braces} in title"

    bib = "@article{k, title={T}, year={2025}}"
    assert parse_references(bib, "auto")[0]["title"] == "T"

    conflict = "TY  - JOUR\nTI  - RIS title\nER  -\n@article{k, title={Bib title}}\n"
    with pytest.raises(ValueError, match="ambiguous reference format"):
        parse_references(conflict, "auto")
    assert parse_references(conflict, "ris")[0]["title"] == "RIS title"

    for fmt in ("bibtex", "ris"):
        with pytest.raises(ValueError, match="no references found"):
            parse_references("just some text", fmt)
    with pytest.raises(ValueError, match="no references found"):
        parse_references("@comment{only a comment}", "bibtex")
    assert parse_references("", "bibtex") == []
    assert parse_references("", "ris") == []
    assert parse_references("   \n\t", "bibtex") == []


def test_online_lookup_disabled_fails_closed_before_fetcher(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("BACMAP_LITERATURE_ONLINE", raising=False)
    monkeypatch.setenv("BACMAP_CONFIG", str(tmp_path / "missing.toml"))
    calls: list[str] = []

    def fetcher(url: str, timeout: float) -> dict[str, Any]:
        calls.append(url)
        return {}

    for call in (
        lambda: lookup_doi("10.1000/online", fetcher=fetcher, home=tmp_path),
        lambda: lookup_pmid("123456", fetcher=fetcher, home=tmp_path),
        lambda: lookup_reference(
            doi="10.1000/online", fetcher=fetcher, home=tmp_path
        ),
        lambda: lookup_reference(pmid="123456", fetcher=fetcher, home=tmp_path),
    ):
        with pytest.raises(LiteratureDisabledError, match="disabled"):
            call()
    with pytest.raises(LiteratureDisabledError, match="disabled"):
        reference_lookup._http_json("https://api.crossref.org/works/10.1000/x")
    assert calls == []
    assert literature_online_available(home=tmp_path) is False


def test_online_lookup_policy_denied_fails_closed_and_capability(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
    monkeypatch.delenv("BACMAP_CONFIG", raising=False)
    (tmp_path / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D0"\n'
        'ai_max_data_class = "D0"\n',
        encoding="utf-8",
    )
    calls: list[str] = []

    def fetcher(url: str, timeout: float) -> dict[str, Any]:
        calls.append(url)
        raise AssertionError("policy denial must happen before fetch")

    for call in (
        lambda: lookup_doi("10.1000/online", fetcher=fetcher, home=tmp_path),
        lambda: lookup_pmid("123456", fetcher=fetcher, home=tmp_path),
        lambda: lookup_reference(pmid="123456", fetcher=fetcher, home=tmp_path),
    ):
        with pytest.raises(LiteratureDisabledError, match="data policy"):
            call()
    assert calls == []
    assert literature_online_available(home=tmp_path) is False
    assert literature_online_available(policy=DataClass.D0) is False
    assert literature_online_available(policy="D0") is False
    assert literature_online_available(policy="D1") is True
    assert literature_online_available(policy=DataClass.D1) is True

    monkeypatch.setenv("BACMAP_CONFIG", str(tmp_path / "config.toml"))
    with pytest.raises(LiteratureDisabledError, match="data policy"):
        reference_lookup._http_json("https://api.crossref.org/works/10.1000/x")


def test_pmid_normalization_in_import_and_format():
    assert normalize_pmid("PMID: 123456") == "123456"
    assert normalize_pmid(" 123456 ") == "123456"
    for bad in ("12x", "PMID123", "123\n456"):
        with pytest.raises(ValueError, match="invalid PMID"):
            normalize_pmid(bad)

    bib = "@article{k, title={Paper}, pmid = {PMID: 123456}}"
    assert parse_references(bib, "bibtex")[0]["pmid"] == "123456"
    ris = "TY  - JOUR\nTI  - Paper\nAN  - PMID: 998877\nER  -\n"
    assert parse_references(ris, "ris")[0]["pmid"] == "998877"

    bad_bib = (
        "@article{bad, title={Bad}, pmid={not-a-pmid}}\n"
        "@article{ok, title={Ok}, year={2025}}\n"
    )
    parsed = parse_references(bad_bib, "bibtex")
    assert [ref["title"] for ref in parsed if not ref.get("_error")] == ["Ok"]
    assert any("invalid PMID" in ref.get("_error", "") for ref in parsed)

    ref = {"title": "Paper", "pmid": "PMID: 123456"}
    assert "PMID:123456" in format_vancouver(ref)
    assert "pmid = {123456}" in to_bibtex(ref)
    assert "AN  - 123456" in to_ris(ref)
    invalid_ref = {"title": "Paper", "pmid": "12x\n## evil"}
    assert "PMID:" not in format_vancouver(invalid_ref)
    assert "pmid = " not in to_bibtex(invalid_ref)
    assert "AN  - " not in to_ris(invalid_ref)
