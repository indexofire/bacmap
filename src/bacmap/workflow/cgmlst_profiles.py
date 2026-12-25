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


def _failure_info(text: str) -> tuple[str, str]:
    try:
        payload = json.loads(text)
    except ValueError:
        return "FAILED", "invalid or empty cgMLST JSON payload"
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


def _row_error_status(text: str) -> tuple[str, str] | None:
    """Return ``(status, error)`` if a JSON cgMLST payload explicitly failed."""
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except ValueError:
        return "FAILED", "invalid cgMLST JSON payload"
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
    profiles come from heterogeneous schemes, or when any sample failed unless
    ``allow_degraded=True`` was explicitly configured for the run.
    """
    profiles: list[CgmlstProfile] = []
    failed: list[dict[str, str]] = []
    for sample_id, path in entries:
        try:
            text = Path(path).read_text(encoding="utf-8")
            row_err = _row_error_status(text)
            if row_err is not None:
                failed.append(
                    {"sample_id": sample_id, "status": row_err[0], "error": row_err[1]}
                )
                continue
            parsed = parse_cgmlst_profiles(text)
        except (OSError, ValueError) as exc:
            failed.append(
                {
                    "sample_id": sample_id,
                    "status": "FAILED",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        valid = [
            profile
            for profile in parsed
            if profile.n_total > 0 and profile.n_called > 0
        ]
        if not valid:
            status, error = _failure_info(text)
            failed.append(
                {"sample_id": sample_id, "status": status, "error": error}
            )
            continue
        profiles.extend(valid)

    details = "; ".join(
        f"{item['sample_id']}: {item['status']} ({item['error']})"
        for item in failed
    )
    if not profiles:
        raise ValueError(
            "no valid cgMLST profiles in cohort" + (f" [{details}]" if details else "")
        )
    schemes = {p.scheme for p in profiles if p.scheme}
    if len(schemes) > 1:
        raise ValueError(
            f"cgMLST cohort contains heterogeneous schemes: {sorted(schemes)}"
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

    loci: list[str] = []
    seen_loci: set[str] = set()
    for profile in profiles:
        for locus in profile.alleles:
            if locus not in seen_loci:
                seen_loci.add(locus)
                loci.append(locus)

    lines = ["\t".join(["File", "Scheme", "ST", *loci])]
    for profile in profiles:
        cells = [
            str(profile.alleles.get(locus))
            if isinstance(profile.alleles.get(locus), int)
            else "-"
            for locus in loci
        ]
        lines.append(
            "\t".join(
                [
                    profile.sample_id or "",
                    profile.scheme,
                    profile.st_raw or "-",
                    *cells,
                ]
            )
        )
    meta: dict[str, Any] = {
        "schema": "bacmap.cgmlst_profiles_meta/1",
        "n_loci": len(loci),
        "profile_samples": [profile.sample_id or "" for profile in profiles],
        "n_profile_samples": len(profiles),
        "failed_samples": failed,
        "n_failed_samples": len(failed),
        "degraded": bool(failed),
        "allow_degraded": bool(allow_degraded),
    }
    return "\n".join(lines) + "\n", meta
