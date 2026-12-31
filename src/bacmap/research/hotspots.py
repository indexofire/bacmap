"""研究热点与查询器（v1.10.75，P1-P3）。

一个热点是一个持续关注的研究问题；热点下挂 1..N 个查询器。查询器只接受
**受控 DSL**（字段白名单 + 操作符白名单），由本模块的确定性求值器执行——
AI 只负责把自然语言翻译成 DSL，不执行 SQL、不运行任意代码。

增量语义：查询器创建时对历史数据做一次 backfill；此后 analyze/reanalyze/record
任务成功时，后台 watcher 只对本次涉及的菌株重新求值，命中去重后追加到
``research_query_matches``，并更新热点的未读计数。

子模块划分（保持同包 ``bacmap.research``，本模块保留服务编排与兼容 re-export）：
- ``_hotspot_dsl``：受控查询 DSL、字段白名单、日期解析与确定性求值器（零 SQLite）；
- ``_hotspot_subjects``：只读索引预筛、元数据/化验分批加载与求值对象拼装；
- ``_hotspot_store``：热点/查询器/命中/事件/报告持久化模型与 ``HotspotStore``。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bacmap.research._hotspot_dsl import (
    _DATE_OPS,
    _DATE_PATTERNS,
    _INDEX_COLUMNS,
    _LAB_FIELD_TO_COLUMN,
    _LIST_OPS,
    _NUMBER_OPS,
    _TEXT_OPS,
    FIELD_REGISTRY,
    MAX_CONDITIONS,
    MAX_PREVIEW,
    MAX_VALUE_LENGTH,
    MAX_VALUES,
    FieldSpec,
    HotspotStatus,
    ParsedDate,
    QueryCondition,
    QueryDSL,
    QueryOp,
    QuerySubject,
    QueryValidationError,
    _date_key,
    _is_negating_lab_condition,
    _lab_condition,
    _lab_negative_holds,
    _lab_positive_match,
    _list_match,
    _number,
    _positive_lab_condition,
    _scalar_compare,
    _scalar_eq,
    _scalar_match,
    _text,
    _validate_condition,
    evaluate_condition,
    evaluate_dsl,
    field_catalog,
    parse_date,
    period_key,
    validate_dsl,
)
from bacmap.research._hotspot_store import (
    _UNREAD_COUNT_SQL,
    Hotspot,
    HotspotEvent,
    HotspotMatch,
    HotspotReport,
    HotspotStore,
    Queryer,
    _now,
    _row_to_hotspot,
    _row_to_match,
    _row_to_queryer,
    _row_to_report,
)
from bacmap.research._hotspot_subjects import (
    _build_index_clauses,
    _chunks,
    _identity_ids,
    _is_missing_table_error,
    _lab_target_strains,
    _list_prefilter,
    _load_lab_chunk,
    _load_strain_metadata_chunk,
    _non_ascii_fallback,
    _prefilter,
    _read_index_rows,
    _read_metadata,
    _safe_ascii_needle,
    _subjects_from_rows,
)
from bacmap.research._hotspot_subjects import (
    _load_subject_page as _load_subject_page_impl,
)
from bacmap.research._hotspot_subjects import (
    load_subjects as _load_subjects_impl,
)
from bacmap.research._hotspot_subjects import (
    preview_query as _preview_query_impl,
)

if TYPE_CHECKING:
    from bacmap.research.models import Claim

MAX_BACKFILL = 5000

__all__ = [
    "FIELD_REGISTRY",
    "MAX_BACKFILL",
    "MAX_CONDITIONS",
    "MAX_PREVIEW",
    "MAX_VALUES",
    "MAX_VALUE_LENGTH",
    "_DATE_OPS",
    "_DATE_PATTERNS",
    "_INDEX_COLUMNS",
    "_LAB_FIELD_TO_COLUMN",
    "_LIST_OPS",
    "_NUMBER_OPS",
    "_TEXT_OPS",
    "_UNREAD_COUNT_SQL",
    "FieldSpec",
    "Hotspot",
    "HotspotEvent",
    "HotspotMatch",
    "HotspotReport",
    "HotspotService",
    "HotspotStatus",
    "HotspotStore",
    "ParsedDate",
    "QueryCondition",
    "QueryDSL",
    "QueryOp",
    "QuerySubject",
    "QueryValidationError",
    "Queryer",
    "_build_index_clauses",
    "_chunks",
    "_date_key",
    "_identity_ids",
    "_is_missing_table_error",
    "_is_negating_lab_condition",
    "_lab_condition",
    "_lab_negative_holds",
    "_lab_positive_match",
    "_lab_target_strains",
    "_list_match",
    "_list_prefilter",
    "_load_lab_chunk",
    "_load_strain_metadata_chunk",
    "_load_subject_page",
    "_non_ascii_fallback",
    "_now",
    "_number",
    "_positive_lab_condition",
    "_prefilter",
    "_read_index_rows",
    "_read_metadata",
    "_row_to_hotspot",
    "_row_to_match",
    "_row_to_queryer",
    "_row_to_report",
    "_safe_ascii_needle",
    "_scalar_compare",
    "_scalar_eq",
    "_scalar_match",
    "_subjects_from_rows",
    "_text",
    "_validate_condition",
    "evaluate_condition",
    "evaluate_dsl",
    "field_catalog",
    "load_subjects",
    "parse_date",
    "period_key",
    "preview_query",
    "validate_dsl",
]


def load_subjects(
    home: Path | str,
    *,
    dsl: QueryDSL | None = None,
    strain_ids: list[str] | None = None,
    limit: int | None = None,
    include_metadata: bool = True,
) -> list[QuerySubject]:
    return _load_subjects_impl(
        home,
        dsl=dsl,
        strain_ids=strain_ids,
        limit=limit,
        include_metadata=include_metadata,
        read_metadata_fn=_read_metadata,
        identity_ids_fn=_identity_ids,
    )


def _load_subject_page(
    home: Path,
    dsl: QueryDSL,
    *,
    after_strain_id: str | None,
    limit: int,
) -> list[QuerySubject]:
    return _load_subject_page_impl(
        home,
        dsl,
        after_strain_id=after_strain_id,
        limit=limit,
        read_metadata_fn=_read_metadata,
        identity_ids_fn=_identity_ids,
    )


def preview_query(
    home: Path | str, dsl: QueryDSL | dict[str, Any], *, limit: int = MAX_PREVIEW
) -> dict[str, Any]:
    return _preview_query_impl(
        home, dsl, limit=limit, load_subjects_fn=load_subjects
    )


class HotspotService:
    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)

    def _store(self) -> HotspotStore:
        return HotspotStore(self.home)

    def create_hotspot(
        self,
        title: str,
        question: str = "",
        tags: list[str] | None = None,
        *,
        actor: str = "cli",
    ) -> Hotspot:
        title = title.strip()
        if not title:
            raise QueryValidationError("hotspot title is required")
        with self._store() as store:
            return store.create_hotspot(title, question, tags or [], actor)

    def list_hotspots(
        self,
        limit: int = 100,
        *,
        include_archived: bool = False,
        user_id: str = "cli",
    ) -> list[Hotspot]:
        with self._store() as store:
            return store.list_hotspots(
                limit, include_archived=include_archived, user_id=user_id
            )

    def get_hotspot(
        self,
        hotspot_id: str,
        *,
        match_limit: int = 50,
        user_id: str = "cli",
        queryer_id: str | None = None,
    ) -> dict[str, Any]:
        with self._store() as store:
            hotspot = store.get_hotspot(hotspot_id, user_id=user_id)
            queryers = store.list_queryers(hotspot_id)
            if queryer_id is not None:
                known = {queryer.queryer_id for queryer in queryers}
                if queryer_id not in known:
                    raise KeyError(f"no such queryer in hotspot: {queryer_id}")
                queryers = [
                    queryer
                    for queryer in queryers
                    if queryer.queryer_id == queryer_id
                ]
            matches, total = store.list_matches(
                hotspot_id,
                queryer_id=queryer_id,
                limit=match_limit,
                user_id=user_id,
            )
            events = store.list_events(hotspot_id)
            promotion = store.latest_promotion(hotspot_id)
        return {
            "hotspot": hotspot.model_dump(mode="json"),
            "queryers": [q.model_dump(mode="json") for q in queryers],
            "matches": [m.model_dump(mode="json") for m in matches],
            "match_total": total,
            "promotion": promotion,
            "events": [e.model_dump(mode="json") for e in events],
        }

    def update_hotspot(
        self,
        hotspot_id: str,
        *,
        title: str | None = None,
        question: str | None = None,
        tags: list[str] | None = None,
        status: HotspotStatus | None = None,
        actor: str = "cli",
    ) -> Hotspot:
        with self._store() as store:
            return store.update_hotspot(
                hotspot_id,
                title=title,
                question=question,
                tags=tags,
                status=status,
                actor=actor,
            )

    def preview(
        self, dsl: QueryDSL | dict[str, Any], *, limit: int = MAX_PREVIEW
    ) -> dict[str, Any]:
        return preview_query(self.home, dsl, limit=limit)

    def create_queryer(
        self,
        hotspot_id: str,
        name: str,
        dsl: QueryDSL | dict[str, Any],
        *,
        actor: str = "cli",
        backfill: bool = True,
    ) -> Queryer:
        parsed = validate_dsl(dsl)
        with self._store() as store:
            queryer = store.create_queryer(
                hotspot_id, name, parsed.model_dump(mode="json"), actor
            )
            if backfill:
                self._scan_queryer(store, queryer, parsed, actor=actor)
                queryer = store.get_queryer(queryer.queryer_id)
            return queryer

    def update_queryer(
        self,
        queryer_id: str,
        *,
        name: str | None = None,
        dsl: QueryDSL | dict[str, Any] | None = None,
        active: bool | None = None,
        actor: str = "cli",
    ) -> Queryer:
        parsed = validate_dsl(dsl) if dsl is not None else None
        with self._store() as store:
            with store._transaction():
                current = store.get_queryer(queryer_id)
                changed_dsl = (
                    parsed is not None
                    and parsed.model_dump(mode="json") != current.dsl
                )
                queryer = store.update_queryer(
                    queryer_id,
                    name=name,
                    dsl=parsed.model_dump(mode="json")
                    if parsed is not None
                    else None,
                    active=active,
                    bump_version=changed_dsl,
                    actor=actor,
                )
                if changed_dsl:
                    # 条件变更后旧命中不再代表当前查询器；保留事件审计，清空命中后重扫。
                    store.delete_matches_for_queryer(queryer_id)
            if changed_dsl and queryer.active:
                self._scan_queryer(
                    store, queryer, parsed or validate_dsl(queryer.dsl), actor=actor
                )
                queryer = store.get_queryer(queryer_id)
            return queryer

    def delete_queryer(self, queryer_id: str, *, actor: str = "cli") -> None:
        with self._store() as store:
            store.delete_queryer(queryer_id, actor)

    def scan_queryer(self, queryer_id: str, *, actor: str = "cli") -> dict[str, Any]:
        with self._store() as store:
            queryer = store.get_queryer(queryer_id)
            if not queryer.active:
                raise QueryValidationError("queryer is inactive")
            result = self._scan_queryer(
                store, queryer, validate_dsl(queryer.dsl), actor=actor
            )
        return result

    def scan_hotspot(self, hotspot_id: str, *, actor: str = "cli") -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        with self._store() as store:
            store.get_hotspot(hotspot_id)
            for queryer in store.list_queryers(hotspot_id):
                if not queryer.active:
                    continue
                try:
                    parsed = validate_dsl(queryer.dsl)
                except QueryValidationError as exc:
                    store.append_event(
                        hotspot_id,
                        "queryer.invalid",
                        actor,
                        {"error": str(exc)},
                        queryer_id=queryer.queryer_id,
                    )
                    results.append(
                        {
                            "queryer_id": queryer.queryer_id,
                            "error": str(exc),
                            "new_matches": 0,
                        }
                    )
                    continue
                results.append(self._scan_queryer(store, queryer, parsed, actor=actor))
        return {
            "hotspot_id": hotspot_id,
            "queryers": results,
            "new_matches": sum(item["new_matches"] for item in results),
        }

    def scan_subjects(
        self,
        strain_ids: list[str],
        *,
        task_id: str = "",
        run_id: str = "",
        actor: str = "system",
    ) -> dict[str, Any]:
        """增量入口：只对本次分析涉及的菌株求值所有活跃查询器。"""
        ids = sorted({str(item) for item in strain_ids if str(item).strip()})
        if not ids:
            return {
                "subjects": 0,
                "queryers": 0,
                "invalid_queryers": 0,
                "new_matches": 0,
                "removed_matches": 0,
            }
        subjects = load_subjects(self.home, strain_ids=ids)
        by_id = {subject.strain_id: subject for subject in subjects}
        new_matches = 0
        removed_matches = 0
        scanned = 0
        invalid = 0
        evaluated_ids = set(ids)
        with self._store() as store:
            for queryer in store.active_queryers():
                try:
                    parsed = validate_dsl(queryer.dsl)
                except QueryValidationError as exc:
                    invalid += 1
                    store.append_event(
                        queryer.hotspot_id,
                        "queryer.invalid",
                        actor,
                        {"error": str(exc)},
                        queryer_id=queryer.queryer_id,
                    )
                    continue
                rows: list[dict[str, Any]] = []
                matched_ids: set[str] = set()
                for strain_id in ids:
                    subject = by_id.get(strain_id)
                    if subject is None or not evaluate_dsl(subject, parsed):
                        continue
                    matched_ids.add(strain_id)
                    rows.append(
                        self._match_row(
                            queryer, subject, parsed, run_id=run_id, task_id=task_id
                        )
                    )
                inserted = store.add_matches(rows)
                removed = store.reconcile_matches(
                    queryer.queryer_id,
                    queryer.dsl_version,
                    matched_ids,
                    evaluated_subject_ids=evaluated_ids,
                )
                new_matches += inserted
                removed_matches += len(removed)
                scanned += 1
                if inserted:
                    store.touch_queryer_run(queryer.queryer_id, matched=True)
                    store.append_event(
                        queryer.hotspot_id,
                        "queryer.matched",
                        actor,
                        {
                            "queryer_id": queryer.queryer_id,
                            "new_matches": inserted,
                            "task_id": task_id,
                            "run_id": run_id,
                        },
                        queryer_id=queryer.queryer_id,
                    )
                else:
                    store.touch_queryer_run(queryer.queryer_id, matched=False)
                if removed:
                    store.append_event(
                        queryer.hotspot_id,
                        "queryer.unmatched",
                        actor,
                        {
                            "queryer_id": queryer.queryer_id,
                            "queryer_version": queryer.dsl_version,
                            "removed_matches": len(removed),
                            "match_ids": [match_id for match_id, _ in removed],
                            "subject_ids": sorted(
                                {subject_id for _, subject_id in removed}
                            ),
                            "task_id": task_id,
                            "run_id": run_id,
                        },
                        queryer_id=queryer.queryer_id,
                    )
        return {
            "subjects": len(ids),
            "queryers": scanned,
            "invalid_queryers": invalid,
            "new_matches": new_matches,
            "removed_matches": removed_matches,
        }

    def scan_all(
        self,
        *,
        task_id: str = "",
        run_id: str = "",
        actor: str = "system",
    ) -> dict[str, Any]:
        """全量对账所有活跃查询器（未知受影响主体的保守回退入口）。"""
        results: list[dict[str, Any]] = []
        invalid = 0
        with self._store() as store:
            for queryer in store.active_queryers():
                try:
                    parsed = validate_dsl(queryer.dsl)
                except QueryValidationError as exc:
                    invalid += 1
                    store.append_event(
                        queryer.hotspot_id,
                        "queryer.invalid",
                        actor,
                        {"error": str(exc)},
                        queryer_id=queryer.queryer_id,
                    )
                    continue
                results.append(
                    self._scan_queryer(
                        store,
                        queryer,
                        parsed,
                        actor=actor,
                        task_id=task_id,
                        run_id=run_id,
                    )
                )
        return {
            "queryers": len(results),
            "invalid_queryers": invalid,
            "new_matches": sum(int(item["new_matches"]) for item in results),
            "removed_matches": sum(int(item["removed_matches"]) for item in results),
        }

    def _scan_queryer(
        self,
        store: HotspotStore,
        queryer: Queryer,
        dsl: QueryDSL,
        *,
        actor: str,
        task_id: str = "",
        run_id: str = "",
    ) -> dict[str, Any]:
        page_size = max(1, int(MAX_BACKFILL))
        after_strain_id: str | None = None
        matched_ids: set[str] = set()
        scanned = 0
        inserted = 0
        while True:
            page = _load_subject_page(
                self.home,
                dsl,
                after_strain_id=after_strain_id,
                limit=page_size,
            )
            if not page:
                break
            rows: list[dict[str, Any]] = []
            for subject in page:
                if not evaluate_dsl(subject, dsl):
                    continue
                matched_ids.add(subject.strain_id)
                rows.append(
                    self._match_row(
                        queryer,
                        subject,
                        dsl,
                        run_id=run_id,
                        task_id=task_id,
                    )
                )
            scanned += len(page)
            inserted += store.add_matches(rows)
            after_strain_id = page[-1].strain_id
            if len(page) < page_size:
                break
        removed = store.reconcile_matches(
            queryer.queryer_id, queryer.dsl_version, matched_ids
        )
        store.touch_queryer_run(queryer.queryer_id, matched=bool(matched_ids))
        if inserted:
            store.append_event(
                queryer.hotspot_id,
                "queryer.matched",
                actor,
                {
                    "queryer_id": queryer.queryer_id,
                    "new_matches": inserted,
                    "task_id": task_id,
                    "run_id": run_id,
                },
                queryer_id=queryer.queryer_id,
            )
        if removed:
            store.append_event(
                queryer.hotspot_id,
                "queryer.unmatched",
                actor,
                {
                    "queryer_id": queryer.queryer_id,
                    "queryer_version": queryer.dsl_version,
                    "removed_matches": len(removed),
                    "match_ids": [match_id for match_id, _ in removed],
                    "subject_ids": sorted(
                        {subject_id for _, subject_id in removed}
                    ),
                    "task_id": task_id,
                    "run_id": run_id,
                },
                queryer_id=queryer.queryer_id,
            )
        return {
            "queryer_id": queryer.queryer_id,
            "scanned": scanned,
            "matched": len(matched_ids),
            "new_matches": inserted,
            "removed_matches": len(removed),
            "truncated": False,
        }

    @staticmethod
    def _match_row(
        queryer: Queryer,
        subject: QuerySubject,
        dsl: QueryDSL,
        *,
        run_id: str = "",
        task_id: str = "",
    ) -> dict[str, Any]:
        return {
            "match_id": f"match-{uuid.uuid4().hex[:16]}",
            "hotspot_id": queryer.hotspot_id,
            "queryer_id": queryer.queryer_id,
            "queryer_version": queryer.dsl_version,
            "subject_type": "strain",
            "subject_id": subject.strain_id,
            "run_id": run_id,
            "specimen_id": subject.specimen_id,
            "isolate_id": subject.isolate_id,
            "evidence": {
                "queryer_name": queryer.name,
                "task_id": task_id,
                "summary": subject.summary(),
            },
            "matched_at": _now(),
        }

    def list_matches(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None = None,
        unseen_only: bool = False,
        include_dismissed: bool = False,
        limit: int = 100,
        offset: int = 0,
        user_id: str = "cli",
    ) -> dict[str, Any]:
        with self._store() as store:
            items, total = store.list_matches(
                hotspot_id,
                queryer_id=queryer_id,
                unseen_only=unseen_only,
                include_dismissed=include_dismissed,
                limit=limit,
                offset=offset,
                user_id=user_id,
            )
        return {"items": [m.model_dump(mode="json") for m in items], "total": total}

    def mark_seen(
        self,
        hotspot_id: str,
        match_ids: list[str] | None = None,
        *,
        user_id: str = "cli",
    ) -> int:
        with self._store() as store:
            return store.mark_seen(hotspot_id, match_ids, user_id=user_id)

    def dismiss_match(self, match_id: str, *, user_id: str = "cli") -> bool:
        with self._store() as store:
            return store.dismiss_match(match_id, user_id=user_id)

    def unread_counts(self, *, user_id: str = "cli") -> dict[str, Any]:
        with self._store() as store:
            counts = store.unread_counts(user_id=user_id)
        return {"items": counts, "total": sum(counts.values())}

    def create_claim_draft(
        self,
        hotspot_id: str,
        *,
        study_id: str,
        claim_type: str,
        wording: str,
        evidence_level: str = "E0",
        report_id: str | None = None,
        actor: str = "cli",
    ) -> Claim:
        """人工触发：用热点报告作为证据，创建一条待审核 Claim 草案。"""
        from bacmap.research.hotspot_report import read_hotspot_report
        from bacmap.research.models import ClaimType, EvidenceLevel
        from bacmap.research.service import ResearchObjectService

        try:
            parsed_type = ClaimType(claim_type)
            parsed_level = EvidenceLevel(evidence_level)
        except ValueError as exc:
            raise QueryValidationError(str(exc)) from exc
        if not wording.strip():
            raise QueryValidationError("claim wording is required")
        report, _path, _text = read_hotspot_report(self.home, hotspot_id, report_id)
        # Claim 证据必须与报告 SHA256 绑定同一不可变快照：只读取报告
        # summary_json 中冻结的 match_ids/queryer_ids，不重新查询实时命中。
        snapshot = report.summary.get("snapshot")
        snapshot_dict = snapshot if isinstance(snapshot, dict) else {}
        raw_match_ids = report.summary.get("match_ids")
        if not isinstance(raw_match_ids, list):
            raw_match_ids = snapshot_dict.get("match_ids")
        raw_queryer_ids = report.summary.get("queryer_ids")
        if not isinstance(raw_queryer_ids, list):
            raw_queryer_ids = snapshot_dict.get("queryer_ids")
        match_ids = [
            str(item) for item in (raw_match_ids or []) if str(item).strip()
        ]
        queryer_ids = [
            str(item) for item in (raw_queryer_ids or []) if str(item).strip()
        ]
        with self._store() as store:
            store.get_hotspot(hotspot_id)
            promotion = store.latest_promotion(hotspot_id)
        service = ResearchObjectService(self.home)
        service.get_study(study_id)
        evidence = {
            "hotspot_id": hotspot_id,
            "study_id": study_id,
            "report_id": report.report_id,
            "report_sha256": report.sha256,
            "report_path": report.path,
            "promotion": promotion,
            "queryer_ids": queryer_ids,
            "match_ids": match_ids,
            "match_total": len(match_ids),
            "mining": {
                "n_matches": report.summary.get("n_matches", 0),
                "n_unique_strains": report.summary.get("n_unique_strains", 0),
                "n_background": report.summary.get("n_background", 0),
                "top_genes": [
                    row.get("gene")
                    for row in (report.summary.get("genes") or {}).get(
                        "enrichment", []
                    )[:5]
                ],
            },
        }
        claim = service.create_claim(
            study_id,
            parsed_type,
            wording.strip(),
            parsed_level,
            evidence,
            actor,
        )
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(self.home) as objects:
            objects.ensure_edge(
                "claim",
                claim.claim_id,
                "SUPPORTED_BY",
                "report",
                report.report_id,
                "hotspot report evidence",
                actor,
            )
            objects.ensure_edge(
                "claim",
                claim.claim_id,
                "DERIVED_FROM",
                "hotspot",
                hotspot_id,
                "claim draft generated from hotspot",
                actor,
            )
        with self._store() as store:
            store.append_event(
                hotspot_id,
                "hotspot.claim_draft",
                actor,
                {"claim_id": claim.claim_id, "report_id": report.report_id},
            )
        return claim

    def promote(
        self,
        hotspot_id: str,
        *,
        match_ids: list[str] | None = None,
        question: str = "",
        create_plan: bool = True,
        actor: str = "cli",
    ) -> dict[str, Any]:
        """把命中集提升为 Study + Cohort，并生成一份分析计划草案。"""
        from bacmap.research.service import ResearchObjectService

        with self._store() as store:
            hotspot = store.get_hotspot(hotspot_id)
            all_matches = list(
                store.iter_matches(hotspot_id, include_dismissed=True)
            )
        active_matches = [m for m in all_matches if not m.dismissed_at]
        if match_ids is not None:
            requested = [str(item) for item in match_ids]
            if not requested:
                raise QueryValidationError("no matches to promote")
            by_id = {m.match_id: m for m in all_matches}
            unknown = sorted(set(requested) - set(by_id))
            if unknown:
                raise QueryValidationError(
                    "unknown match_ids: " + ", ".join(unknown[:10])
                )
            dismissed = sorted(
                {mid for mid in requested if by_id[mid].dismissed_at}
            )
            if dismissed:
                raise QueryValidationError(
                    "dismissed match_ids cannot be promoted: "
                    + ", ".join(dismissed[:10])
                )
            matches = [by_id[mid] for mid in dict.fromkeys(requested)]
        else:
            matches = active_matches
        if not matches:
            raise QueryValidationError("no matches to promote")
        selected_match_ids = [m.match_id for m in matches]
        members: list[dict[str, str]] = []
        seen: set[str] = set()
        seen_datasets: set[str] = set()
        for match in matches:
            isolate_id = match.isolate_id or match.subject_id
            if not isolate_id or isolate_id in seen:
                continue
            seen.add(isolate_id)
            dataset_id = (
                match.subject_id
                if (
                    match.subject_id
                    and match.subject_id != isolate_id
                    and match.subject_id not in seen_datasets
                )
                else ""
            )
            if dataset_id:
                seen_datasets.add(dataset_id)
            members.append(
                {
                    "isolate_id": isolate_id,
                    "dataset_id": dataset_id,
                    "run_id": match.run_id,
                }
            )
        from bacmap.research.store import research_transaction

        genes: list[str] = []
        outcomes: list[str] = []
        if create_plan:
            from bacmap.research.hotspot_mining import summarize_hotspot

            mining = summarize_hotspot(
                self.home,
                hotspot_id,
                background="same_species",
                min_matches=1,
                match_ids=selected_match_ids,
            )
            genes = [
                str(row.get("gene") or "")
                for row in mining.get("genes", {}).get("enrichment", [])
                if row.get("gene")
            ][:3]
            if not genes:
                genes = [
                    str(row.get("name") or "")
                    for row in mining.get("genes", {}).get("distribution", [])
                    if row.get("name")
                ][:3]
            outcomes = [
                str(row.get("test_name") or "")
                for row in mining.get("lab_tests", [])
                if int(row.get("resistant", 0)) > 0
                and int(row.get("susceptible", 0)) > 0
            ][:3]

        plan = None
        plan_warnings: list[str] = []
        with research_transaction(self.home) as conn:
            service = ResearchObjectService(self.home, conn=conn)
            study = service.create_study(
                question or hotspot.question or hotspot.title,
                pathogen_scope="",
                data_class=2,
                actor=actor,
            )
            cohort = service.create_cohort(
                study.study_id,
                members,
                rules={
                    "hotspot_id": hotspot_id,
                    "match_ids": selected_match_ids,
                },
                name=f"{hotspot.title} 命中集",
                actor=actor,
            )
            if create_plan:
                if genes:
                    # 计划只能基于冻结队列；提升是命中集快照，冻结成员后再建草案。
                    cohort = service.freeze_cohort(cohort.cohort_id, actor)
                    plan = service.create_plan(
                        study.study_id,
                        cohort.cohort_id,
                        {
                            "analysis_type": "association",
                            "cohort_id": cohort.cohort_id,
                            "exposures": [
                                {"kind": "gene", "name": gene} for gene in genes
                            ],
                            "outcomes": [{"test_name": test} for test in outcomes],
                            "multiple_testing": "bh",
                            "source": {
                                "hotspot_id": hotspot_id,
                                "match_ids": selected_match_ids,
                            },
                            "note": (
                                "draft generated from hotspot matches; review exposures/"
                                "outcomes before freezing"
                            ),
                        },
                        actor=actor,
                    )
                    if not outcomes:
                        plan_warnings.append(
                            "no binary lab outcome with both R and S; add outcomes before running"
                        )
                else:
                    plan_warnings.append(
                        "no AMR gene exposures available; plan not created"
                    )
            with HotspotStore(self.home, conn=conn) as store:
                store.append_event(
                    hotspot_id,
                    "hotspot.promoted",
                    actor,
                    {
                        "study_id": study.study_id,
                        "cohort_id": cohort.cohort_id,
                        "plan_id": plan.plan_id if plan is not None else "",
                        "members": len(members),
                    },
                )
        return {
            "study": study.model_dump(mode="json"),
            "cohort": cohort.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json") if plan is not None else None,
            "plan_warnings": plan_warnings,
            "members": len(members),
        }
