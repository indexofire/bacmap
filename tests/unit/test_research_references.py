"""本地文献库与 Claim 引用锁定（v1.10.86）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bacmap.research.claim_export import export_claim_evidence
from bacmap.research.references import ReferenceService
from bacmap.research.service import ResearchObjectService


def _claim(home: Path):
    objects = ResearchObjectService(home)
    study = objects.create_study("reference claim", actor="t")
    claim = objects.create_claim(
        study.study_id, "observation", "NDM observed", "E0", {}, "t"
    )
    return objects, claim


def test_reference_dedup_search_and_claim_link(tmp_path: Path):
    service = ReferenceService(tmp_path)
    first = service.add_reference(
        title="NDM carbapenemase surveillance",
        doi="10.1000/example",
        pmid="123456",
        authors="Zhang et al.",
        journal="J Clin Microbiol",
        year=2025,
        actor="t",
    )
    duplicate = service.add_reference(
        title="Same DOI, different case",
        doi="10.1000/EXAMPLE",
        actor="t",
    )
    assert duplicate["reference_id"] == first["reference_id"]
    assert duplicate["deduplicated"] is True
    assert [item.reference_id for item in service.list_references("NDM")] == [
        first["reference_id"]
    ]

    objects, claim = _claim(tmp_path)
    link = service.link_to_claim(
        claim.claim_id, first["reference_id"], role="supporting", actor="t"
    )
    assert link.role == "supporting"
    refs = service.claim_references(claim.claim_id)
    assert [item["reference_id"] for item in refs] == [first["reference_id"]]
    assert refs[0]["role"] == "supporting"

    context = objects.claim_context(claim.claim_id)
    assert context["references"][0]["title"] == first["title"]
    payload = export_claim_evidence(tmp_path, claim.claim_id, actor="t")
    text = Path(payload["path"]).read_text(encoding="utf-8")
    assert "NDM carbapenemase surveillance" in text
    assert "## 5. 参考文献" in text
    assert "Zhang et al. NDM carbapenemase surveillance." in text


def test_citations_lock_after_approval(tmp_path: Path):
    service = ReferenceService(tmp_path)
    reference = service.add_reference(title="Locked reference", actor="t")
    objects, claim = _claim(tmp_path)
    service.link_to_claim(claim.claim_id, reference["reference_id"], actor="t")
    objects.review_claim(claim.claim_id, "approve", "approved", "t")

    with pytest.raises(ValueError, match="citations are locked"):
        service.link_to_claim(claim.claim_id, reference["reference_id"], actor="t")
    with pytest.raises(ValueError, match="citations are locked"):
        service.unlink_from_claim(claim.claim_id, reference["reference_id"], actor="t")


def test_reference_pmid_dedup_and_missing_identifier_behavior(tmp_path: Path):
    service = ReferenceService(tmp_path)
    first = service.add_reference(
        title="PMID only reference", pmid="7654321", actor="t"
    )
    duplicate = service.add_reference(
        title="Different title, same PMID", pmid=" 7654321 ", actor="t"
    )
    assert duplicate["reference_id"] == first["reference_id"]
    assert duplicate["deduplicated"] is True

    no_id_a = service.add_reference(title="No identifiers", actor="t")
    no_id_b = service.add_reference(title="No identifiers", actor="t")
    assert no_id_a["deduplicated"] is False
    assert no_id_b["deduplicated"] is False
    assert no_id_a["reference_id"] != no_id_b["reference_id"]


def test_claim_reference_link_validation_and_lookup_errors(tmp_path: Path):
    service = ReferenceService(tmp_path)
    objects, claim = _claim(tmp_path)
    reference = service.add_reference(
        title="Valid reference", doi="10.1000/valid-ref", actor="t"
    )

    with pytest.raises(ValueError, match="unknown reference role"):
        service.link_to_claim(
            claim.claim_id,
            reference["reference_id"],
            role="bogus",
            actor="t",
        )
    with pytest.raises(KeyError, match="no such claim"):
        service.link_to_claim(
            "claim-missing", reference["reference_id"], actor="t"
        )
    with pytest.raises(KeyError, match="no such reference"):
        service.link_to_claim(
            claim.claim_id, "reference-missing", actor="t"
        )
    with pytest.raises(KeyError, match="no such claim"):
        service.claim_references("claim-missing")
    with pytest.raises(KeyError, match="no such reference"):
        service.get_reference("reference-missing")
    assert objects.claim_context(claim.claim_id)["references"] == []


def test_unlink_is_idempotent_and_only_logs_when_removed(tmp_path: Path):
    service = ReferenceService(tmp_path)
    objects, claim = _claim(tmp_path)
    reference = service.add_reference(
        title="Unlink reference", doi="10.1000/unlink-ref", actor="t"
    )
    link = service.link_to_claim(
        claim.claim_id,
        reference["reference_id"],
        role="method",
        actor="t",
    )
    assert link.role == "method"
    context = objects.claim_context(claim.claim_id)
    assert [
        entry["event"]
        for entry in context["ledger"]
        if entry["event"] == "claim.reference_linked"
    ] == ["claim.reference_linked"]

    assert (
        service.unlink_from_claim(
            claim.claim_id, reference["reference_id"], actor="t"
        )
        is True
    )
    after_first = objects.claim_context(claim.claim_id)
    unlinked = [
        entry
        for entry in after_first["ledger"]
        if entry["event"] == "claim.reference_unlinked"
    ]
    assert len(unlinked) == 1
    assert after_first["references"] == []
    ledger_size = len(after_first["ledger"])

    assert (
        service.unlink_from_claim(
            claim.claim_id, reference["reference_id"], actor="t"
        )
        is False
    )
    after_second = objects.claim_context(claim.claim_id)
    assert len(after_second["ledger"]) == ledger_size
    assert [
        entry
        for entry in after_second["ledger"]
        if entry["event"] == "claim.reference_unlinked"
    ] == unlinked
