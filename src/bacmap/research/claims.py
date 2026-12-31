"""P2 Claim 门：类型、证据等级、证据引用与措辞的一致性检查。

不是完整科学评审，只阻止最明显的越级：
- association 至少 E2；
- transmission 至少 E3，且需要可核验的时间/流行病学证据对象；
- causal 至少 E3，且需要已核验的成功 Experiment 或干预设计记录；
- mechanism 至少 E4，且需要已核验的功能实验证据对象；
- observation/association 的措辞不得直接写因果/机制/传播。
证据引用必须指向真实存在、同 Study、满足状态/Profile 与数据级别要求的对象；
自报的 `design`/`functional` 字符串或布尔值本身不能通过门。
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bacmap.research.models import Claim, ClaimType, EvidenceLevel

_RANK = {
    EvidenceLevel.E0: 0,
    EvidenceLevel.E1: 1,
    EvidenceLevel.E2: 2,
    EvidenceLevel.E3: 3,
    EvidenceLevel.E4: 4,
}

_CAUSAL_ASCII_RE = re.compile(
    r"(?<![A-Za-z])(?:cause|causes|caused|causing|causal|causally|causation)(?![A-Za-z])",
    re.IGNORECASE,
)
_MECHANISM_ASCII_RE = re.compile(
    r"(?<![A-Za-z])(?:mechanism|mechanistic|mediate|mediates|mediated|mediating"
    r"|drive|drives|driven|driving)(?![A-Za-z])",
    re.IGNORECASE,
)
_TRANSMISSION_ASCII_RE = re.compile(
    r"(?<![A-Za-z])(?:transmit|transmits|transmitted|transmitting|transmission)(?![A-Za-z])",
    re.IGNORECASE,
)
_CAUSAL_CJK = ("导致", "因果", "引起")
_MECHANISM_CJK = ("介导", "机制", "驱动")
_TRANSMISSION_CJK = ("传播", "传给")
_DESIGNS = {"experimental", "interventional", "natural_experiment"}


def _finite_nonneg_int(value: object) -> int | None:
    """Return a non-negative integer for finite non-bool numeric inputs, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
        if not math.isfinite(parsed) or parsed < 0:
            return None
        return int(parsed)
    return None


def _table_positive_total(table: object) -> int:
    """Sum strictly non-negative finite non-bool cell counts; return 0 on invalid cells."""
    if not isinstance(table, dict):
        return 0
    total = 0
    for value in table.values():
        cell = _finite_nonneg_int(value)
        if cell is None:
            return 0
        total += cell
    return total


@dataclass(frozen=True)
class EvidenceRefs:
    study_id: str
    hotspot_id: str
    report_ids: tuple[str, ...]
    report_sha256: str
    session_ids: tuple[str, ...]
    experiment_ids: tuple[str, ...]
    plan_ids: tuple[str, ...]
    run_ids: tuple[str, ...]
    promotion_study_id: str
    cohort_ids: tuple[str, ...] = ()


def _parse_data_class_value(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str):
        text = value.strip().upper()
        if text.startswith("D") and text[1:].isdigit():
            return int(text[1:])
        if text.isdigit():
            return int(text)
    return 0


def _inline_evidence_data_class(evidence: dict[str, Any] | None) -> int:
    """Return max ADR-16 DataClass implied by inline claim evidence payloads."""
    from bacmap.research.store import (
        SENSITIVE_METADATA_FIELDS,
        required_metadata_data_class,
    )

    if not isinstance(evidence, dict):
        return 0
    max_class = _parse_data_class_value(evidence.get("data_class"))
    max_class = max(max_class, required_metadata_data_class(evidence.get("spec")))
    raw_session = evidence.get("session")
    if isinstance(raw_session, dict):
        max_class = max(max_class, _parse_data_class_value(raw_session.get("data_class")))
    raw_result = evidence.get("result")
    if isinstance(raw_result, dict):
        max_class = max(max_class, _parse_data_class_value(raw_result.get("data_class")))
        max_class = max(max_class, required_metadata_data_class(raw_result.get("spec")))
        rows = raw_result.get("rows")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if str(row.get("exposure_kind") or "").strip().casefold() != "metadata":
                    continue
                raw_exp = str(row.get("exposure") or row.get("name") or "")
                field = raw_exp.split("=", 1)[0].strip().casefold()
                if field in SENSITIVE_METADATA_FIELDS:
                    max_class = max(max_class, 4)
    return max_class


