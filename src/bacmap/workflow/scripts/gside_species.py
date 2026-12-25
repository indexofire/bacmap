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
import re
import subprocess
import sys

from bacmap.workflow.proc import run_process_group

_ORIG_SUBPROCESS_RUN = subprocess.run

# gside 规范模式名（与 CLI `--mode` 完全一致；旧别名已移除）。
MODES = ("marker", "ani", "mash", "sourmash", "gtdbtk", "all")
LAYER_MODES = MODES[:-1]

# CLI 档位从弱到强的顺序（决定升级阶梯的区间）。
MODE_ORDER = MODES
_GTDBTK_MODES = frozenset({"gtdbtk", "all"})


def _involves_gtdbtk(mode: str) -> bool:
    """True when *mode* is gtdbtk/all or a ``+`` combination containing either."""
    return any(part.strip() in _GTDBTK_MODES for part in mode.split("+"))

FALLBACK = {
    "species": "Unknown",
    "confidence": "low",
    "method": "gside",
    "detected_markers": [],
    "interpretation": "gside species identification failed",
}


def _ladder(start: str, escalation: bool, max_mode: str) -> list[str]:
    """起始档 → 最高档的 gside 模式序列（不升级时只跑起始档）。"""
    if start not in MODE_ORDER:
        raise ValueError(f"unknown mode {start!r}; expected one of {', '.join(MODE_ORDER)}")
    if max_mode not in MODE_ORDER:
        raise ValueError(f"unknown mode {max_mode!r}; expected one of {', '.join(MODE_ORDER)}")
    if not escalation:
        return [start]
    i, j = MODE_ORDER.index(start), MODE_ORDER.index(max_mode)
    return list(MODE_ORDER[i : max(i, j) + 1])


_NON_ID_TOKENS = frozenset(
    {
        "unknown",
        "unidentified",
        "unclassified",
        "mixed",
        "ambiguous",
        "none",
        "n/a",
        "na",
        "pending",
        "no",
    }
)


def _is_identified(species: object) -> bool:
    """gside 给出可识别物种（非空、非占位/Unknown/Mixed/否定判定）。"""
    from bacmap.core.species_codes import UNK, species_code

    raw = str(species or "").strip()
    if not raw or raw.lower().startswith("not_"):
        return False
    tokens = [tok for tok in re.split(r"[\s_/.;,:-]+", raw.lower()) if tok]
    if not tokens or any(tok in _NON_ID_TOKENS for tok in tokens):
        return False
    return species_code(raw) != UNK


def _db_for_mode(db: str, mode: str) -> str:
    """Forward a `LAYER:PATH` selector only to its matching gside mode."""
    if not db:
        return ""
    prefix, sep, _ = db.partition(":")
    if sep and prefix in LAYER_MODES:
        return db if prefix == mode else ""
    return db


def _call_gside(
    contigs: str,
    mode: str,
    db: str = "",
    ncbi_metadata: str = "",
    threads: int = 4,
    timeout: int = 600,
) -> tuple[dict | None, str | None]:
    cmd = ["gside", "scan", contigs, "--mode", mode]
    if db:
        cmd.extend(["-d", db])
    if threads != 4:
        cmd.extend(["--threads", str(max(1, int(threads)))])
    if _involves_gtdbtk(mode):
        if not ncbi_metadata:
            raise ValueError(
                "--gtdbtk-ncbi-metadata is required when gside mode involves gtdbtk or all"
            )
        cmd.extend(["--gtdbtk-ncbi-metadata", ncbi_metadata])
    from bacmap.core.analysis.taxonomy_env import taxonomy_env

    try:
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=taxonomy_env(),
            )
            timed_out = False
        else:
            res = run_process_group(
                cmd,
                timeout=timeout,
                env=taxonomy_env(),
            )
            if isinstance(res, tuple):
                proc, timed_out = res
            else:
                proc, timed_out = res, False
    except subprocess.TimeoutExpired:
        return None, f"gside timed out after {timeout}s"
    except OSError as exc:
        return None, f"gside unavailable: {exc}"
    if timed_out:
        return None, f"gside timed out after {timeout}s"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        return None, f"gside exited {proc.returncode}: {detail}"
    if not (proc.stdout or "").strip():
        return None, f"empty output (exit {proc.returncode}): {(proc.stderr or '').strip()[:200]}"
    try:
        raw = json.loads(proc.stdout)
    except ValueError as exc:
        return None, f"invalid JSON: {exc}"
    return (raw if isinstance(raw, dict) else None), None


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
    """Prefer GTDB-Tk's NCBI translation when available; gside is NCBI-first.

    gside itself converts GTDB-native species to the NCBI taxon-naming baseline;
    when ``--gtdbtk-ncbi-metadata`` supplies the full majority-vote translation,
    its canonical ``ncbi_species`` is the preferred reported label.
    """
    if _involves_gtdbtk(mode):
        ncbi = _gtdbtk_result(raw).get("ncbi_species")
        if ncbi and str(ncbi).lower() != "unknown":
            return str(ncbi)
    verdict = raw.get("verdict")
    if not isinstance(verdict, dict):
        return None
    sp = verdict.get("species")
    return str(sp) if isinstance(sp, str) and sp.strip() else None


