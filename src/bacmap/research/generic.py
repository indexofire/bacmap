"""通用研究关联分析（v1.10.72）。

P1 会话只支持「一个 run × 一个基因 × 一个表型」。本模块把同一套确定性 2×2
统计扩展为：

- 数据范围：Cohort（可跨 run）或一个/多个 run；
- 暴露：基因/质粒存在性，或 ST、血清型、物种、菌株元数据字段的取值；
- 结局：一个或多个二分类药敏表型；
- 多重比较：Benjamini–Hochberg FDR。

仍然只读取既有证据（GOM 基因索引、菌株索引、湿实验元数据、lab_results），
不做因果推断、不调用 LLM。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from bacmap.research.models import (
    AssociationResult,
    AssociationRow,
    ResearchError,
)
from bacmap.research.stats import (
    associate_counts,
    benjamini_hochberg,
    load_lab_phenotypes,
)
from bacmap.store import runs
from bacmap.store._sqlite import connect_sqlite

_EXPOSURE_KINDS = {"gene", "plasmid", "metadata", "serotype", "mlst_st", "species"}
_INDEX_COLUMNS = {"serotype", "mlst_st", "species"}
_METADATA_FIELDS = {
    "sample_id",
    "submitting_lab",
    "patient_gender",
    "isolation_date",
    "province",
    "city",
    "district",
    "facility",
    "sample_source",
    "sample_type",
    "food_category",
    "food_name",
    "symptoms",
    "diagnosis",
    "outcome",
    "hospital",
    "outbreak_id",
    "cluster_note",
}


def _open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    return connect_sqlite(
        path,
        timeout=30.0,
        wal=False,
        foreign_keys=False,
        row_factory=True,
        read_only=True,
    )


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _norm(value: object) -> str:
    return str(value or "").strip().casefold()


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def _cohort_refs(
    home: Path,
    cohort_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    expected_study_id: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from bacmap.research.store import (
        ResearchObjectStore,
        _linked_libraries_by_isolate,
        red_cohort_member_ids,
    )

    with ResearchObjectStore(home, conn=conn) as store:
        try:
            cohort = store.get_cohort(cohort_id)
        except KeyError as exc:
            raise ResearchError("not_found", f"no such cohort: {cohort_id}") from exc
        if expected_study_id and cohort.study_id != expected_study_id:
            raise ResearchError(
                "validation_error",
                f"cohort {cohort_id} does not belong to study {expected_study_id}",
            )
    if not cohort.members:
        raise ResearchError("validation_error", f"cohort {cohort_id} has no members")
    red_ids = set(red_cohort_member_ids(home, cohort.members))
    isolate_only = {
        str(member.isolate_id or "").strip()
        for member in cohort.members
        if str(member.isolate_id or "").strip()
        and not str(member.dataset_id or "").strip()
    }
    libs_by_isolate = _linked_libraries_by_isolate(home, isolate_only)
    run_strain_cache: dict[str, set[str]] = {}
    excluded_red: list[str] = []
    refs: list[dict[str, Any]] = []
    for member in cohort.members:
        dataset_id = str(member.dataset_id or "").strip()
        isolate_id = str(member.isolate_id or "").strip()
        run_id = str(member.run_id or "").strip()
        base_ids = _dedupe([dataset_id, isolate_id])
        if not base_ids:
            continue
        if any(ident in red_ids for ident in base_ids):
            excluded_red.append(isolate_id or dataset_id)
            continue
        if not dataset_id and isolate_id:
            linked_libs = [
                lib
                for lib in libs_by_isolate.get(isolate_id, ())
                if lib and lib not in red_ids
            ]
            if run_id and len(linked_libs) > 1:
                if run_id not in run_strain_cache:
                    run = runs.read_run(run_id, home / "runs.sqlite")
                    run_strain_cache[run_id] = (
                        {str(s).strip() for s in run.strain_ids if str(s).strip()}
                        if run is not None
                        else set()
                    )
                in_run = [
                    lib for lib in linked_libs if lib in run_strain_cache[run_id]
                ]
                if in_run:
                    linked_libs = in_run
            ids = _dedupe([*linked_libs, isolate_id])
        else:
            ids = base_ids
        refs.append(
            {
                "label": isolate_id or dataset_id,
                "ids": ids,
                "run_id": run_id,
            }
        )
    run_ids = sorted(
        {
            str(member.run_id).strip()
            for member in cohort.members
            if str(member.run_id or "").strip()
        }
    )
    scope: dict[str, Any] = {
        "cohort_id": cohort_id,
        "cohort_status": cohort.status.value,
        "cohort_snapshot_hash": cohort.snapshot_hash,
        "run_ids": run_ids,
        "n_members": len(refs),
    }
    if excluded_red:
        scope["excluded_red_qc"] = sorted(set(excluded_red))
    return refs, scope


def _run_refs(home: Path, run_ids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from bacmap.store.catalog import library_identities
    from bacmap.store.strain_index import red_strain_ids

    loaded_runs: list[tuple[str, list[str]]] = []
    all_strain_ids: list[str] = []
    for run_id in run_ids:
        run = runs.read_run(run_id, home / "runs.sqlite")
        if run is None:
            raise ResearchError("not_found", f"no such run: {run_id}")
        sids = [str(strain_id) for strain_id in run.strain_ids]
        loaded_runs.append((run_id, sids))
        all_strain_ids.extend(sids)

    red_ids = red_strain_ids(home)
    identities = library_identities(home, all_strain_ids) if all_strain_ids else {}
    excluded_red: list[str] = []
    refs: list[dict[str, Any]] = []
    seen_members: set[str] = set()
    duplicates: list[str] = []
    duplicate_count = 0
    for run_id, sids in loaded_runs:
        for strain_id in sids:
            identity = identities.get(strain_id) or {}
            isolate = str(identity.get("isolate_id") or "")
            ids = _dedupe([strain_id, isolate])
            if any(ident in red_ids for ident in ids):
                excluded_red.append(isolate or strain_id)
                continue
            canonical = isolate or strain_id
            if canonical in seen_members:
                duplicate_count += 1
                duplicates.append(canonical)
                continue
            seen_members.add(canonical)
            refs.append(
                {
                    "label": isolate or strain_id,
                    "ids": ids,
                    "run_id": run_id,
                }
            )
    scope: dict[str, Any] = {"run_ids": run_ids, "n_members": len(refs)}
    if duplicates:
        scope["duplicate_members"] = sorted(set(duplicates))
        scope["n_duplicates"] = duplicate_count
    if excluded_red:
        scope["excluded_red_qc"] = sorted(set(excluded_red))
    return refs, scope


def _resolve_scope(
    home: Path,
    spec: dict[str, Any],
    request: Any,
    *,
    conn: sqlite3.Connection | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    spec_study = str(spec.get("study_id") or "").strip()
    request_study = str(getattr(request, "study_id", "") or "").strip()
    if spec_study and request_study and spec_study != request_study:
        raise ResearchError(
            "validation_error",
            f"spec study_id {spec_study} does not match request study_id "
            f"{request_study}",
        )
    expected_study_id = spec_study or request_study
    spec_cohort = str(spec.get("cohort_id") or "").strip()
    request_cohort = str(getattr(request, "cohort_id", "") or "").strip()
    if spec_cohort and request_cohort and spec_cohort != request_cohort:
        raise ResearchError(
            "validation_error",
            f"spec cohort_id {spec_cohort} does not match request cohort_id "
            f"{request_cohort}",
        )
    cohort_id = spec_cohort or request_cohort
    spec_plan = str(spec.get("plan_id") or "").strip()
    request_plan = str(getattr(request, "plan_id", "") or "").strip()
    if spec_plan and request_plan and spec_plan != request_plan:
        raise ResearchError(
            "validation_error",
            f"spec plan_id {spec_plan} does not match request plan_id "
            f"{request_plan}",
        )
    plan_id = spec_plan or request_plan
    if plan_id:
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(home, conn=conn) as store:
            try:
                plan = store.get_plan(plan_id)
            except KeyError as exc:
                raise ResearchError("not_found", f"no such plan: {plan_id}") from exc
        if expected_study_id and plan.study_id != expected_study_id:
            raise ResearchError(
                "validation_error",
                f"plan {plan_id} does not belong to study {expected_study_id}",
            )
        if cohort_id and plan.cohort_id != cohort_id:
            raise ResearchError(
                "validation_error",
                f"plan {plan_id} references cohort {plan.cohort_id}, not {cohort_id}",
            )
        if not cohort_id:
            cohort_id = plan.cohort_id
        if not expected_study_id:
            expected_study_id = plan.study_id
    if cohort_id:
        return _cohort_refs(
            home, cohort_id, conn=conn, expected_study_id=expected_study_id
        )
    run_ids = spec.get("run_ids")
    if not isinstance(run_ids, list) or not run_ids:
        run_ids = getattr(request, "run_ids", []) or []
    run_ids = [str(item).strip() for item in run_ids if str(item).strip()]
    if not run_ids:
        legacy_run = str(
            spec.get("run_id") or getattr(request, "run_id", "") or ""
        ).strip()
        if legacy_run:
            run_ids = [legacy_run]
    if not run_ids:
        raise ResearchError(
            "validation_error",
            "generic association needs a cohort_id or run_ids/run_id",
        )
    return _run_refs(home, _dedupe(run_ids))


def _ref_ids(ref: dict[str, Any]) -> list[str]:
    return [str(item) for item in ref.get("ids", []) if str(item)]


def _all_ids(refs: list[dict[str, Any]]) -> list[str]:
    return sorted({identifier for ref in refs for identifier in _ref_ids(ref)})


def _id_chunks(values: list[str], size: int = 400) -> list[list[str]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def _load_gene_sets(
    home: Path,
    refs: list[dict[str, Any]],
    database: str | None = None,
    diagnostics: list[str] | None = None,
) -> list[set[str] | None]:
    conn = _open_ro(home / "gom.sqlite")
    if conn is None:
        if diagnostics is not None:
            diagnostics.append("gom.sqlite missing; gene presence treated as unknown")
        return [None for _ in refs]
    try:
        if not _table_columns(conn, "strain_amr_genes"):
            if diagnostics is not None:
                diagnostics.append(
                    "strain_amr_genes table missing; gene presence treated as unknown"
                )
            return [None for _ in refs]
        ids = _all_ids(refs)
        by_id: dict[str, set[str]] = {}
        if ids:
            for chunk in _id_chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                sql = (
                    "SELECT DISTINCT strain_id, lower(gene_name) AS gene"  # noqa: S608
                    f" FROM strain_amr_genes WHERE strain_id IN ({placeholders})"
                )
                params: list[Any] = list(chunk)
                if database:
                    sql += " AND lower(database) = lower(?)"
                    params.append(database)
                for row in conn.execute(sql, params).fetchall():
                    by_id.setdefault(str(row["strain_id"]), set()).add(str(row["gene"]))
        return [
            {gene for identifier in _ref_ids(ref) for gene in by_id.get(identifier, set())}
            for ref in refs
        ]
    finally:
        conn.close()


def _parse_plasmid_json(raw: object) -> set[str]:
    if not raw:
        return set()
    try:
        parsed = json.loads(str(raw))
    except (json.JSONDecodeError, TypeError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {
        str(item).strip().casefold()
        for item in parsed
        if str(item or "").strip()
    }


def _merge_index_plasmids(
    conn: sqlite3.Connection,
    ids: list[str],
    index_cols: set[str],
    by_id: dict[str, set[str]],
) -> None:
    id_columns = ["strain_id"] + (["isolate_id"] if "isolate_id" in index_cols else [])
    select_columns = ", ".join([*id_columns, "plasmid_types"])
    for chunk in _id_chunks(ids):
        placeholders = ",".join("?" for _ in chunk)
        where = " OR ".join(f"{name} IN ({placeholders})" for name in id_columns)
        rows = conn.execute(
            f"SELECT {select_columns} FROM strain_genotype_index"  # noqa: S608
            f" WHERE {where}",
            [*chunk] * len(id_columns),
        ).fetchall()
        for row in rows:
            replicons = _parse_plasmid_json(row["plasmid_types"])
            if not replicons:
                continue
            for name in id_columns:
                identifier = str(row[name] or "")
                if identifier:
                    by_id.setdefault(identifier, set()).update(replicons)


def _merge_legacy_plasmid_genes(
    conn: sqlite3.Connection,
    ids: list[str],
    by_id: dict[str, set[str]],
) -> None:
    for chunk in _id_chunks(ids):
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT DISTINCT strain_id, lower(gene_name) AS gene"  # noqa: S608
            f" FROM strain_amr_genes WHERE strain_id IN ({placeholders})"
            " AND lower(database) = 'plasmidfinder'"
        )
        for row in conn.execute(sql, list(chunk)).fetchall():
            gene = str(row["gene"] or "").strip()
            if gene:
                by_id.setdefault(str(row["strain_id"]), set()).add(gene)


def _load_plasmid_sets(
    home: Path,
    refs: list[dict[str, Any]],
    diagnostics: list[str] | None = None,
) -> list[set[str] | None]:
    """Load plasmid replicon sets from ``strain_genotype_index.plasmid_types``
    unioned with any legacy ``strain_amr_genes`` rows where ``database='plasmidfinder'``.
    """
    conn = _open_ro(home / "gom.sqlite")
    if conn is None:
        if diagnostics is not None:
            diagnostics.append("gom.sqlite missing; plasmid presence treated as unknown")
        return [None for _ in refs]
    try:
        index_cols = _table_columns(conn, "strain_genotype_index")
        amr_cols = _table_columns(conn, "strain_amr_genes")
        has_plasmid_col = "plasmid_types" in index_cols
        has_amr_table = bool(amr_cols)
        if not has_plasmid_col and not has_amr_table:
            if diagnostics is not None:
                diagnostics.append(
                    "plasmid_types and strain_amr_genes missing; "
                    "plasmid presence treated as unknown"
                )
            return [None for _ in refs]
        ids = _all_ids(refs)
        by_id: dict[str, set[str]] = {}
        if ids and has_plasmid_col:
            _merge_index_plasmids(conn, ids, index_cols, by_id)
        if ids and has_amr_table:
            _merge_legacy_plasmid_genes(conn, ids, by_id)
        return [
            {p for identifier in _ref_ids(ref) for p in by_id.get(identifier, set())}
            for ref in refs
        ]
    finally:
        conn.close()


def _load_index_values(
    home: Path,
    refs: list[dict[str, Any]],
    column: str,
    diagnostics: list[str] | None = None,
) -> list[str | None]:
    if column not in _INDEX_COLUMNS:
        return [None for _ in refs]
    conn = _open_ro(home / "gom.sqlite")
    if conn is None:
        if diagnostics is not None:
            diagnostics.append(
                f"gom.sqlite missing; {column} values treated as unknown"
            )
        return [None for _ in refs]
    try:
        cols = _table_columns(conn, "strain_genotype_index")
        if not cols:
            if diagnostics is not None:
                diagnostics.append(
                    f"strain_genotype_index table missing; {column} values treated as unknown"
                )
            return [None for _ in refs]
        if column not in cols:
            if diagnostics is not None:
                diagnostics.append(
                    f"strain_genotype_index.{column} column missing; "
                    "values treated as unknown"
                )
            return [None for _ in refs]
        id_columns = ["strain_id"] + (["isolate_id"] if "isolate_id" in cols else [])
        select_columns = ", ".join([*id_columns, column])
        ids = _all_ids(refs)
        by_id: dict[str, str] = {}
        if ids:
            for chunk in _id_chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                where = " OR ".join(f"{name} IN ({placeholders})" for name in id_columns)
                rows = conn.execute(
                    f"SELECT {select_columns} FROM strain_genotype_index"  # noqa: S608
                    f" WHERE {where} ORDER BY rowid",
                    [*chunk] * len(id_columns),
                ).fetchall()
                for row in rows:
                    value = str(row[column] or "").strip()
                    if not value:
                        continue
                    for name in id_columns:
                        identifier = str(row[name] or "")
                        if identifier:
                            by_id.setdefault(identifier, value)
        values = [
            next((by_id[identifier] for identifier in _ref_ids(ref) if identifier in by_id), None)
            for ref in refs
        ]
        missing = sum(1 for value in values if value is None)
        if missing and diagnostics is not None:
            diagnostics.append(
                f"{missing} member(s) lack strain_genotype_index.{column}; "
                "treated as unknown"
            )
        return values
    finally:
        conn.close()


def _load_metadata_values(
    home: Path,
    refs: list[dict[str, Any]],
    field: str,
    diagnostics: list[str] | None = None,
) -> list[str | None]:
    if field not in _METADATA_FIELDS:
        raise ResearchError("validation_error", f"unsupported metadata field: {field}")
    conn = _open_ro(home / "data" / "bacmap.sqlite")
    if conn is None:
        if diagnostics is not None:
            diagnostics.append(
                "data/bacmap.sqlite missing; metadata values treated as unknown"
            )
        return [None for _ in refs]
    try:
        cols = _table_columns(conn, "strain_metadata")
        if not cols:
            if diagnostics is not None:
                diagnostics.append(
                    "strain_metadata table missing; metadata values treated as unknown"
                )
            return [None for _ in refs]
        if field not in cols:
            if diagnostics is not None:
                diagnostics.append(
                    f"strain_metadata.{field} column missing; "
                    "metadata values treated as unknown"
                )
            return [None for _ in refs]
        id_columns = ["strain_id"] + (["sample_id"] if "sample_id" in cols else [])
        select_columns = ", ".join(dict.fromkeys([*id_columns, field]))
        ids = _all_ids(refs)
        by_id: dict[str, str] = {}
        if ids:
            for chunk in _id_chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                where = " OR ".join(f"{name} IN ({placeholders})" for name in id_columns)
                rows = conn.execute(
                    f"SELECT {select_columns} FROM strain_metadata"  # noqa: S608
                    f" WHERE {where} ORDER BY rowid",
                    [*chunk] * len(id_columns),
                ).fetchall()
                for row in rows:
                    value = str(row[field] or "").strip()
                    if not value:
                        continue
                    for name in id_columns:
                        identifier = str(row[name] or "")
                        if identifier:
                            by_id.setdefault(identifier, value)
        values = [
            next((by_id[identifier] for identifier in _ref_ids(ref) if identifier in by_id), None)
            for ref in refs
        ]
        missing = sum(1 for value in values if value is None)
        if missing and diagnostics is not None:
            diagnostics.append(
                f"{missing} member(s) lack strain_metadata.{field}; treated as unknown"
            )
        return values
    finally:
        conn.close()


def _load_outcomes(
    home: Path,
    refs: list[dict[str, Any]],
    test_name: str,
    diagnostics: list[str] | None = None,
) -> list[bool | None]:
    statuses, messages = load_lab_phenotypes(
        home, test_name, [_ref_ids(ref) for ref in refs]
    )
    if diagnostics is not None:
        diagnostics.extend(messages)
    return statuses


def _normalise_features(raw: Any, *, kind: str) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ResearchError("validation_error", f"at least one {kind} is required")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in raw:
        if isinstance(item, str):
            name = item.strip()
            if not name:
                continue
            kind_name = "gene" if kind == "exposure" else "test"
            key = (kind_name, name.casefold(), "")
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "kind": kind_name,
                    "name": name,
                    "value": "",
                    "label": "",
                }
            )
            continue
        if not isinstance(item, dict):
            raise ResearchError("validation_error", f"{kind} entries must be strings or objects")
        feature_kind = str(item.get("kind") or ("gene" if kind == "exposure" else "test"))
        name = str(item.get("name") or item.get("test_name") or "").strip()
        value = str(item.get("value") or "").strip()
        label = str(item.get("label") or "").strip()
        if feature_kind in _INDEX_COLUMNS:
            name = feature_kind
        if not name and not value:
            raise ResearchError("validation_error", f"{kind} entry needs a name/value")
        key = (feature_kind.casefold(), name.casefold(), value.casefold())
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "kind": feature_kind,
                "name": name,
                "value": value,
                "label": label,
            }
        )
    if not out:
        raise ResearchError("validation_error", f"at least one {kind} is required")
    return out


def _exposure_label(feature: dict[str, Any]) -> str:
    label = feature["label"]
    if label:
        return label
    if feature["kind"] in {"gene", "plasmid"}:
        return feature["name"] or feature["kind"]
    if feature["value"]:
        return f"{feature['name']}={feature['value']}"
    return feature["name"]


def analyze_association(  # noqa: C901 — 多暴露 × 多结局的显式循环
    home: Path | str,
    spec: dict[str, Any],
    request: Any,
    *,
    conn: sqlite3.Connection | None = None,
) -> AssociationResult:
    """通用关联分析：多暴露 × 多结局，返回带 BH q 值的行。"""
    home = Path(home)
    if str(spec.get("analysis_type") or "association") != "association":
        raise ResearchError(
            "validation_error",
            f"unsupported analysis_type: {spec.get('analysis_type')!r}",
        )
    multiple_testing = str(spec.get("multiple_testing") or "bh").strip().lower()
    if multiple_testing not in {"bh", "none"}:
        raise ResearchError(
            "validation_error",
            f"unsupported multiple_testing: {multiple_testing!r} (expected 'bh' or 'none')",
        )
    exposures = _normalise_features(spec.get("exposures"), kind="exposure")
    outcomes = _normalise_features(spec.get("outcomes"), kind="outcome")
    refs, scope = _resolve_scope(home, spec, request, conn=conn)
    diagnostics: list[str] = []
    if scope.get("duplicate_members"):
        diagnostics.append(
            f"{scope.get('n_duplicates', 0)} duplicate member(s) across overlapping "
            f"runs were counted once: {', '.join(scope['duplicate_members'])}"
        )
    if not refs:
        raise ResearchError("validation_error", "data scope contains no strain members")

    exposure_cache: dict[tuple[str, str, str], list[bool | None]] = {}
    gene_sets_cache: list[set[str] | None] | None = None
    gene_sets_loaded = False
    plasmid_sets_cache: list[set[str] | None] | None = None
    plasmid_sets_loaded = False
    metadata_col_cache: dict[str, list[str | None]] = {}
    index_col_cache: dict[str, list[str | None]] = {}
    outcome_values: dict[str, list[bool | None]] = {}
    rows: list[AssociationRow] = []

    for feature in exposures:
        kind = feature["kind"]
        name = feature["name"]
        label = _exposure_label(feature)
        if kind not in _EXPOSURE_KINDS:
            raise ResearchError("validation_error", f"unsupported exposure kind: {kind}")
        if kind in {"gene", "plasmid"}:
            if not name:
                raise ResearchError("validation_error", "gene/plasmid exposure needs a name")
        elif kind == "metadata":
            if not name:
                raise ResearchError("validation_error", "metadata exposure needs a field name")
            if not feature["value"]:
                raise ResearchError(
                    "validation_error",
                    "metadata exposure needs a value (e.g. sample_source=clinical)",
                )
        elif kind in _INDEX_COLUMNS and not feature["value"]:
            raise ResearchError(
                "validation_error", f"{kind} exposure needs a value",
            )
        cache_key = (kind, name, feature["value"] if kind not in {"gene", "plasmid"} else "")
        if cache_key not in exposure_cache:
            messages: list[str] = []
            if kind == "gene":
                if not gene_sets_loaded:
                    gene_sets_cache = _load_gene_sets(home, refs, None, messages)
                    gene_sets_loaded = True
                target_gene = name.casefold()
                exposure_values: list[bool | None] = [
                    None if genes is None else target_gene in genes
                    for genes in (gene_sets_cache or [])
                ]
            elif kind == "plasmid":
                if not plasmid_sets_loaded:
                    plasmid_sets_cache = _load_plasmid_sets(home, refs, messages)
                    plasmid_sets_loaded = True
                target_plasmid = name.casefold()
                exposure_values = [
                    None if plasmids is None else target_plasmid in plasmids
                    for plasmids in (plasmid_sets_cache or [])
                ]
            elif kind == "metadata":
                if name not in metadata_col_cache:
                    metadata_col_cache[name] = _load_metadata_values(
                        home, refs, name, messages
                    )
                raw_values = metadata_col_cache[name]
                target = _norm(feature["value"])
                exposure_values = [
                    None if raw is None else _norm(raw) == target for raw in raw_values
                ]
            else:
                if kind not in index_col_cache:
                    index_col_cache[kind] = _load_index_values(
                        home, refs, kind, messages
                    )
                raw_values = index_col_cache[kind]
                target = _norm(feature["value"])
                exposure_values = [
                    None if raw is None else _norm(raw) == target for raw in raw_values
                ]
            diagnostics.extend(f"{label}: {message}" for message in messages)
            exposure_cache[cache_key] = exposure_values
        exposure_values = exposure_cache[cache_key]

        for outcome in outcomes:
            test_name = str(outcome["name"])
            if not test_name:
                raise ResearchError("validation_error", "outcome needs a test_name")
            if test_name not in outcome_values:
                messages = []
                outcome_values[test_name] = _load_outcomes(
                    home, refs, test_name, messages
                )
                diagnostics.extend(
                    f"outcome {test_name}: {message}" for message in messages
                )
            values = outcome_values[test_name]
            known = [
                (exposure_value, outcome_value)
                for exposure_value, outcome_value in zip(
                    exposure_values, values, strict=True
                )
                if exposure_value is not None and outcome_value is not None
            ]
            a = sum(1 for ev, ov in known if ev and ov)
            b = sum(1 for ev, ov in known if ev and not ov)
            c = sum(1 for ev, ov in known if not ev and ov)
            d = sum(1 for ev, ov in known if not ev and not ov)
            stat = associate_counts(a, b, c, d)
            diagnostics.extend(
                f"{label} × {test_name}: {message}"
                for message in stat.diagnostics
            )
            rows.append(
                AssociationRow(
                    exposure=label,
                    exposure_kind=kind,
                    outcome=test_name,
                    table=stat.table,
                    odds_ratio=stat.odds_ratio,
                    ci_low=stat.ci_low,
                    ci_high=stat.ci_high,
                    p_value=stat.p_value,
                    n=stat.n,
                )
            )

    if multiple_testing != "none":
        adjusted = benjamini_hochberg([row.p_value for row in rows])
        for row, q_value in zip(rows, adjusted, strict=False):
            row.q_value = q_value
    if not any(row.n for row in rows):
        diagnostics.append("no strain has both exposure and usable outcome")
    return AssociationResult(
        scope=scope,
        spec={
            "cohort_id": spec.get("cohort_id", ""),
            "run_ids": spec.get("run_ids", []),
            "exposures": exposures,
            "outcomes": outcomes,
        },
        rows=rows,
        diagnostics=diagnostics,
    )