def _id_list(value: Any) -> list[str]:
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if isinstance(item, bool):
                continue
            if isinstance(item, (str, int)):
                text = str(item).strip()
                if text:
                    out.append(text)
        return list(dict.fromkeys(out))
    return []


def extract_evidence_refs(evidence: dict[str, Any] | None) -> EvidenceRefs:
    raw = evidence if isinstance(evidence, dict) else {}
    promotion = raw.get("promotion")
    promotion_study_id = ""
    if isinstance(promotion, dict):
        promotion_study_id = str(promotion.get("study_id") or "").strip()
    session_ids = _id_list(raw.get("session_id")) + _id_list(raw.get("session_ids"))
    report_ids = (
        _id_list(raw.get("report_id"))
        + _id_list(raw.get("report_ids"))
        + _id_list(raw.get("hotspot_report_id"))
        + _id_list(raw.get("hotspot_report_ids"))
    )
    experiment_ids = (
        _id_list(raw.get("experiment_id"))
        + _id_list(raw.get("experiment_ids"))
        + _id_list(raw.get("functional_experiment_id"))
        + _id_list(raw.get("functional_experiment_ids"))
        + _id_list(raw.get("interventional_experiment_id"))
        + _id_list(raw.get("interventional_experiment_ids"))
    )
    plan_ids = _id_list(raw.get("plan_id")) + _id_list(raw.get("plan_ids"))
    run_ids = _id_list(raw.get("run_id")) + _id_list(raw.get("run_ids"))
    cohort_ids = _id_list(raw.get("cohort_id")) + _id_list(raw.get("cohort_ids"))
    raw_spec = raw.get("spec")
    if isinstance(raw_spec, dict):
        cohort_ids.extend(_id_list(raw_spec.get("cohort_id")))
    raw_result = raw.get("result")
    if isinstance(raw_result, dict):
        raw_scope = raw_result.get("scope")
        if isinstance(raw_scope, dict):
            cohort_ids.extend(_id_list(raw_scope.get("cohort_id")))
        raw_res_spec = raw_result.get("spec")
        if isinstance(raw_res_spec, dict):
            cohort_ids.extend(_id_list(raw_res_spec.get("cohort_id")))
    return EvidenceRefs(
        study_id=str(raw.get("study_id") or "").strip(),
        hotspot_id=str(raw.get("hotspot_id") or "").strip(),
        report_ids=tuple(dict.fromkeys(report_ids)),
        report_sha256=str(raw.get("report_sha256") or "").strip(),
        session_ids=tuple(dict.fromkeys(session_ids)),
        experiment_ids=tuple(dict.fromkeys(experiment_ids)),
        plan_ids=tuple(dict.fromkeys(plan_ids)),
        run_ids=tuple(dict.fromkeys(run_ids)),
        promotion_study_id=promotion_study_id,
        cohort_ids=tuple(dict.fromkeys(cohort_ids)),
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def session_effective_data_class(  # noqa: C901 — recursive object lookup
    home: Path | str,
    session: Any,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Max data class of a session and its referenced Study/Cohort/Plan objects."""
    from bacmap.research.service import _required_metadata_data_class
    from bacmap.research.store import ResearchObjectStore

    home_path = Path(home)
    max_class = int(getattr(session, "data_class", 2))
    study_ids: set[str] = set()
    cohort_ids: set[str] = set()
    plan_ids: set[str] = set()
    session_study = str(getattr(session, "study_id", "") or "").strip()
    if session_study:
        study_ids.add(session_study)
    for attr in ("cohort_id", "plan_id"):
        value = str(getattr(session, attr, "") or "").strip()
        if not value:
            continue
        if attr == "cohort_id":
            cohort_ids.add(value)
        else:
            plan_ids.add(value)
    payload = getattr(session, "payload", None)
    payload_dict = payload if isinstance(payload, dict) else {}
    spec = payload_dict.get("spec")
    if isinstance(spec, dict):
        max_class = max(max_class, _required_metadata_data_class(spec))
        spec_study = str(spec.get("study_id") or "").strip()
        spec_cohort = str(spec.get("cohort_id") or "").strip()
        spec_plan = str(spec.get("plan_id") or "").strip()
        if spec_study:
            study_ids.add(spec_study)
        if spec_cohort:
            cohort_ids.add(spec_cohort)
        if spec_plan:
            plan_ids.add(spec_plan)
    raw_result = payload_dict.get("result")
    if isinstance(raw_result, dict):
        scope = raw_result.get("scope")
        if isinstance(scope, dict):
            scope_cohort = str(scope.get("cohort_id") or "").strip()
            if scope_cohort:
                cohort_ids.add(scope_cohort)
    if not (study_ids or cohort_ids or plan_ids):
        return max_class
    with ResearchObjectStore(home_path, conn=conn) as objects:
        for study_id in study_ids:
            try:
                study = objects.get_study(study_id)
            except KeyError:
                continue
            max_class = max(max_class, int(study.data_class))
        for cohort_id in cohort_ids:
            try:
                cohort = objects.get_cohort(cohort_id)
            except KeyError:
                continue
            try:
                study = objects.get_study(cohort.study_id)
            except KeyError:
                continue
            max_class = max(max_class, int(study.data_class))
        for plan_id in plan_ids:
            try:
                plan = objects.get_plan(plan_id)
            except KeyError:
                continue
            max_class = max(max_class, _required_metadata_data_class(plan.spec))
            try:
                plan_study = objects.get_study(plan.study_id)
            except KeyError:
                plan_study = None
            if plan_study is not None:
                max_class = max(max_class, int(plan_study.data_class))
            try:
                cohort = objects.get_cohort(plan.cohort_id)
            except KeyError:
                continue
            try:
                cohort_study = objects.get_study(cohort.study_id)
            except KeyError:
                continue
            max_class = max(max_class, int(cohort_study.data_class))
    return max_class


def _load_verified_report(
    home: Path,
    report_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> tuple[Any, str]:
    """Load one hotspot report and verify its recorded SHA256 against the file."""
    from bacmap.research.hotspots import HotspotStore
    from bacmap.research.store import safe_confined_path, safe_entity_root

    with HotspotStore(home, conn=conn) as hs:
        report = hs.get_report(report_id)
    hotspots_dir = home / "research" / "hotspots"
    if hotspots_dir.is_symlink():
        raise KeyError("hotspot report file is missing or outside the reports root")
    try:
        hotspot_root = safe_entity_root(
            hotspots_dir, report.hotspot_id, "hotspot", anchor=home
        )
        path = safe_confined_path(
            hotspot_root,
            report.path,
            unres_root=hotspots_dir / report.hotspot_id,
            label="hotspot report",
        )
    except ValueError as exc:
        raise KeyError(
            "hotspot report file is missing or outside the reports root"
        ) from exc
    if not path.is_file():
        raise KeyError("hotspot report file is missing or outside the reports root")
    text = path.read_text(encoding="utf-8")
    actual = _sha256_text(text)
    if not report.sha256 or actual != str(report.sha256):
        raise ValueError(
            f"hotspot report {report_id} sha256 mismatch: recorded "
            f"{report.sha256} actual {actual}"
        )
    return report, actual


def validate_evidence_references(  # noqa: C901 — evidence graph validation
    home: Path | str,
    study: Any,
    evidence: dict[str, Any] | None,
    *,
    conn: sqlite3.Connection | None = None,
) -> EvidenceRefs:
    """Validate every reference declared in free-form Claim evidence.

    Raises ValueError on missing objects, cross-Study/cross-data-class references,
    open-test/unreviewed sessions, tampered reports, or hotspot Study ownership
    mismatches.  Returns the parsed references for callers that need them.
    """
    from bacmap.research.store import ResearchObjectStore, ResearchStore
    from bacmap.store import runs as runs_store

    home_path = Path(home)
    refs = extract_evidence_refs(evidence)
    study_id = str(study.study_id)
    study_class = int(study.data_class)
    if refs.study_id and refs.study_id != study_id:
        raise ValueError(
            f"evidence study_id {refs.study_id} does not match claim study {study_id}"
        )
    if refs.promotion_study_id and refs.promotion_study_id != study_id:
        raise ValueError(
            f"evidence promotion study {refs.promotion_study_id} does not match "
            f"claim study {study_id}"
        )
    inline_dc = _inline_evidence_data_class(evidence)
    if inline_dc > study_class:
        raise ValueError(
            f"evidence data_class=D{inline_dc} exceeds study data_class=D{study_class}"
        )

    for run_id in refs.run_ids:
        if runs_store.read_run(run_id, home_path / "runs.sqlite") is None:
            raise ValueError(f"evidence run {run_id} does not exist")

    with ResearchObjectStore(home_path, conn=conn) as objects:
        shared_conn = objects._conn
        for cohort_id in refs.cohort_ids:
            try:
                cohort = objects.get_cohort(cohort_id)
            except KeyError as exc:
                raise ValueError(f"evidence cohort {cohort_id} does not exist") from exc
            if cohort.study_id != study_id:
                raise ValueError(
                    f"evidence cohort {cohort_id} belongs to study {cohort.study_id}, "
                    f"not {study_id}"
                )
        for plan_id in refs.plan_ids:
            try:
                plan = objects.get_plan(plan_id)
            except KeyError as exc:
                raise ValueError(f"evidence plan {plan_id} does not exist") from exc
            if plan.study_id != study_id:
                raise ValueError(
                    f"evidence plan {plan_id} belongs to study {plan.study_id}, "
                    f"not {study_id}"
                )
        for experiment_id in refs.experiment_ids:
            try:
                experiment = objects.get_experiment(experiment_id)
            except KeyError as exc:
                raise ValueError(
                    f"evidence experiment {experiment_id} does not exist"
                ) from exc
            if experiment.study_id != study_id:
                raise ValueError(
                    f"evidence experiment {experiment_id} belongs to study "
                    f"{experiment.study_id}, not {study_id}"
                )

        with ResearchStore(home_path, conn=shared_conn) as research:
            for session_id in refs.session_ids:
                try:
                    session = research.get_session(session_id)
                except KeyError as exc:
                    raise ValueError(
                        f"evidence session {session_id} does not exist"
                    ) from exc
                if session.study_id != study_id:
                    raise ValueError(
                        f"evidence session {session_id} belongs to study "
                        f"{session.study_id or '(none)'}, not {study_id}"
                    )
                if session.profile.value == "open-test" or session.status.value in {
                    "complete_test",
                }:
                    raise ValueError(
                        f"evidence session {session_id} is open-test/TEST/UNVERIFIED "
                        "and cannot support a claim"
                    )
                if session.status.value != "reviewed":
                    raise ValueError(
                        f"evidence session {session_id} is {session.status.value}; "
                        "review the session before citing it in a claim"
                    )
                effective_class = session_effective_data_class(
                    home_path, session, conn=shared_conn
                )
                if effective_class > study_class:
                    raise ValueError(
                        f"evidence session {session_id} data_class=D{effective_class} "
                        f"exceeds study data_class=D{study_class}"
                    )
                stat = research.get_stat(session_id)
                if stat is not None:
                    stat_n = _finite_nonneg_int(stat.n)
                    table_total = _table_positive_total(stat.table)
                    if stat_n is None or stat_n <= 0 or table_total <= 0:
                        raise ValueError(
                            f"evidence session {session_id} has no analyzable evidence "
                            f"(n={stat.n})"
                        )
                else:
                    raw_result = (
                        session.payload.get("result")
                        if isinstance(session.payload, dict)
                        else None
                    )
                    rows = (
                        raw_result.get("rows")
                        if isinstance(raw_result, dict)
                        else None
                    )

                    def _row_usable(row: object) -> bool:
                        if not isinstance(row, dict):
                            return False
                        count = _finite_nonneg_int(row.get("n"))
                        if count is None or count <= 0:
                            return False
                        return _table_positive_total(row.get("table")) > 0

                    usable = isinstance(rows, list) and any(
                        _row_usable(row) for row in rows
                    )
                    if not usable:
                        raise ValueError(
                            f"evidence session {session_id} has no analyzable evidence"
                        )

        if refs.report_ids:
            from bacmap.research.hotspots import HotspotStore

            with HotspotStore(home_path, conn=shared_conn) as hs:
                for report_id in refs.report_ids:
                    try:
                        report, actual = _load_verified_report(
                            home_path, report_id, conn=shared_conn
                        )
                    except KeyError as exc:
                        raise ValueError(
                            f"evidence report {report_id} does not exist"
                        ) from exc
                    if refs.hotspot_id and report.hotspot_id != refs.hotspot_id:
                        raise ValueError(
                            f"evidence report {report_id} belongs to hotspot "
                            f"{report.hotspot_id}, not {refs.hotspot_id}"
                        )
                    if refs.report_sha256 and refs.report_sha256 != actual:
                        raise ValueError(
                            f"evidence report_sha256 for {report_id} does not match "
                            f"the report ({actual})"
                        )
                    promotion = hs.latest_promotion(report.hotspot_id)
                    promoted_study = str(promotion.get("study_id") or "")
                    if promoted_study and promoted_study != study_id:
                        raise ValueError(
                            f"hotspot {report.hotspot_id} is promoted to study "
                            f"{promoted_study}, not claim study {study_id}"
                        )
        elif refs.hotspot_id:
            from bacmap.research.hotspots import HotspotStore

            with HotspotStore(home_path, conn=shared_conn) as hs:
                try:
                    hs.get_hotspot(refs.hotspot_id)
                except KeyError as exc:
                    raise ValueError(
                        f"evidence hotspot {refs.hotspot_id} does not exist"
                    ) from exc
                promotion = hs.latest_promotion(refs.hotspot_id)
            promoted_study = str(promotion.get("study_id") or "")
            if promoted_study and promoted_study != study_id:
                raise ValueError(
                    f"hotspot {refs.hotspot_id} is promoted to study {promoted_study}, "
                    f"not claim study {study_id}"
                )
    return refs


def claim_max_data_class(  # noqa: C901
    home: Path | str,
    claim: Claim,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Effective maximum data class across the claim's Study and evidence graph."""
    from bacmap.research.hotspots import HotspotStore
    from bacmap.research.store import (
        ResearchObjectStore,
        ResearchStore,
        required_metadata_data_class,
    )

    home_path = Path(home)
    raw_evidence = claim.evidence if isinstance(claim.evidence, dict) else {}
    refs = extract_evidence_refs(raw_evidence)
    with ResearchObjectStore(home_path, conn=conn) as objects:
        shared_conn = objects._conn
        study = objects.get_study(claim.study_id)
        max_class = max(int(study.data_class), _inline_evidence_data_class(raw_evidence))
        for ref_study_id in (refs.study_id, refs.promotion_study_id):
            if ref_study_id and ref_study_id != claim.study_id:
                try:
                    other = objects.get_study(ref_study_id)
                    max_class = max(max_class, int(other.data_class))
                except KeyError:
                    pass
        for cohort_id in refs.cohort_ids:
            try:
                cohort = objects.get_cohort(cohort_id)
            except KeyError:
                continue
            if cohort.study_id != claim.study_id:
                try:
                    other = objects.get_study(cohort.study_id)
                    max_class = max(max_class, int(other.data_class))
                except KeyError:
                    pass
        plan_ids_to_check: list[str] = list(refs.plan_ids)
        for experiment_id in refs.experiment_ids:
            try:
                experiment = objects.get_experiment(experiment_id)
            except KeyError:
                continue
            if experiment.study_id != claim.study_id:
                try:
                    other = objects.get_study(experiment.study_id)
                    max_class = max(max_class, int(other.data_class))
                except KeyError:
                    pass
            if experiment.plan_id:
                plan_ids_to_check.append(experiment.plan_id)
        for plan_id in dict.fromkeys(plan_ids_to_check):
            try:
                plan = objects.get_plan(plan_id)
            except KeyError:
                continue
            max_class = max(max_class, required_metadata_data_class(plan.spec))
            if plan.study_id != claim.study_id:
                try:
                    other = objects.get_study(plan.study_id)
                    max_class = max(max_class, int(other.data_class))
                except KeyError:
                    pass
            try:
                cohort = objects.get_cohort(plan.cohort_id)
                if cohort.study_id != claim.study_id:
                    other = objects.get_study(cohort.study_id)
                    max_class = max(max_class, int(other.data_class))
            except KeyError:
                pass
        with ResearchStore(home_path, conn=shared_conn) as research:
            for session_id in refs.session_ids:
                try:
                    session = research.get_session(session_id)
                except KeyError:
                    continue
                max_class = max(
                    max_class,
                    session_effective_data_class(
                        home_path, session, conn=shared_conn
                    ),
                )
                if session.study_id and session.study_id != claim.study_id:
                    try:
                        other = objects.get_study(session.study_id)
                        max_class = max(max_class, int(other.data_class))
                    except KeyError:
                        pass
        if refs.report_ids or refs.hotspot_id:
            with HotspotStore(home_path, conn=shared_conn) as hs:
                hotspots = set()
                for report_id in refs.report_ids:
                    try:
                        hotspots.add(hs.get_report(report_id).hotspot_id)
                    except KeyError:
                        continue
                if refs.hotspot_id:
                    hotspots.add(refs.hotspot_id)
                for hotspot_id in hotspots:
                    promotion = hs.latest_promotion(hotspot_id or "")
                    promoted_study = str(promotion.get("study_id") or "")
                    if promoted_study and promoted_study != claim.study_id:
                        try:
                            other = objects.get_study(promoted_study)
                            max_class = max(max_class, int(other.data_class))
                        except KeyError:
                            pass
    return max_class


def _invoke_claim_max_data_class(
    home: Path | str,
    claim: Claim,
    conn: sqlite3.Connection | None,
) -> int:
    if claim_max_data_class is _DEFAULT_CLAIM_MAX_DATA_CLASS:
        return _DEFAULT_CLAIM_MAX_DATA_CLASS(home, claim, conn=conn)
    if "conn" in inspect.signature(claim_max_data_class).parameters:
        return claim_max_data_class(home, claim, conn=conn)
    return claim_max_data_class(home, claim)


_DEFAULT_CLAIM_MAX_DATA_CLASS = claim_max_data_class


def _plan_effective_data_class(
    objects: Any,
    plan: Any,
    *,
    required_metadata_data_class: Any,
) -> int:
    max_dc = required_metadata_data_class(plan.spec)
    cohort_ids: list[str] = []
    if getattr(plan, "cohort_id", ""):
        cohort_ids.append(str(plan.cohort_id))
    spec = getattr(plan, "spec", None)
    if isinstance(spec, dict):
        spec_study = str(spec.get("study_id") or "").strip()
        if spec_study:
            with contextlib.suppress(KeyError):
                max_dc = max(max_dc, int(objects.get_study(spec_study).data_class))
        spec_cohort = str(spec.get("cohort_id") or "").strip()
        if spec_cohort:
            cohort_ids.append(spec_cohort)
    plan_study_id = str(getattr(plan, "study_id", "") or "").strip()
    if plan_study_id:
        with contextlib.suppress(KeyError):
            max_dc = max(max_dc, int(objects.get_study(plan_study_id).data_class))
    for cohort_id in dict.fromkeys(cohort_ids):
        try:
            cohort = objects.get_cohort(cohort_id)
            cohort_study = objects.get_study(cohort.study_id)
        except KeyError:
            continue
        max_dc = max(max_dc, int(cohort_study.data_class))
    return max_dc


def validate_study_export_allowed(  # noqa: C901 — full ADR-16 study graph guard
    home: Path | str,
    study_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    """Fail-closed D0-D2 guard over a Study, all its plans, experiments, sessions and claims."""
    from bacmap.research.store import (
        ResearchObjectStore,
        ResearchStore,
        required_metadata_data_class,
    )

    home_path = Path(home)
    with ResearchObjectStore(home_path, conn=conn) as objects:
        shared_conn = objects._conn
        try:
            study = objects.get_study(study_id)
        except KeyError as exc:
            raise ValueError(f"no such study: {study_id}") from exc
        if int(study.data_class) > 2:
            raise ValueError(
                f"study {study_id} data_class=D{study.data_class} exceeds D2; "
                "submission packages are limited to D0-D2"
            )
        checked_plans: set[str] = set()
        for plan in objects.list_plans(study_id, limit=None):
            checked_plans.add(plan.plan_id)
            plan_dc = _plan_effective_data_class(
                objects, plan, required_metadata_data_class=required_metadata_data_class
            )
            if plan_dc > 2:
                raise ValueError(
                    f"plan {plan.plan_id} requires data_class=D{plan_dc} "
                    "exceeds D2; submission packages are limited to D0-D2"
                )
        for experiment in objects.list_experiments(study_id, limit=None):
            if not experiment.plan_id or experiment.plan_id in checked_plans:
                continue
            checked_plans.add(experiment.plan_id)
            try:
                exp_plan = objects.get_plan(experiment.plan_id)
            except KeyError:
                continue
            exp_plan_dc = _plan_effective_data_class(
                objects,
                exp_plan,
                required_metadata_data_class=required_metadata_data_class,
            )
            if exp_plan_dc > 2:
                raise ValueError(
                    f"experiment {experiment.experiment_id} plan {experiment.plan_id} "
                    f"requires data_class=D{exp_plan_dc} exceeds D2; "
                    "submission packages are limited to D0-D2"
                )
        sessions = objects.list_sessions_by_study(study_id, limit=None)
        session_dc_cache: dict[str, int] = {}
        for session in sessions:
            effective_class = session_effective_data_class(
                home_path, session, conn=shared_conn
            )
            session_dc_cache[session.session_id] = effective_class
            if effective_class > 2:
                raise ValueError(
                    f"session {session.session_id} data_class=D{effective_class} "
                    "exceeds D2; submission packages are limited to D0-D2"
                )
        claims = objects.list_claims(study_id, limit=None)
        with ResearchStore(home_path, conn=shared_conn) as research:
            for claim in claims:
                refs = extract_evidence_refs(claim.evidence)
                for session_id in refs.session_ids:
                    if session_id in session_dc_cache:
                        linked_class = session_dc_cache[session_id]
                    else:
                        try:
                            linked = research.get_session(session_id)
                        except KeyError:
                            continue
                        linked_class = session_effective_data_class(
                            home_path, linked, conn=shared_conn
                        )
                        session_dc_cache[session_id] = linked_class
                    if linked_class > 2:
                        raise ValueError(
                            f"claim {claim.claim_id} references session {session_id} "
                            f"data_class=D{linked_class} exceeds D2; "
                            "submission packages are limited to D0-D2"
                        )
                max_class = _invoke_claim_max_data_class(
                    home_path, claim, shared_conn
                )
                if max_class > 2:
                    raise ValueError(
                        f"claim {claim.claim_id} evidence data_class=D{max_class} "
                        "exceeds D2; submission packages are limited to D0-D2"
                    )


def _verified_referenced_objects(  # noqa: C901 — reference graph walk
    home: Path | str,
    claim: Claim,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, list[Any]]:
    from bacmap.research.store import ResearchObjectStore, ResearchStore
    from bacmap.store import runs as runs_store

    home_path = Path(home)
    refs = extract_evidence_refs(claim.evidence)
    found: dict[str, list[Any]] = {
        "sessions": [],
        "experiments": [],
        "plans": [],
        "runs": [],
        "reports": [],
    }
    with ResearchObjectStore(home_path, conn=conn) as objects:
        shared_conn = objects._conn
        for plan_id in refs.plan_ids:
            try:
                plan = objects.get_plan(plan_id)
            except KeyError:
                continue
            if plan.study_id == claim.study_id:
                found["plans"].append(plan)
                for experiment in objects.list_experiments(
                    plan_id=plan.plan_id, limit=None
                ):
                    if experiment.study_id == claim.study_id:
                        found["experiments"].append(experiment)
        for experiment_id in refs.experiment_ids:
            try:
                experiment = objects.get_experiment(experiment_id)
            except KeyError:
                continue
            if experiment.study_id == claim.study_id:
                found["experiments"].append(experiment)
        with ResearchStore(home_path, conn=shared_conn) as research:
            for session_id in refs.session_ids:
                try:
                    session = research.get_session(session_id)
                except KeyError:
                    continue
                if session.study_id == claim.study_id:
                    found["sessions"].append(session)
                    if session.plan_id:
                        try:
                            session_plan = objects.get_plan(session.plan_id)
                        except KeyError:
                            session_plan = None
                        if (
                            session_plan is not None
                            and session_plan.study_id == claim.study_id
                        ):
                            found["plans"].append(session_plan)
                            for experiment in objects.list_experiments(
                                plan_id=session_plan.plan_id, limit=None
                            ):
                                if experiment.study_id == claim.study_id:
                                    found["experiments"].append(experiment)
        for report_id in refs.report_ids:
            try:
                report, _actual = _load_verified_report(
                    home_path, report_id, conn=shared_conn
                )
            except (KeyError, ValueError):
                continue
            found["reports"].append(report)
    for run_id in refs.run_ids:
        run = runs_store.read_run(run_id, home_path / "runs.sqlite")
        if run is not None:
            found["runs"].append(run)
    return found


def _has_success_experiment(
    home: Path | str,
    claim: Claim,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    found = _verified_referenced_objects(home, claim, conn=conn)
    return any(
        experiment.study_id == claim.study_id
        and experiment.status.value == "success"
        for experiment in found["experiments"]
    )


def _has_interventional_design(
    home: Path | str,
    claim: Claim,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    found = _verified_referenced_objects(home, claim, conn=conn)
    if any(
        experiment.study_id == claim.study_id
        and experiment.status.value == "success"
        for experiment in found["experiments"]
    ):
        return True
    for plan in found["plans"]:
        if getattr(plan.status, "value", "") != "frozen":
            continue
        design = str((plan.spec or {}).get("design") or "").casefold()
        if design in _DESIGNS:
            return True
    return False


def validate_claim(
    claim: Claim,
    decision: str,
    *,
    home: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> None:
    """在 support/approve 前检查；challenge/reject 不要求证据等级。"""
    from bacmap.config import debug_mode

    if debug_mode():
        return
    if decision not in {"support", "approve"}:
        return
    if home is not None:
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(home, conn=conn) as store:
            shared_conn = store._conn
            try:
                study = store.get_study(claim.study_id)
            except KeyError as exc:
                raise ValueError(f"claim study {claim.study_id} does not exist") from exc
            validate_evidence_references(
                home, study, claim.evidence, conn=shared_conn
            )
            if decision == "approve":
                max_dc = _invoke_claim_max_data_class(home, claim, shared_conn)
                if max_dc > 2:
                    raise ValueError(
                        f"ADR-16 violation: claim evidence reaches D{max_dc}; "
                        "approved claims may reference at most D2 evidence"
                    )
            _validate_level(claim, home, conn=shared_conn)
    else:
        _validate_level(claim, None)
    _validate_wording(claim)


def _validate_level(
    claim: Claim,
    home: Path | str | None,
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    level = _RANK[claim.evidence_level]
    if claim.claim_type is ClaimType.ASSOCIATION and level < _RANK[EvidenceLevel.E2]:
        raise ValueError("association claim requires evidence level >= E2")
    if claim.claim_type is ClaimType.TRANSMISSION:
        if level < _RANK[EvidenceLevel.E3]:
            raise ValueError("transmission claim requires evidence level >= E3")
        temporal = claim.evidence.get("temporal")
        epidemiological = claim.evidence.get("epidemiological")
        if not (temporal and epidemiological):
            raise ValueError(
                "transmission claim requires temporal and epidemiological evidence"
            )
        if home is None:
            raise ValueError(
                "transmission claim requires verified temporal/epidemiological "
                "evidence objects"
            )
        found = _verified_referenced_objects(home, claim, conn=conn)
        if not any(
            found[key]
            for key in ("sessions", "experiments", "plans", "reports")
        ):
            raise ValueError(
                "transmission claim requires verified temporal/epidemiological "
                "evidence objects, not self-asserted flags"
            )
    if claim.claim_type is ClaimType.CAUSAL:
        if level < _RANK[EvidenceLevel.E3]:
            raise ValueError("causal claim requires evidence level >= E3")
        if home is None or not _has_interventional_design(home, claim, conn=conn):
            raise ValueError(
                "causal claim requires a verified successful experiment or frozen "
                "experimental/interventional design object"
            )
    if claim.claim_type is ClaimType.MECHANISM:
        if level < _RANK[EvidenceLevel.E4]:
            raise ValueError("mechanism claim requires evidence level E4")
        if home is None or not _has_success_experiment(home, claim, conn=conn):
            raise ValueError(
                "mechanism claim requires verified functional experimental evidence"
            )


def _validate_wording(claim: Claim) -> None:
    text = claim.wording
    if claim.claim_type in {ClaimType.OBSERVATION, ClaimType.ASSOCIATION}:
        if _CAUSAL_ASCII_RE.search(text) or any(w in text for w in _CAUSAL_CJK):
            raise ValueError("association wording uses causal language")
        if _MECHANISM_ASCII_RE.search(text) or any(w in text for w in _MECHANISM_CJK):
            raise ValueError("association wording uses mechanism language")
        if _TRANSMISSION_ASCII_RE.search(text) or any(
            w in text for w in _TRANSMISSION_CJK
        ):
            raise ValueError(
                f"{claim.claim_type.value} wording uses transmission language"
            )
