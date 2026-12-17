"""从通用关联会话创建 Claim 草案（v1.10.82）。"""

from __future__ import annotations

from bacmap.research.service import ResearchObjectService, ResearchService


def test_claim_from_generic_session(association_session_home):
    home = association_session_home.home
    study_id = association_session_home.study_id
    session_id = association_session_home.session_id
    ResearchService(home).review_session(session_id, actor="t")
    claim = ResearchObjectService(home).claim_from_session(
        session_id,
        "blaNDM-1 is associated with meropenem resistance",
        "E2",
        "t",
    )
    assert claim.study_id == study_id
    assert claim.claim_type.value == "association"
    assert claim.status.value == "proposed"
    assert claim.evidence["session_id"] == session_id
    assert claim.evidence["analysis_type"] == "association"
    assert claim.evidence["result"]["rows"]
    assert claim.evidence["run_ids"] == []
    context = ResearchObjectService(home).claim_context(claim.claim_id)
    assert context["session"]["session"]["session_id"] == session_id
    assert context["session"]["result"]["rows"]
