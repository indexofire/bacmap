"""gside 物种鉴定适配器（ADR-20：bacmap 只留薄适配层）。

调用 `gside scan --mode <m>`，把 gside JSON 转成 species_id.json 的
既有形状（species/confidence/detected_markers/...），保持报告与
collect_summary 兼容；原始 gside 输出整体保留在 `gside_raw` 供溯源
（ADR-18：版本以输出内嵌为准）。

**升级阶梯（v1.10.18）**：`--escalation` 时按 `marker → ani → mash → sourmash →
gtdbtk → all` 依次升档，直到拿到可识别 verdict；每档结果记入 `attempts`。
config/CLI 只接受规范模式名（marker/ani/mash/sourmash/gtdbtk/all），原样传给
gside CLI。`gtdbtk` / `all` 档必须带 `--gtdbtk-ncbi-metadata`（否则直接拒绝）；
metadata 用于补充完整 NCBI 谱系/`ncbi_species`（gside 自身也把 sourmash/gtdbtk
物种名统一转换为 NCBI 基准）。数据库未就绪的档会自行落空（不崩溃）——全档
失败则保持 `Unknown` 并带诊断，提示人工 `gside db setup -d <tier>`。

gside 恒以退出码 0 结束，单法错误写入对应 method 条目——此处按 verdict 与
attempts 决定是否降级。顶层 `species` 优先取 `methods.gtdbtk.result.ncbi_species`
（NCBI 基准），否则回退 `verdict.species`（gside 已统一为 NCBI 命名）。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import sys
from collections.abc import Sequence

from bacmap.core.analysis.species_modes import (
    SINGLE_SPECIES_MODES,
    SPECIES_MODES,
    _is_identified_label,
    dbs_for_species_mode,
    extract_species_diagnostics,
    mode_involves_gtdbtk,
    normalize_species_mode,
    parse_species_dbs,
    species_ladder,
)
from bacmap.workflow.proc import run_process_group

_ORIG_SUBPROCESS_RUN = subprocess.run

# gside 规范模式名（与 CLI `--mode` 完全一致；旧别名已移除）。
MODES = SPECIES_MODES
LAYER_MODES = SINGLE_SPECIES_MODES

# CLI 档位从弱到强的顺序（决定升级阶梯的区间）。
MODE_ORDER = MODES
_GTDBTK_MODES = frozenset({"gtdbtk", "all"})


def _involves_gtdbtk(mode: str) -> bool:
    """True when *mode* is gtdbtk/all or a ``+`` combination containing either."""
    return mode_involves_gtdbtk(mode)

FALLBACK = {
    "species": "Unknown",
    "confidence": "low",
    "method": "gside",
    "detected_markers": [],
    "interpretation": "gside species identification failed",
}


def _ladder(start: str, escalation: bool, max_mode: str) -> list[str]:
    """起始档 → 最高档的 gside 模式序列（不升级时只跑起始档）。"""
    return species_ladder(start, escalation=escalation, mode_max=max_mode)


def _is_identified(species: object) -> bool:
    """gside 给出可识别物种（非空、非占位/Unknown/Mixed/错误/空 GTDB 种级）。"""
    return _is_identified_label(species)


def _db_for_mode(db: str, mode: str) -> str:
    """Forward a `LAYER:PATH` selector only to its matching gside mode."""
    if not db:
        return ""
    matched = dbs_for_species_mode([db], mode)
    return matched[0] if matched else ""


def _dbs_arg_for_mode(dbs: Sequence[str], mode: str) -> str | list[str]:
    """Return ``""``, a single ``str``, or ``list[str]`` for ``_call_gside``."""
    matched = dbs_for_species_mode(dbs, mode)
    if not matched:
        return ""
    if len(matched) == 1:
        return matched[0]
    return matched


def _call_gside(
    contigs: str,
    mode: str,
    db: str | Sequence[str] = "",
    ncbi_metadata: str = "",
    threads: int = 4,
    timeout: int = 600,
) -> tuple[dict | None, str | None]:
    cmd = ["gside", "scan", contigs, "--mode", mode]
    if isinstance(db, str):
        db_items = [db] if db else []
    else:
        db_items = [str(item) for item in db if str(item).strip()]
    for db_item in db_items:
        cmd.extend(["-d", db_item])
    if threads != 4:
        cmd.extend(["--threads", str(max(1, int(threads)))])
    meta_clean = str(ncbi_metadata or "").strip()
    if _involves_gtdbtk(mode):
        if not meta_clean:
            raise ValueError(
                "--gtdbtk-ncbi-metadata is required when gside mode involves gtdbtk or all"
            )
        cmd.extend(["--gtdbtk-ncbi-metadata", meta_clean])
    from bacmap.core.analysis.taxonomy_env import taxonomy_env

    bounded_timeout = max(1, int(timeout))
    try:
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=bounded_timeout,
                env=taxonomy_env(),
            )
            timed_out = False
        else:
            res = run_process_group(
                cmd,
                timeout=bounded_timeout,
                env=taxonomy_env(),
            )
            if isinstance(res, tuple):
                proc, timed_out = res
            else:
                proc, timed_out = res, False
    except subprocess.TimeoutExpired:
        return None, f"gside timed out after {bounded_timeout}s"
    except OSError as exc:
        return None, f"gside unavailable: {exc}"
    if timed_out:
        return None, f"gside timed out after {bounded_timeout}s"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        return None, f"gside exited {proc.returncode}: {detail}"
    if not (proc.stdout or "").strip():
        return None, f"empty output (exit {proc.returncode}): {(proc.stderr or '').strip()[:200]}"
    try:
        raw = json.loads(proc.stdout)
    except ValueError as exc:
        return None, f"invalid JSON: {exc}"
    if not isinstance(raw, dict):
        return None, f"invalid JSON: expected object, got {type(raw).__name__}"
    return raw, None


def _gtdbtk_result(raw: dict) -> dict:
    methods = raw.get("methods")
    if not isinstance(methods, dict):
        return {}
    entry = methods.get("gtdbtk")
    if not isinstance(entry, dict):
        return {}
    result = entry.get("result")
    return result if isinstance(result, dict) else {}


def _reported_species(raw: dict, mode: str) -> str | None:
    """Prefer GTDB-Tk's NCBI translation when GTDB-Tk drives the verdict.

    gside itself converts GTDB-native species to the NCBI taxon-naming baseline;
    when ``--gtdbtk-ncbi-metadata`` supplies the full majority-vote translation,
    its canonical ``ncbi_species`` is preferred whenever GTDB-Tk won the verdict
    (or ran standalone) and returned an identified label.
    """
    verdict = raw.get("verdict")
    verdict_dict = verdict if isinstance(verdict, dict) else {}
    raw_sp = verdict_dict.get("species")
    verdict_sp = str(raw_sp).strip() if isinstance(raw_sp, str) and raw_sp.strip() else None

    if _involves_gtdbtk(mode):
        raw_basis = verdict_dict.get("basis")
        basis_set = (
            {str(b).strip().lower() for b in raw_basis if str(b).strip()}
            if isinstance(raw_basis, list)
            else set()
        )
        gtdbtk_selected = (
            "gtdbtk" in basis_set
            or (mode == "gtdbtk" and not basis_set)
            or (not basis_set and verdict_sp is not None and _is_identified(verdict_sp))
        )
        if gtdbtk_selected:
            raw_ncbi = _gtdbtk_result(raw).get("ncbi_species")
            ncbi = (
                str(raw_ncbi).strip()
                if isinstance(raw_ncbi, str) and raw_ncbi.strip()
                else ""
            )
            if ncbi and _is_identified(ncbi):
                return ncbi
    return verdict_sp


def _payload_from_raw(
    raw: dict,
    mode: str,
    attempts: list[dict],
    escalated: bool,
    species_dbs: Sequence[str] | None = None,
) -> dict:
    raw_verdict = raw.get("verdict")
    verdict: dict = raw_verdict if isinstance(raw_verdict, dict) else {}
    raw_methods = raw.get("methods")
    methods: dict = raw_methods if isinstance(raw_methods, dict) else {}
    raw_marker = methods.get("marker")
    marker: dict = raw_marker if isinstance(raw_marker, dict) else {}
    species = _reported_species(raw, mode)
    basis = verdict.get("basis")
    basis_list = [str(b) for b in basis] if isinstance(basis, list) and basis else ["gside"]
    raw_ncbi = _gtdbtk_result(raw).get("ncbi_species") if _involves_gtdbtk(mode) else None
    ncbi_species = (
        str(raw_ncbi).strip()
        if isinstance(raw_ncbi, str) and raw_ncbi.strip() and _is_identified(raw_ncbi)
        else None
    )
    marker_sp = marker.get("species")
    raw_marker_interp = marker.get("interpretation")
    marker_interp = (
        raw_marker_interp.strip()
        if "marker" in basis_list
        and isinstance(raw_marker_interp, str)
        and raw_marker_interp.strip()
        and (marker_sp is None or _is_identified(marker_sp))
        else None
    )
    interp = marker_interp or f"Identified as {species} (gside)"
    if escalated:
        interp = f"{interp} [escalated to {mode}]"
    db_list = list(species_dbs) if species_dbs else []
    payload = {
        "species": species,
        "ncbi_species": ncbi_species,
        "confidence": verdict.get("confidence"),
        "method": "+".join(basis_list),
        "detected_markers": marker.get("detected_markers") or [],
        "database": marker.get("database"),
        "matched_rule": marker.get("matched_rule"),
        "interpretation": interp,
        "gside_version": raw.get("version"),
        "gside_mode": mode,
        "species_dbs": db_list,
        "escalated": escalated,
        "attempts": attempts,
        "gside_raw": raw,
    }
    diag = extract_species_diagnostics(payload)
    payload.update(
        {
            "basis": diag.basis,
            "supporting": diag.supporting,
            "agreement": diag.agreement,
            "scope": diag.scope,
            "alternatives": diag.alternatives,
            "ambiguity_reason": diag.ambiguity_reason,
            "tier_results": [tr.model_dump(mode="json") for tr in diag.tier_results],
            "conflict_level": diag.conflict_level,
            "conflict_summary": diag.conflict_summary,
        }
    )
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--contigs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument(
        "--mode",
        default="marker",
        help="起始档（单档 marker/ani/mash/sourmash/gtdbtk/all 或 '+' 多档组合如 marker+ani）",
    )
    ap.add_argument(
        "--escalation",
        action="store_true",
        help="未定种时按档位阶梯升级（marker→ani→mash→sourmash→gtdbtk→all）",
    )
    ap.add_argument("--mode-max", choices=MODES, default="all", help="升级上限档位")
    ap.add_argument(
        "--db",
        action="append",
        default=[],
        help="gside database selector forwarded as -d (repeatable, e.g. marker:cpin or sourmash:/path)",
    )
    ap.add_argument(
        "--gtdbtk-ncbi-metadata",
        default="",
        help="GTDB bac120_metadata.tsv.gz for NCBI translation (required for gtdbtk/all)",
    )
    ap.add_argument("--threads", type=int, default=4, help="Threads per gside scan call")
    ap.add_argument(
        "--timeout", type=int, default=600, help="Timeout in seconds per gside scan call"
    )
    args = ap.parse_args()

    try:
        normalized_mode = normalize_species_mode(args.mode)
        ladder = _ladder(normalized_mode, args.escalation, args.mode_max)
    except ValueError as exc:
        ap.error(str(exc))

    parsed_dbs: list[str] = []
    for raw_db in args.db or []:
        try:
            for item in parse_species_dbs(raw_db):
                if item not in parsed_dbs:
                    parsed_dbs.append(item)
        except ValueError as exc:
            ap.error(str(exc))

    ncbi_meta = str(args.gtdbtk_ncbi_metadata or "").strip()
    if any(_involves_gtdbtk(mode) for mode in ladder) and not ncbi_meta:
        ap.error(
            "--gtdbtk-ncbi-metadata is required when mode or escalation involves gtdbtk/all"
        )
    attempts: list[dict] = []
    chosen: tuple[str, dict] | None = None
    last_raw: tuple[str, dict] | None = None

    for mode in ladder:
        extra: dict[str, int] = {}
        if args.threads != 4:
            extra["threads"] = args.threads
        if args.timeout != 600:
            extra["timeout"] = args.timeout
        raw, err = _call_gside(
            args.contigs,
            mode,
            _dbs_arg_for_mode(parsed_dbs, mode),
            ncbi_meta,
            **extra,
        )
        if raw is None:
            attempts.append({"mode": mode, "species": None, "confidence": None, "error": err})
            continue
        last_raw = (mode, raw)
        species = _reported_species(raw, mode)
        raw_verdict = raw.get("verdict")
        verdict: dict = raw_verdict if isinstance(raw_verdict, dict) else {}
        attempts.append(
            {
                "mode": mode,
                "species": species,
                "confidence": verdict.get("confidence"),
                "error": None,
            }
        )
        if _is_identified(species):
            chosen = (mode, raw)
            break

    if chosen is None:
        errors = [a["error"] for a in attempts if a.get("error")]
        err_msg = "; ".join(errors) or "all tiers returned no verdict"
        if last_raw is not None:
            last_mode, last_doc = last_raw
            payload = _payload_from_raw(
                last_doc,
                last_mode,
                attempts,
                escalated=len(ladder) > 1,
                species_dbs=parsed_dbs,
            )
            payload["species"] = FALLBACK["species"]
            payload["confidence"] = payload.get("confidence") or FALLBACK["confidence"]
            payload["interpretation"] = FALLBACK["interpretation"]
            payload["error"] = err_msg
        else:
            payload = dict(
                FALLBACK,
                attempts=attempts,
                escalated=len(ladder) > 1,
                species_dbs=parsed_dbs,
                conflict_level="none",
                error=err_msg,
            )
        _write(args.out, payload)
        return 0

    mode, raw = chosen
    _write(
        args.out,
        _payload_from_raw(
            raw,
            mode,
            attempts,
            escalated=(mode != ladder[0]),
            species_dbs=parsed_dbs,
        ),
    )
    return 0


def _write(out: str, payload: dict) -> None:
    import os
    import tempfile
    from pathlib import Path

    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
        os.replace(tmp_name, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


if __name__ == "__main__":
    sys.exit(main())
