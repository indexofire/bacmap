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

import hashlib
import re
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
    r"\b(?:cause|causes|caused|causing|causal|causally|causation)\b", re.IGNORECASE
)
_MECHANISM_ASCII_RE = re.compile(
    r"\b(?:mechanism|mechanistic|mediate|mediates|mediated|mediating|drive|drives|driven|driving)\b",
    re.IGNORECASE,
)
_TRANSMISSION_ASCII_RE = re.compile(
    r"\b(?:transmit|transmits|transmitted|transmitting|transmission)\b",
    re.IGNORECASE,
)
_CAUSAL_CJK = ("导致", "因果", "引起")
_MECHANISM_CJK = ("介导", "机制", "驱动")
_TRANSMISSION_CJK = ("传播", "传给")
_DESIGNS = {"experimental", "interventional", "natural_experiment"}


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
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def session_effective_data_class(  # noqa: C901 — recursive object lookup
    home: Path | str, session: Any
) -> int:
    """Max data class of a session and its referenced Study/Cohort/Plan objects."""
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
        from bacmap.research.service import _required_metadata_data_class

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
    with ResearchObjectStore(home_path) as objects:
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


def _load_verified_report(home: Path, report_id: str) -> tuple[Any, str]:
    """Load one hotspot report and verify its recorded SHA256 against the file."""
    from bacmap.research.hotspot_report import read_hotspot_report
    from bacmap.research.hotspots import HotspotStore

    with HotspotStore(home) as hs:
        report_row = hs.get_report(report_id)
        hotspot_id = report_row.hotspot_id
    report, _path, text = read_hotspot_report(home, hotspot_id, report_id)
    actual = _sha256_text(text)
    if actual != str(report.sha256 or ""):
        raise ValueError(
            f"hotspot report {report_id} sha256 mismatch: recorded "
            f"{report.sha256} actual {actual}"
        )
    return report, actual


