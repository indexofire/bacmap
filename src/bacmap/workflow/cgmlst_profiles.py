"""Build cohort cgMLST allele profile TSV + failure metadata.

Per-sample ``typing/cgmlst.json`` files include failed / no-scheme stubs whose
``data[0]`` row has no ``allele_calls``.  Turning those into empty profiles
produced header-only or all-``-`` cohort rows and silently skewed missing-rate
reporting.  This helper keeps only profiles with allele loci, takes the loci
from the union of valid profiles, and records failed/corrupt samples in a
metadata JSON that ``generate_cgmlst_summary.py`` reports.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.utils import parse_cgmlst_profiles


def _clean_tsv_cell(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _failure_info_from_payload(payload: Any) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return "FAILED", "cgMLST JSON payload is not an object"
    rows = payload.get("data")
    row = (
        rows[0]
        if isinstance(rows, list) and rows and isinstance(rows[0], dict)
        else {}
    )
    status = str(row.get("status") or "FAILED")
    error = str(row.get("error") or "")
    if not error:
        error = f"no allele calls in cgMLST result (status={status})"
    return status, error


def _failure_info(text: str) -> tuple[str, str]:
    try:
        payload = json.loads(text)
    except ValueError:
        return "FAILED", "invalid or empty cgMLST JSON payload"
    return _failure_info_from_payload(payload)


def _row_error_status_from_payload(payload: Any) -> tuple[str, str] | None:
    if not isinstance(payload, dict):
        return "FAILED", "cgMLST JSON payload is not an object"
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "").strip().upper()
        err = str(row.get("error") or "").strip()
        if (status and status not in {"OK", "SUCCESS", "COMPLETE", "COMPLETED"}) or err:
            return status or "FAILED", err or f"cgMLST status={status or 'FAILED'}"
    return None


def _row_error_status(text: str) -> tuple[str, str] | None:
    """Return ``(status, error)`` if a JSON cgMLST payload explicitly failed."""
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except ValueError:
        return "FAILED", "invalid cgMLST JSON payload"
    return _row_error_status_from_payload(payload)


def _parse_entry_profiles(
    sample_id: str,
    path: Path,
) -> tuple[list[CgmlstProfile], dict[str, str] | None]:
    """Parse one per-sample cgMLST file once, returning ``(valid_profiles, failure_item)``."""
    try:
        text = Path(path).read_text(encoding="utf-8")
        stripped = text.lstrip()
        parsed_json: Any = None
        is_json = stripped.startswith("{")
        if is_json:
            try:
                parsed_json = json.loads(stripped)
            except ValueError:
                return [], {
                    "sample_id": sample_id,
                    "status": "FAILED",
                    "error": "invalid cgMLST JSON payload",
                }
            row_err = _row_error_status_from_payload(parsed_json)
            if row_err is not None:
                return [], {
                    "sample_id": sample_id,
                    "status": row_err[0],
                    "error": row_err[1],
                }
            parsed = parse_cgmlst_profiles(parsed_json)
        else:
            parsed = parse_cgmlst_profiles(text)
    except (OSError, ValueError) as exc:
        return [], {
            "sample_id": sample_id,
            "status": "FAILED",
            "error": f"{type(exc).__name__}: {exc}",
        }
    valid = [
        profile
        for profile in parsed
        if profile.n_total > 0 and profile.n_called > 0
    ]
    if not valid:
        status, error = (
            _failure_info_from_payload(parsed_json)
            if is_json
            else _failure_info(text)
        )
        return [], {"sample_id": sample_id, "status": status, "error": error}
    return valid, None


def _validate_cohort(
    profiles: list[tuple[str, CgmlstProfile]],
    failed: list[dict[str, str]],
    *,
    allow_degraded: bool,
) -> None:
    details = "; ".join(
        f"{item['sample_id']}: {item['status']} ({item['error']})"
        for item in failed
    )
    if not profiles:
        raise ValueError(
            "no valid cgMLST profiles in cohort" + (f" [{details}]" if details else "")
        )
    schemes = {p.scheme.strip() for _, p in profiles if p.scheme and p.scheme.strip()}
    missing_scheme = [
        sid or "<unnamed>"
        for sid, p in profiles
        if not (p.scheme and p.scheme.strip())
    ]
    if len(schemes) > 1:
        raise ValueError(
            f"cgMLST cohort contains heterogeneous schemes: {sorted(schemes)}"
        )
    if schemes and missing_scheme:
        raise ValueError(
            "cgMLST cohort mixes missing scheme with "
            f"{sorted(schemes)[0]!r}: {', '.join(missing_scheme)}"
        )
    if not allow_degraded:
        if len(profiles) < 2:
            raise ValueError(
                "cgMLST cohort requires at least 2 valid profiles, got "
                f"{len(profiles)}"
                + (f" [failed: {details}]" if details else "")
            )
        if failed:
            raise ValueError(
                f"cgMLST cohort has {len(failed)} failed sample(s): {details}; "
                "set cgmlst.allow_degraded_cohort=true to accept degraded results"
            )


def _format_profiles_tsv(
    profiles: list[tuple[str, CgmlstProfile]],
) -> tuple[str, list[str]]:
    loci: list[str] = []
    seen_loci: set[str] = set()
    for _, profile in profiles:
        for locus in profile.alleles:
            if locus not in seen_loci:
                seen_loci.add(locus)
                loci.append(locus)

    header_loci = [_clean_tsv_cell(locus) for locus in loci]
    lines = ["\t".join(["File", "Scheme", "ST", *header_loci])]
    for resolved_sid, profile in profiles:
        alleles = profile.alleles
        cells = [
            str(val)
            if isinstance((val := alleles.get(locus)), int)
            and not isinstance(val, bool)
            else "-"
            for locus in loci
        ]
        lines.append(
            "\t".join(
                [
                    resolved_sid,
                    _clean_tsv_cell(profile.scheme),
                    _clean_tsv_cell(profile.st_raw) or "-",
                    *cells,
                ]
            )
        )
    return "\n".join(lines) + "\n", loci


def build_cgmlst_profiles(
    entries: list[tuple[str, Path]],
    *,
    allow_degraded: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Return ``(profiles_tsv, meta)`` for the cohort entries.

    ``entries`` is ``[(sample_id, typing_json_path), ...]``.  Each entry with
    ``n_total > 0`` and ``n_called > 0`` (and without an explicit failure
    status) contributes a profile row; failed/no-scheme stubs and
    unreadable/corrupt files are excluded and recorded in ``meta``.  Raises
    ``ValueError`` when no valid profile remains (an empty cohort matrix would
    otherwise be meaningless), when fewer than two valid profiles exist, when
    profiles come from heterogeneous or missing schemes, when duplicate sample
    IDs occur, or when any sample failed unless ``allow_degraded=True`` was
    explicitly configured for the run.
    """
    profiles: list[tuple[str, CgmlstProfile]] = []
    seen_samples: set[str] = set()
    failed: list[dict[str, str]] = []
    for sample_id, path in entries:
        valid, failure = _parse_entry_profiles(sample_id, path)
        if failure is not None:
            failed.append(failure)
            continue
        for profile in valid:
            resolved_sid = _clean_tsv_cell(profile.sample_id or str(sample_id or ""))
            if resolved_sid and resolved_sid in seen_samples:
                raise ValueError(
                    f"cgMLST cohort contains duplicate sample_id: {resolved_sid!r}"
                )
            if resolved_sid:
                seen_samples.add(resolved_sid)
            profiles.append((resolved_sid, profile))

    _validate_cohort(profiles, failed, allow_degraded=allow_degraded)
    tsv_text, loci = _format_profiles_tsv(profiles)
    meta: dict[str, Any] = {
        "schema": "bacmap.cgmlst_profiles_meta/1",
        "n_loci": len(loci),
        "profile_samples": [resolved_sid for resolved_sid, _ in profiles],
        "n_profile_samples": len(profiles),
        "failed_samples": failed,
        "n_failed_samples": len(failed),
        "degraded": bool(failed),
        "allow_degraded": bool(allow_degraded),
    }
    return tsv_text, meta
