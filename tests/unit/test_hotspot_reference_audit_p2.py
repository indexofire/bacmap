"""Regression tests for the hotspots/reports/references audit findings."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bacmap.research import hotspot_mining, reference_lookup
from bacmap.research.claim_export import _safe_path, export_claim_evidence
from bacmap.research.claim_export import _table as claim_table
from bacmap.research.hotspot_mining import summarize_hotspot
from bacmap.research.hotspot_report import (
    _safe_report_path,
    generate_hotspot_report,
)
from bacmap.research.hotspot_report import (
    _table as report_table,
)
from bacmap.research.hotspots import HotspotService, preview_query
from bacmap.research.reference_format import to_bibtex
from bacmap.research.reference_import import import_references, parse_references
from bacmap.research.reference_lookup import (
    LiteratureDisabledError,
    LiteratureLookupError,
    import_reference_lookup,
    normalize_doi,
)
from bacmap.research.references import ReferenceService
from bacmap.research.service import ResearchObjectService
from bacmap.research.store import ResearchObjectStore
from bacmap.store.genome_object_service import ensure_gom_schema
from bacmap.store.lab_results import LabResultService
from bacmap.store.schema import ensure_data_schema
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService


def _build_home(home: Path) -> None:
    ensure_gom_schema(home / "gom.sqlite")
    ensure_data_schema(home / "data" / "bacmap.sqlite")
    index = StrainGenotypeIndex(home / "gom.sqlite")
    index.upsert(
        strain_id="S1",
        species="Klebsiella pneumoniae",
        organism="Klebsiella pneumoniae",
        serotype="KL64",
        mlst_st="ST11",
        amr_genes=[{"gene": "blaNDM-1", "database": "card"}],
        plasmid_types=["IncX3"],
        analysis_date="2026-01-05",
        gc_pct=100.0,
        specimen_id="SP1",
        isolate_id="ISO1",
    )
    index.upsert(
        strain_id="S2",
        species="Escherichia coli",
        organism="Escherichia coli",
        mlst_st="ST131",
        amr_genes=[{"gene": "mcr-1", "database": "card"}],
        analysis_date="2026-02-01",
        gc_pct=50.0,
        specimen_id="SP2",
        isolate_id="ISO2",
    )
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as metadata:
        metadata.upsert(
            "S1",
            {
                "province": "广东",
                "sample_source": "food",
                "collection_date": "2026-01-05",
            },
        )
        metadata.upsert(
            "S2",
            {
                "province": "广西",
                "sample_source": "clinical",
                "collection_date": "2026-02-01",
            },
        )
    with LabResultService(home / "data" / "bacmap.sqlite") as labs:
        labs.add("S1", "antimicrobial", "meropenem", "R", interpretation="R")
        labs.add("S2", "antimicrobial", "meropenem", "S", interpretation="S")
        labs.add(
            "SP1",
            "antimicrobial",
            "specimen_scoped_test",
            "R",
            interpretation="R",
            subject_type="specimen",
            subject_id="SP1",
        )
        labs.add(
            "ISO1",
            "antimicrobial",
            "isolate_scoped_test",
            "R",
            interpretation="R",
            subject_type="isolate",
            subject_id="ISO1",
        )


@pytest.fixture
def home(tmp_path: Path) -> Path:
    _build_home(tmp_path)
    return tmp_path


def _hotspot_with_two_queryers(home: Path) -> tuple[str, str, str]:
    service = HotspotService(home)
    hotspot = service.create_hotspot("two queryers", actor="t")
    q1 = service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}
            ]
        },
        actor="t",
    )
    q2 = service.create_queryer(
        hotspot.hotspot_id,
        "mcr",
        {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["mcr-1"]}
            ]
        },
        actor="t",
    )
    return hotspot.hotspot_id, q1.queryer_id, q2.queryer_id


def test_prefilter_is_conservative_for_mixed_date_and_number_formats(home: Path):
    # "2026-01-05" and "20260105" normalize to the same date in Python.
    date_dsl = {
        "all": [{"field": "analysis_date", "op": "gte", "value": "20260105"}]
    }
    assert preview_query(home, date_dsl)["count"] == 2

    # Stored REAL 100.0 equals numeric string "100"/"100.0" in the evaluator.
    number_dsl = {"all": [{"field": "gc_pct", "op": "eq", "value": "100"}]}
    result = preview_query(home, number_dsl)
    assert result["count"] == 1
    assert result["items"][0]["strain_id"] == "S1"
    in_dsl = {"all": [{"field": "gc_pct", "op": "in", "value": ["100"]}]}
    assert preview_query(home, in_dsl)["count"] == 1


def test_specimen_and_isolate_scoped_labs_attach_to_strain(home: Path):
    specimen_dsl = {
        "all": [
            {"field": "lab_test_name", "op": "eq", "value": "specimen_scoped_test"}
        ]
    }
    specimen = preview_query(home, specimen_dsl)
    assert specimen["count"] == 1
    assert specimen["items"][0]["strain_id"] == "S1"

    isolate_dsl = {
        "all": [
            {"field": "lab_test_name", "op": "eq", "value": "isolate_scoped_test"}
        ]
    }
    isolate = preview_query(home, isolate_dsl)
    assert isolate["count"] == 1
    assert isolate["items"][0]["strain_id"] == "S1"


def test_list_hotspots_unread_count_is_per_user(home: Path):
    service = HotspotService(home)
    hotspot = service.create_hotspot("unread list", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}
            ]
        },
        actor="t",
    )
    assert service.mark_seen(hotspot.hotspot_id, user_id="alice") == 1
    alice = service.list_hotspots(user_id="alice")
    bob = service.list_hotspots(user_id="bob")
    assert alice[0].unread_count == 0
    assert bob[0].unread_count == 1


def test_queryer_scoped_report_and_claim_draft(home: Path):
    hotspot_id, q1, q2 = _hotspot_with_two_queryers(home)
    report = generate_hotspot_report(
        home,
        hotspot_id,
        queryer_id=q1,
        background="all",
        min_matches=1,
        actor="t",
    )
    assert report["queryer_id"] == q1
    assert report["summary"]["n_matches"] == 1
    text = Path(report["path"]).read_text(encoding="utf-8")
    assert q1 in text
    assert q2 not in text
    assert "S1" in text
    assert "S2" not in text

    study = ResearchObjectService(home).create_study("scoped claim", actor="t")
    claim = HotspotService(home).create_claim_draft(
        hotspot_id,
        study_id=study.study_id,
        claim_type="observation",
        wording="scoped hotspot observation",
        evidence_level="E1",
        report_id=report["report_id"],
        actor="t",
    )
    assert claim.evidence["queryer_ids"] == [q1]
    assert claim.evidence["match_ids"] == [
        item["match_id"]
        for item in HotspotService(home).list_matches(
            hotspot_id, queryer_id=q1
        )["items"]
    ]
    assert claim.evidence["mining"]["n_matches"] == 1


def test_direct_store_citation_lock_guard_missing_is_checked_indirectly(home: Path):
    # Re-reviewing an approved claim is already blocked; the service path also
    # rejects citation edits. (Direct store link/unlink hardening lives in
    # store.py, outside this area's edit scope.)
    service = ReferenceService(home)
    reference = service.add_reference(title="Lock ref", actor="t")
    objects = ResearchObjectService(home)
    study = objects.create_study("lock", actor="t")
    claim = objects.create_claim(
        study.study_id, "observation", "obs", "E0", {}, "t"
    )
    service.link_to_claim(claim.claim_id, reference["reference_id"], actor="t")
    objects.review_claim(claim.claim_id, "approve", "ok", "t")
    with pytest.raises(Exception, match="terminal"):
        objects.review_claim(claim.claim_id, "challenge", "retry", "t")
    with pytest.raises(ValueError, match="citations are locked"):
        service.unlink_from_claim(
            claim.claim_id, reference["reference_id"], actor="t"
        )


def test_doi_normalization_deduplicates_prefixes_and_ris(tmp_path: Path):
    assert normalize_doi("doi: 10.1000/ABC") == "10.1000/ABC"
    assert normalize_doi("http://doi.org/10.1000/ABC") == "10.1000/ABC"
    assert normalize_doi("https://dx.doi.org/10.1000%2FABC") == "10.1000/ABC"
    with pytest.raises(ValueError, match="invalid DOI"):
        normalize_doi("10.1000/%ZZ")

    service = ReferenceService(tmp_path)
    first = service.add_reference(
        title="First", doi="http://doi.org/10.1000/X", actor="t"
    )
    duplicate = service.add_reference(
        title="Duplicate", doi="doi:10.1000/x", actor="t"
    )
    assert duplicate["reference_id"] == first["reference_id"]
    assert duplicate["deduplicated"] is True
    assert first["doi"] == "10.1000/X"

    ris = (
        "TY  - JOUR\nTI  - RIS URL DOI\n"
        "DO  - https://doi.org/10.1000/ris-url\nER  -\n"
    )
    imported = import_references(tmp_path, ris, fmt="ris", actor="t")
    assert imported["imported"] == 1
    again = service.add_reference(
        title="RIS URL DOI", doi="10.1000/RIS-URL", actor="t"
    )
    assert again["deduplicated"] is True
    assert again["reference_id"] == imported["references"][0]["reference_id"]

    parsed = parse_references(
        "@article{k, title={Bib}, doi={doi:10.1000/bib-prefix}}", "bibtex"
    )
    assert parsed[0]["doi"] == "10.1000/bib-prefix"


def test_bibtex_escaping_and_semicolon_authors(tmp_path: Path):
    ref = {
        "reference_id": "ref-1",
        "title": "100% & under_score # $ {brace}",
        "authors": "Zhang, Wei; Li, Ming",
        "journal": "J_CM",
        "year": 2025,
        "doi": "10.1000/x",
        "abstract": "a\\b",
        "url": "https://example.org/ref",
    }
    bib = to_bibtex(ref)
    assert "author = {Zhang, Wei and Li, Ming}" in bib
    assert "100\\% \\& under\\_score \\# \\$ \\{brace\\}" in bib
    assert "a\\textbackslash{}b" in bib
    assert "\\textbackslash\\{\\}" not in bib

    parsed = parse_references(
        "@article{k, title={A & B}, author={Zhang, Wei and Li, Ming}}",
        "bibtex",
    )
    exported = to_bibtex(parsed[0], key="k")
    assert "author = {Zhang, Wei and Li, Ming}" in exported
    reparsed = parse_references(exported, "bibtex")
    assert reparsed[0]["authors"] == "Zhang, Wei; Li, Ming"


def test_redirect_handler_and_final_url_allowlist(monkeypatch):
    import urllib.request

    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
    monkeypatch.setenv("BACMAP_CONFIG", "/nonexistent/bacmap-test-config.toml")
    handler = reference_lookup._SafeRedirectHandler("api.crossref.org")
    req = urllib.request.Request("https://api.crossref.org/works/10.1000/x")
    for target in (
        "http://api.crossref.org/works/10.1000/x",
        "https://evil.example/works/10.1000/x",
        "https://eutils.ncbi.nlm.nih.gov/works/10.1000/x",
        "https://127.0.0.1/works/10.1000/x",
    ):
        with pytest.raises(LiteratureLookupError):
            handler.redirect_request(req, None, 302, "Found", {}, target)

    class FakeResponse:
        def __init__(self, url: str) -> None:
            self._url = url

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def geturl(self) -> str:
            return self._url

        def read(self, _limit: int) -> bytes:
            return b"{}"

    class FakeOpener:
        def open(self, _request: object, timeout: float) -> FakeResponse:
            return FakeResponse("http://127.0.0.1/secret")

    monkeypatch.setattr(
        urllib.request, "build_opener", lambda _handler: FakeOpener()
    )
    with pytest.raises(LiteratureLookupError):
        reference_lookup._http_json("https://api.crossref.org/works/10.1000/x")


def test_lookup_respects_data_policy(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BACMAP_CONFIG", raising=False)
    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
    (tmp_path / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D0"\n'
        'ai_max_data_class = "D0"\n',
        encoding="utf-8",
    )

    def fetcher(_url: str, _timeout: float) -> dict[str, Any]:
        raise AssertionError("policy denial must happen before network access")

    with pytest.raises(LiteratureDisabledError, match="data policy"):
        import_reference_lookup(
            tmp_path, doi="10.1000/online", fetcher=fetcher, actor="t"
        )


def test_reanalysis_same_strain_does_not_duplicate_match(home: Path):
    service = HotspotService(home)
    hotspot = service.create_hotspot("dedup run", actor="t")
    queryer = service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}
            ]
        },
        actor="t",
    )
    assert queryer.match_count == 1
    result = service.scan_subjects(["S1"], task_id="T2", run_id="R2")
    assert result["new_matches"] == 0
    detail = service.get_hotspot(hotspot.hotspot_id)
    assert detail["match_total"] == 1
    assert detail["matches"][0]["run_id"] == "R2"
    assert service.unread_counts()["total"] == 1


def test_mining_excludes_dismissed_matches_from_background(home: Path):
    service = HotspotService(home)
    hotspot = service.create_hotspot("dismissed bg", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}
            ]
        },
        actor="t",
    )
    match = service.list_matches(hotspot.hotspot_id)["items"][0]
    assert service.dismiss_match(match["match_id"]) is True
    result = summarize_hotspot(home, hotspot.hotspot_id, background="all")
    assert result["n_matches"] == 0
    assert result["n_background"] == 1


def test_mining_same_species_filters_before_background_limit(home: Path, monkeypatch):
    index = StrainGenotypeIndex(home / "gom.sqlite")
    index.upsert(
        strain_id="S3",
        species="Klebsiella pneumoniae",
        analysis_date="2025-12-01",
    )
    index.upsert(
        strain_id="S4",
        species="Klebsiella pneumoniae",
        analysis_date="2025-11-01",
    )
    service = HotspotService(home)
    hotspot = service.create_hotspot("same species limit", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}
            ]
        },
        actor="t",
    )
    monkeypatch.setattr(hotspot_mining, "MAX_BACKGROUND", 1)
    result = summarize_hotspot(home, hotspot.hotspot_id, background="same_species")
    assert result["n_background"] == 1
    assert any("background truncated" in warning for warning in result["warnings"])


def test_mining_paginates_matches_and_counts_total(tmp_path: Path, monkeypatch):
    import bacmap.research.hotspots as hotspots_mod

    class FakeMatch:
        def __init__(self, index: int) -> None:
            self.subject_id = f"S{index}"
            self.dismissed_at = ""

    class FakeStore:
        def __init__(self, _home: Path) -> None:
            pass

        def __enter__(self) -> FakeStore:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def get_hotspot(self, _hotspot_id: str) -> object:
            return object()

        def list_matches(
            self,
            _hotspot_id: str,
            *,
            queryer_id: str | None = None,
            include_dismissed: bool = False,
            limit: int = 100,
            offset: int = 0,
            user_id: str = "cli",
        ) -> tuple[list[FakeMatch], int]:
            total = 520
            page_limit = min(limit, 500)
            end = min(total, offset + page_limit)
            return [FakeMatch(i) for i in range(offset, end)], total

    monkeypatch.setattr(hotspots_mod, "HotspotStore", FakeStore)
    monkeypatch.setattr(
        hotspot_mining, "load_subjects", lambda _home, strain_ids=None: []
    )
    result = summarize_hotspot(tmp_path, "hotspot-fake", background="all")
    assert result["n_matches"] == 520
    assert result["n_unique_strains"] == 520
    assert any("no longer in the current index" in w for w in result["warnings"])


def test_shared_markdown_tables_and_safe_paths(tmp_path: Path):
    assert report_table(["A", "B"], []) == claim_table(["A", "B"], [])
    assert report_table(["A", "B"], []) == (
        "| A | B |\n| --- | --- |\n| — | — |"
    )
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(KeyError):
        _safe_report_path(tmp_path, str(outside))
    with pytest.raises(KeyError):
        _safe_path(tmp_path, str(outside))


def test_claim_export_read_rejects_tampered_path(tmp_path: Path):
    hotspot_id, _q1, _q2 = _hotspot_with_two_queryers(tmp_path)
    study = ResearchObjectService(tmp_path).create_study("export", actor="t")
    report = generate_hotspot_report(tmp_path, hotspot_id, actor="t", min_matches=1)
    claim = HotspotService(tmp_path).create_claim_draft(
        hotspot_id,
        study_id=study.study_id,
        claim_type="observation",
        wording="export tamper",
        evidence_level="E1",
        report_id=report["report_id"],
        actor="t",
    )
    payload = export_claim_evidence(tmp_path, claim.claim_id, actor="t")
    assert payload["export_id"].startswith("claim-export-")
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    with ResearchObjectStore(tmp_path) as store:
        store.add_claim_export(
            "claim-export-tampered",
            claim.claim_id,
            "0" * 64,
            str(outside),
            "t",
        )
    from bacmap.research.claim_export import read_claim_export

    with pytest.raises(KeyError, match="outside"):
        read_claim_export(tmp_path, claim.claim_id, "claim-export-tampered")
