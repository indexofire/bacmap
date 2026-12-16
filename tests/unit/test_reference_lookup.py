"""可选 DOI/PMID 在线元数据导入（v1.10.89，默认关闭）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bacmap.research.reference_lookup import (
    LiteratureDisabledError,
    LiteratureLookupError,
    import_reference_lookup,
    lookup_doi,
    lookup_pmid,
    lookup_reference,
    normalize_doi,
    normalize_pmid,
)
from bacmap.research.references import ReferenceService


def _fetcher(url: str, timeout: float):
    if "crossref.org" in url:
        return {
            "message": {
                "title": ["DOI metadata title"],
                "author": [{"family": "Zhang", "given": "Wei"}],
                "container-title": ["JCM"],
                "issued": {"date-parts": [[2025]]},
                "DOI": "10.1000/online",
                "URL": "https://doi.org/10.1000/online",
                "abstract": "<jats:p>Abstract text</jats:p>",
            }
        }
    if "eutils.ncbi.nlm.nih.gov" in url:
        return {
            "result": {
                "123456": {
                    "title": "PubMed metadata title",
                    "authors": [{"name": "Li M"}],
                    "fulljournalname": "Lancet",
                    "pubdate": "2024 Jan",
                    "articleids": [{"idtype": "doi", "value": "10.1000/pubmed"}],
                }
            }
        }
    if "europepmc" in url:
        return {
            "resultList": {
                "result": [
                    {
                        "title": "EuropePMC fallback title",
                        "authorString": "Wang X, Zhao Y",
                        "journalTitle": "Emerg Microbes Infect",
                        "pubYear": "2023",
                        "doi": "10.1000/epmc",
                        "abstractText": "Fallback abstract",
                    }
                ]
            }
        }
    raise AssertionError(f"unexpected URL: {url}")


def test_disabled_by_default(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("BACMAP_LITERATURE_ONLINE", raising=False)
    with pytest.raises(LiteratureDisabledError, match="disabled"):
        import_reference_lookup(tmp_path, doi="10.1000/online", fetcher=_fetcher)


def test_lookup_doi_and_import_dedup(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
    first = import_reference_lookup(
        tmp_path, doi="https://doi.org/10.1000/online", fetcher=_fetcher, actor="t"
    )
    assert first["title"] == "DOI metadata title"
    assert first["authors"] == "Zhang Wei"
    assert first["journal"] == "JCM"
    assert first["year"] == 2025
    assert first["source"] == "crossref"
    assert first["deduplicated"] is False

    second = import_reference_lookup(
        tmp_path, doi="10.1000/online", fetcher=_fetcher, actor="t"
    )
    assert second["deduplicated"] is True
    assert len(ReferenceService(tmp_path).list_references("DOI metadata")) == 1


def test_lookup_pmid_and_europepmc_fallback(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
    pubmed = lookup_pmid("123456", fetcher=_fetcher)
    assert pubmed["title"] == "PubMed metadata title"
    assert pubmed["doi"] == "10.1000/pubmed"
    assert pubmed["source"] == "pubmed"

    def fallback_fetcher(url: str, timeout: float):
        if "eutils.ncbi.nlm.nih.gov" in url:
            return {"result": {"123456": {"error": "cannot get document summary"}}}
        return _fetcher(url, timeout)

    fallback = lookup_pmid("123456", fetcher=fallback_fetcher)
    assert fallback["title"] == "EuropePMC fallback title"
    assert fallback["source"] == "europepmc"


def test_identifier_validation_and_upstream_errors(monkeypatch):
    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
    with pytest.raises(ValueError, match="invalid DOI"):
        normalize_doi("not-a-doi")
    with pytest.raises(ValueError, match="invalid PMID"):
        normalize_pmid("12x")
    with pytest.raises(ValueError, match="doi or pmid"):
        lookup_reference()

    def failing(url: str, timeout: float):
        raise LiteratureLookupError("upstream down")

    with pytest.raises(LiteratureLookupError, match="upstream down"):
        lookup_doi("10.1000/online", fetcher=failing)
