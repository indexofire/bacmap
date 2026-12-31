"""Cohort snapshot hashing, red-QC member validation, and run-membership helpers."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bacmap.research._store_migrations import _hash
from bacmap.research.models import Cohort, CohortMember


def compute_plan_hash(
    study_id: str,
    cohort_id: str,
    cohort_snapshot_hash: str,
    spec: dict[str, Any],
) -> str:
    return _hash(
        {
            "study_id": study_id,
            "cohort_id": cohort_id,
            "cohort": cohort_snapshot_hash,
            "spec": spec,
        }
    )


def compute_cohort_snapshot_hash(
    study_id: str,
    rules: dict[str, Any],
    members: list[CohortMember | dict[str, object]],
) -> str:
    """Deterministic frozen cohort snapshot hash (members sorted, JSON-stable)."""
    dumped = [
        member.model_dump(mode="json")
        if isinstance(member, CohortMember)
        else dict(member)
        for member in members
    ]
    normalized = sorted(
        dumped,
        key=lambda m: (
            m.get("isolate_id", ""),
            m.get("dataset_id", ""),
            m.get("run_id", ""),
        ),
    )
    return _hash({"study_id": study_id, "rules": rules, "members": normalized})


def _run_identifier_set(home: Path, strain_ids: Sequence[str]) -> set[str]:
    """Batch-resolve every strain/isolate/specimen identifier present in a run."""
    cleaned = [str(sid or "").strip() for sid in strain_ids if str(sid or "").strip()]
    if not cleaned:
        return set()
    from bacmap.store.catalog import library_identities

    out: set[str] = set(cleaned)
    identities = library_identities(home, cleaned)
    for info in identities.values():
        for key in ("isolate_id", "specimen_id"):
            value = str(info.get(key) or "").strip()
            if value:
                out.add(value)
    return out


def _member_iso_ds(member: CohortMember | dict[str, Any]) -> tuple[str, str] | None:
    if isinstance(member, CohortMember):
        return (
            str(member.isolate_id or "").strip(),
            str(member.dataset_id or "").strip(),
        )
    if isinstance(member, dict):
        return (
            str(member.get("isolate_id") or "").strip(),
            str(member.get("dataset_id") or "").strip(),
        )
    return None


def _linked_libraries_by_isolate(
    home: Path, isolate_ids: set[str]
) -> dict[str, list[str]]:
    if not isolate_ids:
        return {}
    from bacmap.store.catalog import identity_index

    libs_by_isolate: dict[str, list[str]] = {}
    for sample_id, info in identity_index(home).items():
        linked_iso = str(info.get("isolate_id") or "").strip()
        if linked_iso and linked_iso in isolate_ids:
            libs_by_isolate.setdefault(linked_iso, []).append(sample_id)
    return libs_by_isolate


def red_cohort_member_ids(
    home: Path | str,
    members: Sequence[CohortMember | dict[str, Any]],
) -> list[str]:
    """Return sorted red-QC member identifiers for a cohort member list.

    Checks direct ``dataset_id`` and ``isolate_id`` matches against
    ``gom.sqlite::strain_genotype_index``, expands linked library IDs for
    isolate-only members via ``samples.tsv``, and resolves library-keyed
    members forward to their linked ``isolate_id`` so rows keyed by either
    library or isolate cannot slip past.
    """
    from bacmap.store.catalog import identity_index
    from bacmap.store.strain_index import red_strain_ids

    home_path = Path(home)
    parsed = [pair for m in members if (pair := _member_iso_ds(m)) is not None]
    if not parsed:
        return []
    isolate_only = {iso for iso, ds in parsed if iso and not ds}
    all_member_ids = {ident for iso, ds in parsed for ident in (iso, ds) if ident}
    if not all_member_ids:
        return []
    catalog_map = identity_index(home_path)
    libs_by_isolate: dict[str, list[str]] = {}
    iso_by_library: dict[str, str] = {}
    for sample_id, info in catalog_map.items():
        linked_iso = str(info.get("isolate_id") or "").strip()
        if not linked_iso:
            continue
        if sample_id in all_member_ids:
            iso_by_library[sample_id] = linked_iso
        if linked_iso in isolate_only:
            libs_by_isolate.setdefault(linked_iso, []).append(sample_id)
    candidates = (
        set(all_member_ids)
        | {lib for libs in libs_by_isolate.values() for lib in libs}
        | set(iso_by_library.values())
    )
    red_ids = red_strain_ids(home_path, candidates)
    if not red_ids:
        return []
    hits: set[str] = set()
    for iso, ds in parsed:
        ds_iso = iso_by_library.get(ds, "") if ds else ""
        iso_from_lib = iso_by_library.get(iso, "") if iso else ""
        if ds and (ds in red_ids or (ds_iso and ds_iso in red_ids)):
            hits.add(ds)
        if iso and (
            iso in red_ids
            or (iso_from_lib and iso_from_lib in red_ids)
            or (
                not ds
                and any(lib in red_ids for lib in libs_by_isolate.get(iso, ()))
            )
        ):
            hits.add(iso)
    return sorted(hits)


def cohort_member_ids(cohort: Cohort) -> set[str]:
    ids: set[str] = set()
    for member in cohort.members:
        for value in (member.isolate_id, member.dataset_id):
            text = str(value or "").strip()
            if text:
                ids.add(text)
    return ids


def cohort_run_ids(cohort: Cohort) -> set[str]:
    return {
        str(member.run_id).strip()
        for member in cohort.members
        if str(member.run_id or "").strip()
    }


def run_belongs_to_cohort(
    home: Path, cohort: Cohort, run_id: str, *, require_all_strains: bool = False
) -> bool:
    """Whether a run exists and lies within the frozen cohort member scope."""
    from bacmap.store import runs as runs_store

    home_path = Path(home)
    run = runs_store.read_run(run_id, home_path / "runs.sqlite")
    if run is None:
        return False
    member_ids = cohort_member_ids(cohort)
    if not require_all_strains and run_id in cohort_run_ids(cohort):
        return True
    if not run.strain_ids:
        return False
    unresolved: list[str] = []
    for raw_sid in run.strain_ids:
        sid = str(raw_sid or "").strip()
        if not sid:
            return False
        if sid not in member_ids:
            unresolved.append(sid)
    if not unresolved:
        return True
    from bacmap.store.catalog import library_identities

    identities = library_identities(home_path, unresolved)
    for sid in unresolved:
        info = identities.get(sid) or {}
        if not any(
            str(info.get(key) or "").strip() in member_ids
            for key in ("isolate_id", "specimen_id")
        ):
            return False
    return True
