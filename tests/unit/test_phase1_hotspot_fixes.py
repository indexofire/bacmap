"""Phase 1 hotspot/watcher audit regression tests."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from bacmap.interfaces.web.hotspot_watch import HotspotWatcher
from bacmap.research.hotspot_mining import _enrichment, summarize_hotspot
from bacmap.research.hotspot_report import generate_hotspot_report
from bacmap.research.hotspots import (
    HotspotService,
    HotspotStore,
    QuerySubject,
    QueryValidationError,
    evaluate_dsl,
    load_subjects,
    preview_query,
    validate_dsl,
)
from bacmap.research.service import ResearchObjectService
from bacmap.store import runs
from bacmap.store.lab_results import LabResultService
from bacmap.store.migrations import migrate
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.spec import TASKS_MIGRATIONS


def _seed(
    home: Path,
    seed_research_home,
    *,
    strains: list[dict[str, Any]],
    metadata: dict[str, dict[str, Any]] | None = None,
    labs: list[dict[str, Any]] | None = None,
) -> Path:
    return seed_research_home(
        home, strains=strains, metadata=metadata, labs=labs
    )


def _insert_task(
    home: Path, task_id: str, task_type: str, params: dict[str, Any]
) -> None:
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step)"
            " VALUES (?,?,'succeeded',?,'t','now','now',?,?)",
            (task_id, task_type, json.dumps(params), task_id, task_type),
        )


def _append_state_event(
    home: Path, task_id: str, payload: dict[str, Any] | None = None
) -> int:
    return EventLog(home / "tasks.sqlite").append(
        EventType.TASK_STATE,
        task_id=task_id,
        payload=payload or {"state": "succeeded"},
    )


# ---------------------------------------------------------------------------
# P1: invalidated matches
# ---------------------------------------------------------------------------


def test_incremental_scan_invalidates_and_restores_without_duplicates(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            },
            {
                "strain_id": "S2",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-02",
                "specimen_id": "SP2",
                "isolate_id": "ISO2",
            },
        ],
        metadata={"S1": {"province": "广东"}},
    )
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("热点", actor="t")
    queryer = service.create_queryer(
        hotspot.hotspot_id,
        "广东",
        {"all": [{"field": "province", "op": "eq", "value": "广东"}]},
        actor="t",
    )
    assert queryer.match_count == 1
    assert service.mark_seen(hotspot.hotspot_id, user_id="alice") == 1

    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as metadata:
        metadata.upsert("S1", {"province": "湖南"})
    result = service.scan_subjects(["S1"], task_id="T1", actor="t")
    assert result["removed_matches"] == 1
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 0
    assert service.unread_counts(user_id="alice")["total"] == 0

    detail = service.get_hotspot(hotspot.hotspot_id)
    assert any(event["event_type"] == "queryer.unmatched" for event in detail["events"])
    with HotspotStore(tmp_path) as store:
        reads = store._conn.execute(
            "SELECT COUNT(*) FROM research_match_reads"
        ).fetchone()[0]
        assert reads == 0

    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as metadata:
        metadata.upsert("S1", {"province": "广东"})
    restored = service.scan_subjects(["S1"], task_id="T2", actor="t")
    assert restored["new_matches"] == 1
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1
    assert service.unread_counts(user_id="alice")["total"] == 1
    items = service.list_matches(hotspot.hotspot_id)["items"]
    assert len(items) == 1
    assert items[0]["subject_id"] == "S1"


def test_full_scan_invalidates_strain_when_amr_gene_removed_and_restored(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [{"gene": "blaNDM-1", "database": "card"}],
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            }
        ],
    )
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("NDM", actor="t")
    queryer = service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]},
        actor="t",
    )
    assert queryer.match_count == 1
    index = StrainGenotypeIndex(tmp_path / "gom.sqlite")
    index.upsert(
        strain_id="S1",
        species="Klebsiella pneumoniae",
        amr_genes=[],
        analysis_date="2026-01-01",
        specimen_id="SP1",
        isolate_id="ISO1",
    )
    result = service.scan_queryer(queryer.queryer_id, actor="t")
    assert result["removed_matches"] == 1
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 0

    index.upsert(
        strain_id="S1",
        species="Klebsiella pneumoniae",
        amr_genes=[{"gene": "blaNDM-1", "database": "card"}],
        analysis_date="2026-01-01",
        specimen_id="SP1",
        isolate_id="ISO1",
    )
    restored = service.scan_queryer(queryer.queryer_id, actor="t")
    assert restored["new_matches"] == 1
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1
    items = service.list_matches(hotspot.hotspot_id)["items"]
    assert [item["subject_id"] for item in items] == ["S1"]


# ---------------------------------------------------------------------------
# P1: paginated backfill / full scan
# ---------------------------------------------------------------------------


def test_full_scan_paginates_beyond_small_max_backfill(
    tmp_path: Path, seed_research_home, monkeypatch
):
    strains = [
        {
            "strain_id": f"S{i:02d}",
            "species": "Klebsiella pneumoniae",
            "analysis_date": f"2026-01-{i:02d}",
            "specimen_id": f"SP{i}",
            "isolate_id": f"ISO{i}",
        }
        for i in range(1, 7)
    ]
    _seed(tmp_path, seed_research_home, strains=strains)
    import bacmap.research.hotspots as hotspots_mod

    monkeypatch.setattr(hotspots_mod, "MAX_BACKFILL", 2)
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("分页", actor="t")
    queryer = service.create_queryer(
        hotspot.hotspot_id,
        "KPN",
        {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        actor="t",
    )
    assert queryer.match_count == 6
    result = service.scan_queryer(queryer.queryer_id, actor="t")
    assert result["scanned"] == 6
    assert result["matched"] == 6
    assert result["truncated"] is False
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 6

    # 条件变更（版本升级）同样分页覆盖全部命中。
    service.update_queryer(
        queryer.queryer_id,
        dsl={"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        actor="t",
    )
    with HotspotStore(tmp_path) as store:
        assert store.get_queryer(queryer.queryer_id).match_count == 6


# ---------------------------------------------------------------------------
# P1: no 500-row truncation for promote/claim/report/mining
# ---------------------------------------------------------------------------


def _add_bulk_matches(
    home: Path, count: int = 520
) -> tuple[str, str, list[str]]:
    service = HotspotService(home)
    hotspot = service.create_hotspot("bulk", actor="t")
    queryer = service.create_queryer(
        hotspot.hotspot_id,
        "q",
        {"all": [{"field": "species", "op": "eq", "value": "X"}]},
        actor="t",
        backfill=False,
    )
    rows = [
        {
            "match_id": f"match-bulk-{i:04d}",
            "hotspot_id": hotspot.hotspot_id,
            "queryer_id": queryer.queryer_id,
            "queryer_version": queryer.dsl_version,
            "subject_type": "strain",
            "subject_id": f"S-bulk-{i:04d}",
            "isolate_id": f"ISO-bulk-{i:04d}",
            "run_id": "",
            "evidence": {"summary": {"strain_id": f"S-bulk-{i:04d}"}},
        }
        for i in range(count)
    ]
    with HotspotStore(home) as store:
        assert store.add_matches(rows) == count
    return hotspot.hotspot_id, queryer.queryer_id, [row["match_id"] for row in rows]


def test_store_iteration_and_promote_claim_snapshot_over_500(
    tmp_path: Path, seed_research_home
):
    _seed(tmp_path, seed_research_home, strains=[])
    hotspot_id, queryer_id, match_ids = _add_bulk_matches(tmp_path, 520)
    with HotspotStore(tmp_path) as store:
        page, total = store.list_matches(hotspot_id, limit=5000)
        assert total == 520
        assert len(page) == 500
        all_items = list(store.iter_matches(hotspot_id))
        assert len(all_items) == 520
        assert {item.match_id for item in all_items} == set(match_ids)

    service = HotspotService(tmp_path)
    report = generate_hotspot_report(
        tmp_path, hotspot_id, background="all", min_matches=1, actor="t"
    )
    assert report["summary"]["n_matches"] == 520
    assert report["summary"]["match_ids"] == report["summary"]["snapshot"]["match_ids"]
    assert len(report["summary"]["match_ids"]) == 520

    study = ResearchObjectService(tmp_path).create_study("bulk claim", actor="t")
    claim = service.create_claim_draft(
        hotspot_id,
        study_id=study.study_id,
        claim_type="observation",
        wording="bulk evidence",
        report_id=report["report_id"],
        actor="t",
    )
    assert claim.evidence["match_ids"] == report["summary"]["match_ids"]
    assert claim.evidence["match_total"] == 520
    assert claim.evidence["queryer_ids"] == [queryer_id]

    promoted = service.promote(hotspot_id, create_plan=False, actor="t")
    assert promoted["members"] == 520
    assert set(promoted["cohort"]["rules"]["match_ids"]) == set(match_ids)
    assert len(promoted["cohort"]["rules"]["match_ids"]) == 520

    subset = [match_ids[0], match_ids[-1]]
    subset_promoted = service.promote(
        hotspot_id, match_ids=subset, create_plan=False, actor="t"
    )
    assert subset_promoted["members"] == 2
    assert subset_promoted["cohort"]["rules"]["match_ids"] == subset
    assert {m["isolate_id"] for m in subset_promoted["cohort"]["members"]} == {
        "ISO-bulk-0000",
        "ISO-bulk-0519",
    }

    with pytest.raises(QueryValidationError, match="unknown match_ids"):
        service.promote(
            hotspot_id, match_ids=["missing"], create_plan=False, actor="t"
        )
    service.dismiss_match(match_ids[0], user_id="t")
    with pytest.raises(QueryValidationError, match="dismissed"):
        service.promote(
            hotspot_id, match_ids=[match_ids[0]], create_plan=False, actor="t"
        )


def test_subset_promote_scopes_mining_and_plan_to_subset(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [{"gene": "geneA", "database": "card"}],
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            },
            {
                "strain_id": "S2",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [{"gene": "geneB", "database": "card"}],
                "analysis_date": "2026-01-02",
                "specimen_id": "SP2",
                "isolate_id": "ISO2",
            },
            {
                "strain_id": "S3",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [{"gene": "geneC", "database": "card"}],
                "analysis_date": "2026-01-03",
                "specimen_id": "SP3",
                "isolate_id": "ISO3",
            },
        ],
        labs=[
            {
                "strain_id": "S1",
                "category": "antimicrobial",
                "test_name": "meropenem",
                "result": "R",
                "interpretation": "R",
            },
            {
                "strain_id": "S2",
                "category": "antimicrobial",
                "test_name": "meropenem",
                "result": "S",
                "interpretation": "S",
            },
            {
                "strain_id": "S3",
                "category": "antimicrobial",
                "test_name": "meropenem",
                "result": "S",
                "interpretation": "S",
            },
        ],
    )
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("subset", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "KPN",
        {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        actor="t",
    )
    matches = service.list_matches(hotspot.hotspot_id)["items"]
    by_subject = {item["subject_id"]: item["match_id"] for item in matches}
    subset_ids = [by_subject["S1"], by_subject["S2"]]
    promoted = service.promote(
        hotspot.hotspot_id, match_ids=subset_ids, actor="t"
    )
    plan = promoted["plan"]
    assert plan is not None
    assert plan["spec"]["source"]["match_ids"] == subset_ids
    exposures = {item["name"] for item in plan["spec"]["exposures"]}
    assert "geneC" not in exposures
    assert exposures <= {"geneA", "geneB"}
    assert plan["spec"]["outcomes"] == [{"test_name": "meropenem"}]


# ---------------------------------------------------------------------------
# P1: lab DSL semantics and latest row ordering
# ---------------------------------------------------------------------------


def _lab_subject(*, labs: list[dict[str, str]]) -> QuerySubject:
    return QuerySubject(strain_id="X", labs=labs)


def test_lab_dsl_row_scope_negation_and_empty_labs():
    mero_s_cipro_r = _lab_subject(
        labs=[
            {
                "category": "antimicrobial",
                "test_name": "meropenem",
                "result": "S",
                "interpretation": "S",
            },
            {
                "category": "antimicrobial",
                "test_name": "ciprofloxacin",
                "result": "R",
                "interpretation": "R",
            },
        ]
    )
    mero_r = _lab_subject(
        labs=[
            {
                "category": "antimicrobial",
                "test_name": "meropenem",
                "result": "R",
                "interpretation": "R",
            }
        ]
    )
    mero_s_only = _lab_subject(
        labs=[
            {
                "category": "antimicrobial",
                "test_name": "meropenem",
                "result": "S",
                "interpretation": "S",
            }
        ]
    )
    no_labs = _lab_subject(labs=[])

    cross_row = validate_dsl(
        {
            "all": [
                {"field": "lab_test_name", "op": "eq", "value": "meropenem"}
            ],
            "any": [
                {"field": "lab_interpretation", "op": "eq", "value": "R"},
                {"field": "lab_interpretation", "op": "eq", "value": "I"},
            ],
        }
    )
    assert evaluate_dsl(mero_s_cipro_r, cross_row) is False
    assert evaluate_dsl(mero_r, cross_row) is True

    same_row = validate_dsl(
        {
            "all": [
                {"field": "lab_test_name", "op": "eq", "value": "meropenem"},
                {"field": "lab_interpretation", "op": "eq", "value": "R"},
            ]
        }
    )
    assert evaluate_dsl(mero_s_cipro_r, same_row) is False
    assert evaluate_dsl(mero_r, same_row) is True

    ne_r = validate_dsl(
        {"all": [{"field": "lab_interpretation", "op": "ne", "value": "R"}]}
    )
    assert evaluate_dsl(mero_s_cipro_r, ne_r) is False
    assert evaluate_dsl(mero_s_only, ne_r) is True
    assert evaluate_dsl(no_labs, ne_r) is True

    not_in_r = validate_dsl(
        {
            "all": [
                {
                    "field": "lab_interpretation",
                    "op": "not_in",
                    "value": ["R"],
                }
            ]
        }
    )
    assert evaluate_dsl(mero_s_cipro_r, not_in_r) is False
    assert evaluate_dsl(mero_s_only, not_in_r) is True
    assert evaluate_dsl(no_labs, not_in_r) is True

    exists_false = validate_dsl(
        {
            "all": [
                {"field": "lab_interpretation", "op": "exists", "value": False}
            ]
        }
    )
    assert evaluate_dsl(no_labs, exists_false) is True
    assert evaluate_dsl(mero_r, exists_false) is False


def test_latest_lab_ordering_matches_stats_precedence(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            }
        ],
    )
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as labs:
        older = labs.add(
            "S1", "antimicrobial", "meropenem", "R", interpretation="R"
        )
        newer = labs.add(
            "S1", "antimicrobial", "meropenem", "S", interpretation="S"
        )
    with sqlite3.connect(tmp_path / "data" / "bacmap.sqlite") as conn:
        conn.execute(
            "UPDATE lab_results SET created_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
            (older.id,),
        )
        conn.execute(
            "UPDATE lab_results SET created_at = '2026-02-01T00:00:00+00:00' WHERE id = ?",
            (newer.id,),
        )
    subjects = load_subjects(tmp_path)
    assert len(subjects) == 1
    assert [row["interpretation"] for row in subjects[0].labs] == ["S"]
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("latest lab", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "KPN",
        {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        actor="t",
    )
    summary = summarize_hotspot(tmp_path, hotspot.hotspot_id, min_matches=1)
    assert summary["lab_tests"][0] == {
        "test_name": "meropenem",
        "resistant": 0,
        "susceptible": 1,
        "intermediate": 0,
        "total": 1,
    }


# ---------------------------------------------------------------------------
# P2: conservative SQL prefilter
# ---------------------------------------------------------------------------


def test_prefilter_is_conservative_superset_for_whitespace_case_unicode_and_json(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": " Klebsiella pneumoniae ",
                "amr_genes": [
                    {"gene": "blaNDM-1", "database": "card"},
                    {"gene": '携"质粒A', "database": "card"},
                ],
                "plasmid_types": ["IncX3", '携"质粒'],
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            },
            {
                "strain_id": "S2",
                "species": "Klebsiella \u212a",
                "amr_genes": [{"gene": "基因X", "database": "card"}],
                "analysis_date": "2026-01-02",
                "specimen_id": "SP2",
                "isolate_id": "ISO2",
            },
            {
                "strain_id": "S3",
                "species": "Escherichia coli",
                "plasmid_types": ["IncF"],
                "analysis_date": "2026-01-03",
                "specimen_id": "SP3",
                "isolate_id": "ISO3",
            },
        ],
        metadata={
            "S1": {"province": " Guangdong "},
            "S2": {"province": "guangdong"},
        },
    )
    dsls = [
        {
            "all": [
                {
                    "field": "species",
                    "op": "eq",
                    "value": " klebsiella pneumoniae ",
                }
            ]
        },
        {
            "all": [
                {"field": "species", "op": "contains", "value": "PNEUMONIAE"}
            ]
        },
        {
            "all": [
                {"field": "species", "op": "contains", "value": "klebsiella k"}
            ]
        },
        {
            "all": [{"field": "province", "op": "eq", "value": "guangdong"}]
        },
        {
            "all": [
                {
                    "field": "province",
                    "op": "in",
                    "value": ["GUANGDONG"],
                }
            ]
        },
        {
            "all": [
                {
                    "field": "plasmid",
                    "op": "contains_any",
                    "value": ["incx3"],
                }
            ]
        },
        {
            "all": [
                {
                    "field": "plasmid",
                    "op": "contains_any",
                    "value": ['携"质粒'],
                }
            ]
        },
        {
            "all": [
                {
                    "field": "amr_gene",
                    "op": "contains_any",
                    "value": ["基因"],
                }
            ]
        },
        {
            "all": [
                {
                    "field": "amr_gene",
                    "op": "contains_all",
                    "value": ["blaNDM", "NDM-1"],
                }
            ]
        },
    ]
    all_subjects = load_subjects(tmp_path)
    counts: list[int] = []
    for dsl in dsls:
        parsed = validate_dsl(dsl)
        expected = sum(
            1 for subject in all_subjects if evaluate_dsl(subject, parsed)
        )
        preview = preview_query(tmp_path, dsl)
        assert preview["count"] == expected
        counts.append(preview["count"])
    assert counts == [1, 1, 1, 2, 2, 1, 1, 1, 1]


# ---------------------------------------------------------------------------
# P2: concurrency/dedup
# ---------------------------------------------------------------------------


def test_concurrent_add_matches_with_different_run_ids_keeps_single_row(
    tmp_path: Path, seed_research_home
):
    _seed(tmp_path, seed_research_home, strains=[])
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("concurrent", actor="t")
    queryer = service.create_queryer(
        hotspot.hotspot_id,
        "q",
        {"all": [{"field": "species", "op": "eq", "value": "X"}]},
        actor="t",
        backfill=False,
    )
    barrier = threading.Barrier(2)
    results: list[int] = []
    errors: list[BaseException] = []

    def _worker(run_id: str, match_id: str) -> None:
        try:
            barrier.wait(timeout=5)
            with HotspotStore(tmp_path) as store:
                inserted = store.add_matches(
                    [
                        {
                            "match_id": match_id,
                            "hotspot_id": hotspot.hotspot_id,
                            "queryer_id": queryer.queryer_id,
                            "queryer_version": queryer.dsl_version,
                            "subject_type": "strain",
                            "subject_id": "S1",
                            "run_id": run_id,
                            "evidence": {},
                        }
                    ]
                )
                results.append(inserted)
        except BaseException as exc:  # pragma: no cover - failure surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=("R1", "match-r1")),
        threading.Thread(target=_worker, args=("R2", "match-r2")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert sum(results) == 1
    with HotspotStore(tmp_path) as store:
        _items, total = store.list_matches(hotspot.hotspot_id)
        assert total == 1
    assert service.unread_counts()["total"] == 1


# ---------------------------------------------------------------------------
# P2: report/claim snapshot
# ---------------------------------------------------------------------------


def test_claim_draft_uses_report_snapshot_not_live_matches_or_queryers(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [{"gene": "blaNDM-1", "database": "card"}],
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            },
            {
                "strain_id": "S2",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [{"gene": "mcr-1", "database": "card"}],
                "analysis_date": "2026-01-02",
                "specimen_id": "SP2",
                "isolate_id": "ISO2",
            },
        ],
    )
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("snapshot", actor="t")
    queryer = service.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]},
        actor="t",
    )
    assert queryer.match_count == 1
    report = generate_hotspot_report(
        tmp_path, hotspot.hotspot_id, min_matches=1, actor="t"
    )
    snapshot_ids = report["summary"]["match_ids"]
    assert len(snapshot_ids) == 1

    index = StrainGenotypeIndex(tmp_path / "gom.sqlite")
    index.upsert(
        strain_id="S3",
        species="Klebsiella pneumoniae",
        amr_genes=[{"gene": "blaNDM-3", "database": "card"}],
        analysis_date="2026-01-03",
        specimen_id="SP3",
        isolate_id="ISO3",
    )
    service.scan_subjects(["S3"], actor="t")
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 2
    service.delete_queryer(queryer.queryer_id, actor="t")

    study = ResearchObjectService(tmp_path).create_study("claim snapshot", actor="t")
    claim = service.create_claim_draft(
        hotspot.hotspot_id,
        study_id=study.study_id,
        claim_type="observation",
        wording="snapshot evidence",
        report_id=report["report_id"],
        actor="t",
    )
    assert claim.evidence["match_ids"] == snapshot_ids
    assert claim.evidence["queryer_ids"] == [queryer.queryer_id]
    assert claim.evidence["mining"]["n_matches"] == 1
    assert claim.evidence["match_total"] == 1


# ---------------------------------------------------------------------------
# P2: lift raw counts, dates, gene dedup
# ---------------------------------------------------------------------------


def test_lift_uses_raw_counts_and_nonzero_small_background():
    matches = [
        QuerySubject(
            strain_id=f"M{i}",
            amr_genes=["rare"] if i < 2 else [],
        )
        for i in range(100)
    ]
    background_300 = [
        QuerySubject(
            strain_id=f"B{i}",
            amr_genes=["rare"] if i == 0 else [],
        )
        for i in range(300)
    ]
    enrichment, _warnings = _enrichment(
        matches, background_300, min_matches=1
    )
    rare = next(row for row in enrichment if row["gene"] == "rare")
    assert rare["lift"] == pytest.approx(6.0)

    background_3000 = [
        QuerySubject(
            strain_id=f"B{i}",
            amr_genes=["rare"] if i == 0 else [],
        )
        for i in range(3000)
    ]
    enrichment_3000, _warnings = _enrichment(
        matches, background_3000, min_matches=1
    )
    rare_3000 = next(row for row in enrichment_3000 if row["gene"] == "rare")
    assert rare_3000["lift"] == pytest.approx(60.0)
    assert rare_3000["background_pct"] > 0


def test_date_partial_precision_comparisons_and_invalid_formats(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S-Y",
                "species": "KPN",
                "analysis_date": "2026-01-01",
                "specimen_id": "SPY",
                "isolate_id": "ISOY",
            },
            {
                "strain_id": "S-M",
                "species": "KPN",
                "analysis_date": "2026-01-02",
                "specimen_id": "SPM",
                "isolate_id": "ISOM",
            },
            {
                "strain_id": "S-D",
                "species": "KPN",
                "analysis_date": "2026-01-03",
                "specimen_id": "SPD",
                "isolate_id": "ISOD",
            },
            {
                "strain_id": "S-BAD",
                "species": "KPN",
                "analysis_date": "2026-01-04",
                "specimen_id": "SPB",
                "isolate_id": "ISOB",
            },
        ],
        metadata={
            "S-Y": {"collection_date": "2026"},
            "S-M": {"collection_date": "2026-01"},
            "S-D": {"collection_date": "2026-01-05"},
            "S-BAD": {"collection_date": "05/01/2026"},
        },
    )

    def _ids(dsl: dict[str, Any]) -> set[str]:
        return {
            item["strain_id"] for item in preview_query(tmp_path, dsl)["items"]
        }

    assert _ids(
        {
            "all": [
                {"field": "collection_date", "op": "eq", "value": "2026"}
            ]
        }
    ) == {"S-Y", "S-M", "S-D"}
    assert _ids(
        {
            "all": [
                {"field": "collection_date", "op": "eq", "value": "2026-01"}
            ]
        }
    ) == {"S-M", "S-D"}
    assert _ids(
        {
            "all": [
                {
                    "field": "collection_date",
                    "op": "eq",
                    "value": "2026-01-05",
                }
            ]
        }
    ) == {"S-D"}
    assert _ids(
        {
            "all": [
                {
                    "field": "collection_date",
                    "op": "gte",
                    "value": "2026-01-01",
                }
            ]
        }
    ) == {"S-Y", "S-M", "S-D"}
    assert _ids(
        {
            "all": [
                {
                    "field": "collection_date",
                    "op": "ne",
                    "value": "2026-01-05",
                }
            ]
        }
    ) == {"S-Y", "S-M"}
    # 非法格式被拒绝（不匹配自身/neq 也不因不可解析而误为 True）。
    assert _ids(
        {
            "all": [
                {
                    "field": "collection_date",
                    "op": "eq",
                    "value": "05/01/2026",
                }
            ]
        }
    ) == set()


def test_gene_dedup_in_distribution_and_enrichment(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [
                    {"gene": "blaKPC-2", "database": "card"},
                    {"gene": "blaKPC-2", "database": "ncbi"},
                ],
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            },
            {
                "strain_id": "S2",
                "species": "Klebsiella pneumoniae",
                "amr_genes": [{"gene": "mcr-1", "database": "card"}],
                "analysis_date": "2026-01-02",
                "specimen_id": "SP2",
                "isolate_id": "ISO2",
            },
        ],
    )
    subjects = load_subjects(tmp_path)
    assert next(s for s in subjects if s.strain_id == "S1").amr_genes == ["blaKPC-2"]
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("dedup", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "KPC",
        {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaKPC"]}]},
        actor="t",
    )
    result = summarize_hotspot(tmp_path, hotspot.hotspot_id, min_matches=1)
    distribution = {row["name"]: row for row in result["genes"]["distribution"]}
    assert distribution["blaKPC-2"]["count"] == 1
    assert distribution["blaKPC-2"]["pct"] == 100.0
    enrichment = {row["gene"]: row for row in result["genes"]["enrichment"]}
    assert enrichment["blaKPC-2"]["in_matches"] == 1


# ---------------------------------------------------------------------------
# P2: watcher robustness and record affected subjects
# ---------------------------------------------------------------------------


def test_watcher_initial_cursor_replays_events_and_explicit_payload(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            }
        ],
    )
    _insert_task(tmp_path, "T-init", "record", {"kind": "metadata", "strain_id": "S1"})
    event_seq = _append_state_event(
        tmp_path,
        "T-init",
        {"state": "succeeded", "affected_strain_ids": ["S1"]},
    )
    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as metadata:
        metadata.upsert("S1", {"province": "浙江"})
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("浙江", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "q",
        {"all": [{"field": "province", "op": "eq", "value": "浙江"}]},
        actor="t",
    )
    watcher = HotspotWatcher(tmp_path)
    assert watcher._initial_cursor() == 0
    assert watcher.scan_once(watcher._initial_cursor()) == event_seq
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1


def test_watcher_lab_result_update_and_delete_reconcile_matches(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            }
        ],
    )
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as labs:
        lab = labs.add(
            "S1", "antimicrobial", "meropenem", "R", interpretation="R"
        )
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("lab", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "mero-R",
        {
            "all": [
                {"field": "lab_test_name", "op": "eq", "value": "meropenem"},
                {"field": "lab_interpretation", "op": "eq", "value": "R"},
            ]
        },
        actor="t",
    )
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1
    _insert_task(
        tmp_path,
        "T-update",
        "record",
        {"kind": "lab_result_update", "result_id": lab.id},
    )
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as labs:
        labs.update(lab.id, interpretation="S", result="S")
    seq = _append_state_event(tmp_path, "T-update")
    watcher = HotspotWatcher(tmp_path)
    cursor = watcher.scan_once(0)
    assert cursor == seq
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 0

    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as labs:
        labs.update(lab.id, interpretation="R", result="R")
    _insert_task(
        tmp_path,
        "T-restore",
        "record",
        {"kind": "lab_result_update", "result_id": lab.id},
    )
    seq2 = _append_state_event(tmp_path, "T-restore")
    cursor = watcher.scan_once(cursor)
    assert cursor == seq2
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1

    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as labs:
        assert labs.delete(lab.id) is True
    _insert_task(
        tmp_path,
        "T-delete",
        "record",
        {"kind": "lab_result_delete", "result_id": lab.id},
    )
    _append_state_event(tmp_path, "T-delete")
    watcher.scan_once(cursor)
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 0


def test_watcher_specimen_assign_reevaluates_old_and_new_specimen(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            },
            {
                "strain_id": "S2",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-02",
                "specimen_id": "SP2",
                "isolate_id": "ISO2",
            },
        ],
        labs=[
            {
                "strain_id": "SP1",
                "category": "antimicrobial",
                "test_name": "old_lab",
                "result": "R",
                "interpretation": "R",
                "subject_type": "specimen",
                "subject_id": "SP1",
            },
            {
                "strain_id": "SP2",
                "category": "antimicrobial",
                "test_name": "new_lab",
                "result": "R",
                "interpretation": "R",
                "subject_type": "specimen",
                "subject_id": "SP2",
            },
        ],
    )
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("assign", actor="t")
    old_q = service.create_queryer(
        hotspot.hotspot_id,
        "old",
        {"all": [{"field": "lab_test_name", "op": "eq", "value": "old_lab"}]},
        actor="t",
    )
    new_q = service.create_queryer(
        hotspot.hotspot_id,
        "new",
        {"all": [{"field": "lab_test_name", "op": "eq", "value": "new_lab"}]},
        actor="t",
    )
    assert old_q.match_count == 1
    assert new_q.match_count == 1

    index = StrainGenotypeIndex(tmp_path / "gom.sqlite")
    index.set_identity(isolate_id="ISO1", specimen_id="SP2")
    _insert_task(
        tmp_path,
        "T-assign",
        "record",
        {
            "kind": "specimen_assign",
            "specimen_id": "SP2",
            "isolates": ["ISO1"],
            "datasets": [],
        },
    )
    _append_state_event(tmp_path, "T-assign")
    HotspotWatcher(tmp_path).scan_once(0)
    with HotspotStore(tmp_path) as store:
        assert store.get_queryer(old_q.queryer_id).match_count == 0
        assert store.get_queryer(new_q.queryer_id).match_count == 2


def test_watcher_transient_error_does_not_advance_cursor(
    tmp_path: Path, seed_research_home, monkeypatch
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            }
        ],
    )
    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as metadata:
        metadata.upsert("S1", {"province": "浙江"})
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("transient", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "q",
        {"all": [{"field": "province", "op": "eq", "value": "浙江"}]},
        actor="t",
    )
    _insert_task(tmp_path, "T-transient", "record", {"kind": "metadata", "strain_id": "S1"})
    seq = _append_state_event(tmp_path, "T-transient")
    watcher = HotspotWatcher(tmp_path)
    original = watcher._task_row
    calls = {"n": 0}

    def flaky(task_id: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(task_id)

    monkeypatch.setattr(watcher, "_task_row", flaky)
    assert watcher.scan_once(0) == 0
    assert watcher.warnings[-1]["transient"] is True
    assert watcher.scan_once(0) == seq
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1


def test_watcher_dead_letters_bad_event_and_processes_following_event(
    tmp_path: Path, seed_research_home
):
    _seed(
        tmp_path,
        seed_research_home,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            }
        ],
    )
    migrate(tmp_path / "runs.sqlite", runs.RUNS_MIGRATIONS)
    with sqlite3.connect(tmp_path / "runs.sqlite") as conn:
        conn.execute(
            "INSERT INTO analysis_runs (run_id, task_id, strain_ids, workflow, started_at)"
            " VALUES ('R-bad','T-bad','not-json','wf','2026-01-01T00:00:00+00:00')"
        )
    _insert_task(tmp_path, "T-bad", "analyze", {"samples": ["S1"]})
    _insert_task(tmp_path, "T-good", "record", {"kind": "metadata", "strain_id": "S1"})
    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as metadata:
        metadata.upsert("S1", {"province": "浙江"})
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("poison", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "q",
        {"all": [{"field": "province", "op": "eq", "value": "浙江"}]},
        actor="t",
    )
    _append_state_event(tmp_path, "T-bad")
    good_seq = _append_state_event(tmp_path, "T-good")
    watcher = HotspotWatcher(tmp_path)
    cursor = watcher.scan_once(0)
    assert cursor == good_seq
    assert any(
        warning["task_id"] == "T-bad" and warning["transient"] is False
        for warning in watcher.warnings
    )
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1
    with HotspotStore(tmp_path) as store:
        assert "T-bad" in store.get_state("task_event_dead_letter")
