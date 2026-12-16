"""研究热点报告：Markdown、SHA256、历史记录与路径校验（v1.10.77）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from bacmap.research.claim_export import (
    export_claim_evidence,
    list_claim_exports,
    read_claim_export,
)
from bacmap.research.hotspot_report import (
    generate_hotspot_report,
    list_hotspot_reports,
    read_hotspot_report,
)
from bacmap.research.hotspots import HotspotService, HotspotStore
from bacmap.research.service import ResearchObjectService
from bacmap.research.store import ResearchObjectStore


@pytest.fixture
def home(research_home: Path) -> Path:
    return research_home


@pytest.fixture
def hotspot_id(home: Path) -> str:
    service = HotspotService(home)
    hotspot = service.create_hotspot(
        "碳青霉烯报告", "是否出现新组合？", ["AMR"], actor="t"
    )
    service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]},
        actor="t",
    )
    return hotspot.hotspot_id


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_generate_read_and_list_report(home: Path, hotspot_id: str):
    report = generate_hotspot_report(
        home, hotspot_id, background="same_species", actor="tester"
    )
    assert report["report_id"].startswith("hreport-")
    assert len(report["sha256"]) == 64
    assert report["background"] == "same_species"
    assert report["summary"]["n_matches"] == 1
    path = Path(report["path"])
    assert path.is_file()
    assert path.is_relative_to(home / "research" / "hotspots")
    text = path.read_text(encoding="utf-8")
    expected_sha = _sha256(text)
    assert report["sha256"] == expected_sha
    assert "# 研究热点报告：碳青霉烯报告" in text
    assert "blaNDM-1" in text
    assert "描述性筛选" in text
    assert "## 8. 限制与警告" in text

    items = list_hotspot_reports(home, hotspot_id)
    assert [item["report_id"] for item in items] == [report["report_id"]]
    assert items[0]["sha256"] == expected_sha
    latest, latest_path, latest_text = read_hotspot_report(home, hotspot_id)
    assert latest.report_id == report["report_id"]
    assert latest.sha256 == expected_sha
    assert latest_path == path
    assert latest_text == text


def test_report_belongs_to_hotspot(home: Path, hotspot_id: str):
    report = generate_hotspot_report(home, hotspot_id)
    other = HotspotService(home).create_hotspot("另一个", actor="t")
    with pytest.raises(KeyError, match="does not belong"):
        read_hotspot_report(home, other.hotspot_id, report["report_id"])


def test_report_missing_returns_key_error(home: Path, hotspot_id: str):
    with pytest.raises(KeyError, match="no reports"):
        read_hotspot_report(home, hotspot_id)


def test_report_rejects_tampered_path(home: Path, hotspot_id: str):
    outside = home / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    with HotspotStore(home) as store:
        store.add_report(
            "hreport-tampered",
            hotspot_id,
            "",
            "all",
            "0" * 64,
            str(outside),
            {},
            "t",
        )
    with pytest.raises(KeyError, match="outside"):
        read_hotspot_report(home, hotspot_id, "hreport-tampered")


def test_create_claim_draft_from_report(home: Path, hotspot_id: str):
    study = ResearchObjectService(home).create_study("claim evidence", actor="t")
    report = generate_hotspot_report(home, hotspot_id, actor="t")
    report_text = Path(report["path"]).read_text(encoding="utf-8")
    expected_sha = _sha256(report_text)
    assert report["sha256"] == expected_sha
    claim = HotspotService(home).create_claim_draft(
        hotspot_id,
        study_id=study.study_id,
        claim_type="observation",
        wording="blaNDM enrichment observed in the hotspot",
        evidence_level="E1",
        actor="t",
    )
    assert claim.study_id == study.study_id
    assert claim.status.value == "proposed"
    assert claim.evidence["report_id"] == report["report_id"]
    assert claim.evidence["report_sha256"] == expected_sha
    with ResearchObjectStore(home) as store:
        edges = store.list_edges_for_id(claim.claim_id)
    assert any(
        edge.edge_type == "SUPPORTED_BY"
        and edge.dst_type == "report"
        and edge.dst_id == report["report_id"]
        for edge in edges
    )


def test_claim_context_links_report_and_edges(home: Path, hotspot_id: str):
    study = ResearchObjectService(home).create_study("context", actor="t")
    report = generate_hotspot_report(home, hotspot_id, actor="t")
    claim = HotspotService(home).create_claim_draft(
        hotspot_id,
        study_id=study.study_id,
        claim_type="observation",
        wording="context evidence",
        actor="t",
    )
    context = ResearchObjectService(home).claim_context(claim.claim_id)
    assert context["report"]["report_id"] == report["report_id"]
    assert context["report"]["sha256"] == report["sha256"]
    assert any(
        edge["edge_type"] == "SUPPORTED_BY"
        and edge["dst_type"] == "report"
        and edge["dst_id"] == report["report_id"]
        for edge in context["edges"]
    )
    assert context["ledger"]


def test_export_claim_evidence(home: Path, hotspot_id: str):
    study = ResearchObjectService(home).create_study("claim export", actor="t")
    report = generate_hotspot_report(home, hotspot_id, actor="t")
    claim = HotspotService(home).create_claim_draft(
        hotspot_id,
        study_id=study.study_id,
        claim_type="observation",
        wording="claim export evidence",
        evidence_level="E1",
        actor="t",
    )
    out = home / "claim-evidence.md"
    payload = export_claim_evidence(
        home, claim.claim_id, actor="t", out_path=out
    )
    assert payload["export_id"].startswith("claim-export-")
    assert len(payload["sha256"]) == 64
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    expected_sha = _sha256(text)
    assert payload["sha256"] == expected_sha
    assert "# Claim 证据导出" in text
    assert report["report_id"] in text
    assert report["sha256"] in text
    assert "SUPPORTED_BY" in text
    stored_path = Path(payload["path"])
    assert stored_path.is_file()
    assert stored_path.read_text(encoding="utf-8") == text
    items = list_claim_exports(home, claim.claim_id)
    assert [item["export_id"] for item in items] == [payload["export_id"]]
    assert items[0]["sha256"] == expected_sha
    export, path, latest_text = read_claim_export(home, claim.claim_id)
    assert export.export_id == payload["export_id"]
    assert export.sha256 == expected_sha
    assert path == stored_path
    assert latest_text == text
    assert _sha256(latest_text) == expected_sha


def test_claim_export_rejects_tampered_path(home: Path):
    objects = ResearchObjectService(home)
    study = objects.create_study("claim export tamper", actor="t")
    claim = objects.create_claim(
        study.study_id, "observation", "tampered export", "E0", {}, "t"
    )
    outside = home / "outside-claim.md"
    outside.write_text("secret", encoding="utf-8")
    with ResearchObjectStore(home) as store:
        store.add_claim_export(
            "claim-export-tampered",
            claim.claim_id,
            "0" * 64,
            str(outside),
            "t",
        )
    with pytest.raises(KeyError, match="outside"):
        read_claim_export(home, claim.claim_id, "claim-export-tampered")


def test_claim_export_belongs_to_claim(home: Path):
    objects = ResearchObjectService(home)
    study = objects.create_study("claim export ownership", actor="t")
    claim_a = objects.create_claim(
        study.study_id, "observation", "claim a", "E0", {}, "t"
    )
    claim_b = objects.create_claim(
        study.study_id, "observation", "claim b", "E0", {}, "t"
    )
    payload = export_claim_evidence(home, claim_b.claim_id, actor="t")
    with pytest.raises(KeyError, match="does not belong"):
        read_claim_export(home, claim_a.claim_id, payload["export_id"])


def test_claim_export_missing_returns_key_error(home: Path):
    objects = ResearchObjectService(home)
    study = objects.create_study("claim export missing", actor="t")
    claim = objects.create_claim(
        study.study_id, "observation", "no exports", "E0", {}, "t"
    )
    with pytest.raises(KeyError, match="no exports"):
        read_claim_export(home, claim.claim_id)
    with pytest.raises(KeyError, match="no such claim export"):
        read_claim_export(home, claim.claim_id, "claim-export-missing")
