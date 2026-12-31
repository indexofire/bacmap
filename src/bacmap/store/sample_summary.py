"""Shared sample status / summary helpers for scripts/run_analysis.py and web/app.py.

Reads pipeline artifacts under the results directory; pure functions, no state.
Status strings follow the web convention: "completed" | "in-progress" | "not-started".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bacmap.core.utils import parse_mlst

_PLACEHOLDER_VALUES = frozenset({"", "n/a", "na", "-", "none", "null"})


def _validate_sample_id(sample_id: str) -> str:
    if (
        not isinstance(sample_id, str)
        or not sample_id
        or sample_id in {".", ".."}
        or "/" in sample_id
        or "\\" in sample_id
        or "\x00" in sample_id
    ):
        raise ValueError(f"invalid sample_id: {sample_id!r}")
    return sample_id


def _is_confined(path: Path, root_resolved: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root_resolved)
    except (OSError, RuntimeError):
        return False


def _confined_exists(path: Path, root_resolved: Path) -> bool:
    return _is_confined(path, root_resolved) and path.exists()


def _has_confined_panel_json(panels_dir: Path, root_resolved: Path) -> bool:
    if not _is_confined(panels_dir, root_resolved) or not panels_dir.is_dir():
        return False
    return any(
        _is_confined(p, root_resolved) and p.is_file()
        for p in panels_dir.glob("*.json")
    )


def _clean_display(value: Any) -> str:
    if value is None or isinstance(value, (bool, dict, list)):
        return ""
    text = str(value).strip()
    return "" if text.casefold() in _PLACEHOLDER_VALUES else text


def summary_path(results_dir: Path, sample_id: str) -> Path:
    sid = _validate_sample_id(sample_id)
    return results_dir / sid / "report" / f"{sid}_summary.json"


def sample_steps(results_dir: Path, sample_id: str) -> dict[str, bool]:
    """Existence of the six pipeline step artifacts for one sample."""
    empty = {
        "qc": False,
        "assembly": False,
        "species": False,
        "mlst": False,
        "amr": False,
        "report": False,
    }
    try:
        sid = _validate_sample_id(sample_id)
        root_resolved = results_dir.resolve()
    except (ValueError, OSError, RuntimeError):
        return empty
    base = results_dir / sid
    if not _is_confined(base, root_resolved):
        return empty
    return {
        "qc": _confined_exists(base / "qc" / f"{sid}_fastp.json", root_resolved),
        "assembly": _confined_exists(base / "assembly" / f"{sid}.fasta", root_resolved)
        or _confined_exists(base / "assembly" / "contigs.fasta", root_resolved),
        "species": _confined_exists(base / "species" / "species_id.json", root_resolved),
        "mlst": _confined_exists(base / "typing" / "mlst.json", root_resolved)
        or _confined_exists(base / "typing" / "mlst.tsv", root_resolved),
        # v1.10.19/v1.10.72：gspec panels/*.json、amrfinderplus.tsv 为主产物；旧路径兼容
        "amr": _confined_exists(base / "amr" / "amrfinderplus.tsv", root_resolved)
        or _confined_exists(base / "gspec" / "card.json", root_resolved)
        or _has_confined_panel_json(base / "gspec" / "panels", root_resolved)
        or _confined_exists(base / "amr" / "abricate_card.tsv", root_resolved),
        "report": _confined_exists(summary_path(results_dir, sid), root_resolved),
    }


def read_summary(results_dir: Path, sample_id: str) -> dict[str, Any] | None:
    """Read the per-sample summary JSON; None when missing or unparseable."""
    try:
        p = summary_path(results_dir, sample_id)
        root_resolved = results_dir.resolve()
    except (ValueError, OSError, RuntimeError):
        return None
    if not _is_confined(p, root_resolved) or not p.is_file():
        return None
    try:
        result = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    return result if isinstance(result, dict) else None


def sample_status(results_dir: Path, sample_id: str) -> str:
    """Canonical status: completed (summary) > in-progress (contigs) > not-started."""
    try:
        sid = _validate_sample_id(sample_id)
        root_resolved = results_dir.resolve()
    except (ValueError, OSError, RuntimeError):
        return "not-started"
    if _confined_exists(summary_path(results_dir, sid), root_resolved):
        return "completed"
    if _confined_exists(
        results_dir / sid / "assembly" / f"{sid}.fasta", root_resolved
    ) or _confined_exists(
        results_dir / sid / "assembly" / "contigs.fasta", root_resolved
    ):
        return "in-progress"
    return "not-started"


def classify_samples(results_dir: Path, sample_ids: list[str]) -> dict[str, Any]:
    """Group samples into done / in_progress / not_started plus SNP cohort status.

    A sample is done when its report exists, in_progress when any pipeline step
    artifact exists, otherwise not_started.
    """
    done: dict[str, dict[str, bool]] = {}
    in_progress: dict[str, dict[str, bool]] = {}
    not_started: list[str] = []

    for sid in sample_ids:
        steps = sample_steps(results_dir, sid)
        if steps["report"]:
            done[sid] = steps
        elif any(steps.values()):
            in_progress[sid] = steps
        else:
            not_started.append(sid)

    return {
        "done": done,
        "in_progress": in_progress,
        "not_started": not_started,
        "snp_cohort": snp_cohort_status(results_dir),
    }


def summary_fields(summary: dict[str, Any]) -> dict[str, str]:
    """Extract species / MLST ST / serotype display fields from a summary dict."""
    raw_steps = summary.get("steps")
    steps = raw_steps if isinstance(raw_steps, dict) else {}

    species = steps.get("species")
    if isinstance(species, dict):
        sp_val = _clean_display(species.get("species")) or _clean_display(
            species.get("verdict")
        )
        species_name = sp_val or "N/A"
    else:
        species_name = _clean_display(species) or "N/A"

    mlst_raw = steps.get("mlst", "")
    st = str(parse_mlst(mlst_raw)["st"] or "N/A") if mlst_raw else "N/A"

    sero = steps.get("serotype")
    if isinstance(sero, dict):
        serotype = (
            _clean_display(sero.get("value"))
            or _clean_display(sero.get("sistr"))
            or "N/A"
        )
    else:
        serotype = "N/A"

    return {"species": species_name, "mlst_st": st, "serotype": serotype}


def snp_cohort_status(results_dir: Path) -> dict[str, bool]:
    return {
        "tree": (results_dir / "snp" / "core.treefile").exists(),
        "summary": (results_dir / "snp" / "snp_summary.json").exists(),
    }