def validate_evidence_references(  # noqa: C901 — evidence graph validation
    home: Path | str,
    study: Any,
    evidence: dict[str, Any] | None,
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

    with ResearchObjectStore(home_path) as objects:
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

    for run_id in refs.run_ids:
        if runs_store.read_run(run_id, home_path / "runs.sqlite") is None:
            raise ValueError(f"evidence run {run_id} does not exist")

    with ResearchStore(home_path) as research:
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
            effective_class = session_effective_data_class(home_path, session)
            if effective_class > study_class:
                raise ValueError(
                    f"evidence session {session_id} data_class=D{effective_class} "
                    f"exceeds study data_class=D{study_class}"
                )
            stat = research.get_stat(session_id)
            if stat is not None:
                table_total = sum(
                    int(value)
                    for value in stat.table.values()
                    if isinstance(value, (int, float))
                )
                if int(stat.n) <= 0 or table_total <= 0:
                    raise ValueError(
                        f"evidence session {session_id} has no analyzable evidence "
                        f"(n={stat.n})"
                    )
            else:
                raw_result = session.payload.get("result") if isinstance(
                    session.payload, dict
                ) else None
                rows = raw_result.get("rows") if isinstance(raw_result, dict) else None

                def _row_usable(row: object) -> bool:
                    if not isinstance(row, dict):
                        return False
                    try:
                        count = int(row.get("n") or 0)
                    except (TypeError, ValueError):
                        return False
                    table = row.get("table")
                    total = 0
                    if isinstance(table, dict):
                        for value in table.values():
                            if isinstance(value, (int, float)):
                                total += int(value)
                    return count > 0 and total > 0

                usable = isinstance(rows, list) and any(
                    _row_usable(row) for row in rows
                )
                if not usable:
                    raise ValueError(
                        f"evidence session {session_id} has no analyzable evidence"
                    )

    if refs.report_ids:
        from bacmap.research.hotspots import HotspotStore

        with HotspotStore(home_path) as hs:
            for report_id in refs.report_ids:
                try:
                    report, actual = _load_verified_report(home_path, report_id)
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

        with HotspotStore(home_path) as hs:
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


def claim_max_data_class(home: Path | str, claim: Claim) -> int:  # noqa: C901
    """Effective maximum data class across the claim's Study and evidence graph."""
    from bacmap.research.hotspots import HotspotStore
    from bacmap.research.service import _required_metadata_data_class
    from bacmap.research.store import ResearchObjectStore, ResearchStore

    home_path = Path(home)
    refs = extract_evidence_refs(claim.evidence)
    with ResearchObjectStore(home_path) as objects:
        study = objects.get_study(claim.study_id)
        max_class = int(study.data_class)
        for ref_study_id in (refs.study_id, refs.promotion_study_id):
            if ref_study_id and ref_study_id != claim.study_id:
                try:
                    other = objects.get_study(ref_study_id)
                    max_class = max(max_class, int(other.data_class))
                except KeyError:
                    pass
        objects_map: dict[str, Any] = {}
        for plan_id in refs.plan_ids:
            try:
                plan = objects.get_plan(plan_id)
            except KeyError:
                continue
            objects_map[plan_id] = plan
            max_class = max(max_class, _required_metadata_data_class(plan.spec))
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
    with ResearchStore(home_path) as research:
        for session_id in refs.session_ids:
            try:
                session = research.get_session(session_id)
            except KeyError:
                continue
            max_class = max(max_class, session_effective_data_class(home_path, session))
            if session.study_id and session.study_id != claim.study_id:
                try:
                    with ResearchObjectStore(home_path) as objects:
                        other = objects.get_study(session.study_id)
                    max_class = max(max_class, int(other.data_class))
                except KeyError:
                    pass
    if refs.report_ids or refs.hotspot_id:
        with HotspotStore(home_path) as hs:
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
                        with ResearchObjectStore(home_path) as objects:
                            other = objects.get_study(promoted_study)
                        max_class = max(max_class, int(other.data_class))
                    except KeyError:
                        pass
    return max_class


def validate_study_export_allowed(home: Path | str, study_id: str) -> None:
    """Fail-closed D0-D2 guard over a Study, all its sessions and all claims."""
    from bacmap.research.store import ResearchObjectStore, ResearchStore

    home_path = Path(home)
    with ResearchObjectStore(home_path) as objects:
        try:
            study = objects.get_study(study_id)
        except KeyError as exc:
            raise ValueError(f"no such study: {study_id}") from exc
        if int(study.data_class) > 2:
            raise ValueError(
                f"study {study_id} data_class=D{study.data_class} exceeds D2; "
                "submission packages are limited to D0-D2"
            )
        sessions = objects.list_sessions_by_study(study_id, limit=None)
    for session in sessions:
        effective_class = session_effective_data_class(home_path, session)
        if effective_class > 2:
            raise ValueError(
                f"session {session.session_id} data_class=D{effective_class} "
                "exceeds D2; submission packages are limited to D0-D2"
            )
    with ResearchObjectStore(home_path) as objects:
        claims = objects.list_claims(study_id, limit=None)
    with ResearchStore(home_path) as research:
        for claim in claims:
            refs = extract_evidence_refs(claim.evidence)
            for session_id in refs.session_ids:
                try:
                    linked = research.get_session(session_id)
                except KeyError:
                    continue
                linked_class = session_effective_data_class(home_path, linked)
                if linked_class > 2:
                    raise ValueError(
                        f"claim {claim.claim_id} references session {session_id} "
                        f"data_class=D{linked_class} exceeds D2; "
                        "submission packages are limited to D0-D2"
                    )
            max_class = claim_max_data_class(home_path, claim)
            if max_class > 2:
                raise ValueError(
                    f"claim {claim.claim_id} evidence data_class=D{max_class} "
                    "exceeds D2; submission packages are limited to D0-D2"
                )


def _verified_referenced_objects(  # noqa: C901 — reference graph walk
    home: Path | str, claim: Claim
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
    with ResearchObjectStore(home_path) as objects:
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
    with ResearchStore(home_path) as research:
        for session_id in refs.session_ids:
            try:
                session = research.get_session(session_id)
            except KeyError:
                continue
            if session.study_id == claim.study_id:
                found["sessions"].append(session)
                if session.plan_id:
                    with ResearchObjectStore(home_path) as objects:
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
    for run_id in refs.run_ids:
        run = runs_store.read_run(run_id, home_path / "runs.sqlite")
        if run is not None:
            found["runs"].append(run)
    for report_id in refs.report_ids:
        try:
            report, _actual = _load_verified_report(home_path, report_id)
        except (KeyError, ValueError):
            continue
        found["reports"].append(report)
    return found


def _has_success_experiment(home: Path | str, claim: Claim) -> bool:
    found = _verified_referenced_objects(home, claim)
    return any(
        experiment.study_id == claim.study_id
        and experiment.status.value == "success"
        for experiment in found["experiments"]
    )


def _has_interventional_design(home: Path | str, claim: Claim) -> bool:
    if _has_success_experiment(home, claim):
        return True
    found = _verified_referenced_objects(home, claim)
    for plan in found["plans"]:
        if getattr(plan.status, "value", "") != "frozen":
            continue
        design = str((plan.spec or {}).get("design") or "").casefold()
        if design in _DESIGNS:
            return True
    return False


def validate_claim(
    claim: Claim, decision: str, *, home: Path | str | None = None
) -> None:
    """在 support/approve 前检查；challenge/reject 不要求证据等级。"""
    from bacmap.config import debug_mode

    if debug_mode():
        return
    if decision not in {"support", "approve"}:
        return
    if home is not None:
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(home) as store:
            try:
                study = store.get_study(claim.study_id)
            except KeyError as exc:
                raise ValueError(f"claim study {claim.study_id} does not exist") from exc
        validate_evidence_references(home, study, claim.evidence)
        if decision == "approve":
            max_dc = claim_max_data_class(home, claim)
            if max_dc > 2:
                raise ValueError(
                    f"ADR-16 violation: claim evidence reaches D{max_dc}; "
                    "approved claims may reference at most D2 evidence"
                )
    _validate_level(claim, home)
    _validate_wording(claim)


def _validate_level(claim: Claim, home: Path | str | None) -> None:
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
        found = _verified_referenced_objects(home, claim)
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
        if home is None or not _has_interventional_design(home, claim):
            raise ValueError(
                "causal claim requires a verified successful experiment or frozen "
                "experimental/interventional design object"
            )
    if claim.claim_type is ClaimType.MECHANISM:
        if level < _RANK[EvidenceLevel.E4]:
            raise ValueError("mechanism claim requires evidence level E4")
        if home is None or not _has_success_experiment(home, claim):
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
