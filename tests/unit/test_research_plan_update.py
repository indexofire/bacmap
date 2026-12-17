"""分析计划草案编辑：只有 draft 可改，冻结后不可变（v1.10.80）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bacmap.research.models import ResearchError
from bacmap.research.service import ResearchObjectService


def _plan(tmp_path: Path):
    service = ResearchObjectService(tmp_path)
    study = service.create_study("plan update", actor="t")
    cohort = service.create_cohort(
        study.study_id,
        [{"isolate_id": "I1"}],
        name="cohort",
        actor="t",
    )
    service.freeze_cohort(cohort.cohort_id, "t")
    plan = service.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"exposures": ["blaKPC"], "outcomes": ["meropenem"]},
        "t",
    )
    return service, plan


def test_update_draft_plan_spec_and_hash(tmp_path: Path):
    service, plan = _plan(tmp_path)
    updated = service.update_plan(
        plan.plan_id,
        {"exposures": ["blaNDM"], "outcomes": ["meropenem", "ciprofloxacin"]},
        actor="t",
    )
    assert updated.status.value == "draft"
    assert updated.spec["exposures"] == ["blaNDM"]
    assert updated.spec["outcomes"] == ["meropenem", "ciprofloxacin"]
    assert updated.plan_hash != plan.plan_hash


def test_frozen_plan_cannot_be_edited(tmp_path: Path):
    service, plan = _plan(tmp_path)
    service.freeze_plan(plan.plan_id, "t")
    with pytest.raises(ResearchError, match="only draft plans"):
        service.update_plan(plan.plan_id, {"exposures": ["x"]}, actor="t")