def _payload_from_raw(raw: dict, mode: str, attempts: list[dict], escalated: bool) -> dict:
    raw_verdict = raw.get("verdict")
    verdict: dict = raw_verdict if isinstance(raw_verdict, dict) else {}
    raw_methods = raw.get("methods")
    methods: dict = raw_methods if isinstance(raw_methods, dict) else {}
    raw_marker = methods.get("marker")
    marker: dict = raw_marker if isinstance(raw_marker, dict) else {}
    species = _reported_species(raw, mode)
    ncbi_species = (
        _gtdbtk_result(raw).get("ncbi_species") if _involves_gtdbtk(mode) else None
    )
    interp = marker.get("interpretation") or f"Identified as {species} (gside)"
    if escalated:
        interp = f"{interp} [escalated to {mode}]"
    basis = verdict.get("basis")
    basis_list = [str(b) for b in basis] if isinstance(basis, list) and basis else ["gside"]
    return {
        "species": species,
        "ncbi_species": ncbi_species or None,
        "confidence": verdict.get("confidence"),
        "method": "+".join(basis_list),
        "detected_markers": marker.get("detected_markers") or [],
        "database": marker.get("database"),
        "matched_rule": marker.get("matched_rule"),
        "interpretation": interp,
        "gside_version": raw.get("version"),
        "gside_mode": mode,
        "escalated": escalated,
        "attempts": attempts,
        "gside_raw": raw,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--contigs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument(
        "--mode",
        choices=MODES,
        default="marker",
        help="起始档（marker/ani/mash/sourmash/gtdbtk/all）",
    )
    ap.add_argument(
        "--escalation",
        action="store_true",
        help="未定种时按档位阶梯升级（marker→ani→mash→sourmash→gtdbtk→all）",
    )
    ap.add_argument("--mode-max", choices=MODES, default="all", help="升级上限档位")
    ap.add_argument(
        "--db",
        default="",
        help="gside database selector forwarded as -d (for example sourmash:/path/to/db)",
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

    ladder = _ladder(args.mode, args.escalation, args.mode_max)
    if any(_involves_gtdbtk(mode) for mode in ladder) and not args.gtdbtk_ncbi_metadata:
        ap.error(
            "--gtdbtk-ncbi-metadata is required when mode or escalation involves gtdbtk/all"
        )
    attempts: list[dict] = []
    chosen: tuple[str, dict] | None = None

    for mode in ladder:
        extra: dict[str, int] = {}
        if args.threads != 4:
            extra["threads"] = args.threads
        if args.timeout != 600:
            extra["timeout"] = args.timeout
        raw, err = _call_gside(
            args.contigs,
            mode,
            _db_for_mode(args.db, mode),
            args.gtdbtk_ncbi_metadata,
            **extra,
        )
        if raw is None:
            attempts.append({"mode": mode, "species": None, "confidence": None, "error": err})
            continue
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
        payload = dict(
            FALLBACK,
            attempts=attempts,
            escalated=len(ladder) > 1,
            error="; ".join(errors) or "all tiers returned no verdict",
        )
        _write(args.out, payload)
        return 0

    mode, raw = chosen
    _write(args.out, _payload_from_raw(raw, mode, attempts, escalated=(mode != ladder[0])))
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
