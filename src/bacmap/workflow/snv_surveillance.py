"""SKA2 增量 SNV 溯源比对与近缘聚集预警编排（workflow 层，不导入 tasks/interfaces）。

职责：
- 读取单样本 ``summary.steps.snv``（经 CheckM2 + gside 双门控产出的状态与 ``.skf``）；
- 始终在 ``$BACMAP_HOME/data/snv.sqlite`` 记录每株门控结论（通过或跳过原因）；
- 仅当门控通过且 ``.skf`` 与 ``ska`` 二进制均就绪时，从索引取出**同物种、同
  ``profile_key``** 的可比历史 ``.skf``，在临时目录调用 ``ska merge`` + ``ska distance``
  增量计算 pairwise SNV 距离，更新 UKHSA 7 级 ``snp_address`` 并生成近缘聚集预警。
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from bacmap.core.analysis.snv_gate import (
    SnvGateConfig,
    parse_ska_distance_tsv,
    species_alert_threshold,
)
from bacmap.store.snv_index import SnvIndexStore
from bacmap.workflow.proc import run_process_group

_ORIG_SUBPROCESS_RUN = subprocess.run
_SHA256_HEX_RE = re.compile(r"\A[0-9a-f]{64}\Z")

logger = logging.getLogger(__name__)


def _is_safe_sample_id(sample_id: str) -> bool:
    sid = str(sample_id or "")
    if not sid or sid in {".", ".."} or ".." in sid:
        return False
    return not any(ch in sid for ch in ("/", "\\", "\x00", "\r", "\n"))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def find_ska_binary() -> str | None:
    override = str(os.environ.get("BACMAP_SKA_BIN") or "").strip()
    if override:
        cand = Path(override).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    found = shutil.which("ska")
    if found:
        return found
    exe_bin = Path(sys.executable).resolve().parent
    sibling_envs = exe_bin.parent.parent
    candidates = [
        exe_bin / "ska",
        sibling_envs / "default" / "bin" / "ska",
        sibling_envs / "recomb" / "bin" / "ska",
        Path.home() / ".bacmap" / ".pixi" / "envs" / "default" / "bin" / "ska",
        Path.home() / ".bacmap" / ".pixi" / "envs" / "recomb" / "bin" / "ska",
    ]
    for cand in candidates:
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            continue
    return None


def load_snv_config(
    home: Path,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> SnvGateConfig:
    """从部署工作流 ``config.yaml`` + ``config.local.yaml`` 加载生效的 ``snv`` 配置。"""
    merged: dict[str, Any] = {}
    base_dir = Path(home) / "workflows" / "bacmap" / "config"
    if not base_dir.is_dir():
        base_dir = Path(__file__).resolve().parent / "config"
    for name in ("config.yaml", "config.local.yaml"):
        path = base_dir / name
        if not path.is_file():
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(loaded, Mapping):
            snv_raw = loaded.get("snv")
            if isinstance(snv_raw, Mapping):
                prev_thr = (
                    dict(merged.get("alert_thresholds", {}))
                    if isinstance(merged.get("alert_thresholds"), Mapping)
                    else {}
                )
                merged.update(snv_raw)
                if isinstance(snv_raw.get("alert_thresholds"), Mapping):
                    prev_thr.update(snv_raw["alert_thresholds"])
                    merged["alert_thresholds"] = prev_thr
    if isinstance(overrides, Mapping) and overrides:
        prev_thr = (
            dict(merged.get("alert_thresholds", {}))
            if isinstance(merged.get("alert_thresholds"), Mapping)
            else {}
        )
        merged.update(overrides)
        if isinstance(overrides.get("alert_thresholds"), Mapping):
            prev_thr.update(overrides["alert_thresholds"])
            merged["alert_thresholds"] = prev_thr
    return SnvGateConfig.from_workflow_config({"snv": merged})


def resolve_live_skf_path(
    home: Path,
    sample_id: str,
    recorded_path: str,
    *,
    expected_sha256: str = "",
) -> Path | None:
    """定位样本当前有效的 ``.skf`` 路径（原 run 路径已 purge 时回退扁平 results 别名）。"""
    if recorded_path:
        cand = Path(recorded_path)
        if cand.is_file():
            return cand
    if not _is_safe_sample_id(sample_id):
        return None
    fallback = Path(home) / "results" / sample_id / "snv" / f"{sample_id}.skf"
    if not fallback.is_file():
        return None
    exp_sha = str(expected_sha256 or "").strip().lower()
    if _SHA256_HEX_RE.fullmatch(exp_sha):
        try:
            if _sha256_file(fallback) != exp_sha:
                return None
        except OSError:
            return None
    return fallback


@dataclass(frozen=True)
class CohortCompareResult:
    """Result of incremental SKA2 cohort comparison."""

    ok: bool
    pairs: list[dict[str, Any]]
    error: str = ""


def _run_ska_cmd(
    cmd: list[str],
    *,
    timeout: int,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    bounded = max(1, int(timeout))
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=bounded,
        )
        return proc, False
    return run_process_group(cmd, timeout=bounded)


def _compare_skf_with_cohort_detailed(
    new_skf: Path,
    cohort_skfs: list[Path],
    *,
    ska_bin: str | None = None,
    threads: int = 4,
    timeout: int = 300,
) -> CohortCompareResult:
    """Run ``ska merge`` + ``ska distance`` and distinguish errors from empty cohorts."""
    if not new_skf.is_file():
        return CohortCompareResult(ok=False, pairs=[], error=f"missing skf: {new_skf}")
    new_resolved = new_skf.resolve()
    existing: list[Path] = []
    seen_paths: set[Path] = {new_resolved}
    for p in cohort_skfs:
        if not p.is_file():
            continue
        resolved = p.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        existing.append(p)
    if not existing:
        return CohortCompareResult(ok=True, pairs=[])
    binary = ska_bin or find_ska_binary()
    if binary is None:
        return CohortCompareResult(ok=False, pairs=[], error="ska binary not found")

    bounded_timeout = max(1, int(timeout))
    with tempfile.TemporaryDirectory(prefix="bacmap-ska-cmp-") as tmpdir:
        tmp = Path(tmpdir)
        merged = tmp / "cohort.skf"
        merge_cmd = [
            binary,
            "merge",
            "-o",
            str(merged),
            str(new_skf),
            *[str(p) for p in existing],
        ]
        try:
            m_proc, m_timed_out = _run_ska_cmd(merge_cmd, timeout=bounded_timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("ska merge failed: %s", exc)
            return CohortCompareResult(ok=False, pairs=[], error=f"ska merge failed: {exc}")
        if m_timed_out:
            msg = f"ska merge timed out after {bounded_timeout}s"
            logger.warning("%s", msg)
            return CohortCompareResult(ok=False, pairs=[], error=msg)
        if m_proc.returncode != 0 or not merged.is_file():
            detail = (m_proc.stderr or m_proc.stdout or "")[-400:]
            logger.warning("ska merge exited %s: %s", m_proc.returncode, detail)
            return CohortCompareResult(
                ok=False,
                pairs=[],
                error=f"ska merge exited {m_proc.returncode}: {detail}",
            )

        dist_cmd = [
            binary,
            "distance",
            "--threads",
            str(max(1, int(threads))),
            str(merged),
        ]
        try:
            d_proc, d_timed_out = _run_ska_cmd(dist_cmd, timeout=bounded_timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("ska distance failed: %s", exc)
            return CohortCompareResult(ok=False, pairs=[], error=f"ska distance failed: {exc}")
        if d_timed_out:
            msg = f"ska distance timed out after {bounded_timeout}s"
            logger.warning("%s", msg)
            return CohortCompareResult(ok=False, pairs=[], error=msg)
        if d_proc.returncode != 0:
            detail = (d_proc.stderr or d_proc.stdout or "")[-400:]
            logger.warning("ska distance exited %s: %s", d_proc.returncode, detail)
            return CohortCompareResult(
                ok=False,
                pairs=[],
                error=f"ska distance exited {d_proc.returncode}: {detail}",
            )
        return CohortCompareResult(ok=True, pairs=parse_ska_distance_tsv(d_proc.stdout))


def compare_skf_with_cohort_detailed(
    new_skf: Path,
    cohort_skfs: list[Path],
    *,
    ska_bin: str | None = None,
    threads: int = 4,
    timeout: int = 300,
) -> CohortCompareResult:
    """Run ``ska merge`` + ``ska distance`` and distinguish errors from empty cohorts."""
    return _compare_skf_with_cohort_detailed(
        new_skf,
        cohort_skfs,
        ska_bin=ska_bin,
        threads=threads,
        timeout=timeout,
    )


def compare_skf_with_cohort(
    new_skf: Path,
    cohort_skfs: list[Path],
    *,
    ska_bin: str | None = None,
    threads: int = 4,
    timeout: int = 300,
) -> list[dict[str, Any]]:
    """把新菌株 ``.skf`` 与同物种同 ``profile_key`` 历史 ``.skf`` 增量合并并算距离。"""
    return _compare_skf_with_cohort_detailed(
        new_skf,
        cohort_skfs,
        ska_bin=ska_bin,
        threads=threads,
        timeout=timeout,
    ).pairs


def ingest_sample_snv(  # noqa: C901
    home: Path,
    *,
    sample_id: str,
    run_id: str,
    summary_payload: Mapping[str, Any],
    owner_user_id: str = "",
    task_id: str = "",
    cfg: SnvGateConfig | None = None,
    ska_bin: str | None = None,
) -> dict[str, Any]:
    """把单样本 SNV 门控结果写入 ``snv.sqlite``，若通过门控则增量比对并产出近缘预警。"""
    conf = cfg or load_snv_config(home)
    if not conf.enabled:
        return {"indexed": False, "status": "disabled", "alerts": []}
    steps = summary_payload.get("steps")
    if not isinstance(steps, Mapping):
        return {"indexed": False, "status": "absent", "alerts": []}
    from bacmap.core.analysis.genome_qc import is_red_genome_summary
    from bacmap.core.analysis.species_modes import is_species_hard_conflict

    snv_step = steps.get("snv")
    is_red = is_red_genome_summary(summary_payload)
    species_step = steps.get("species")
    has_species_conflict = is_species_hard_conflict(
        species_step if isinstance(species_step, Mapping) else None
    )
    if not isinstance(snv_step, Mapping):
        if is_red or has_species_conflict:
            revoked_status = "blocked_genome_qc_red" if is_red else "skipped_gate"
            snv_db = Path(home) / "data" / "snv.sqlite"
            if snv_db.is_file():
                rev_store = SnvIndexStore(snv_db)
                rev_prev = rev_store.get_profile(sample_id)
                if rev_prev is not None:
                    rev_bucket: tuple[str, str] | None = None
                    if (
                        rev_prev.get("gate_status") == "ok"
                        and rev_prev.get("species_code")
                        and rev_prev.get("profile_key")
                    ):
                        rev_bucket = (
                            str(rev_prev["species_code"]),
                            str(rev_prev["profile_key"]),
                        )
                    rev_reasons = [
                        (
                            "CheckM2 基因组质控未通过（红色），禁止纳入 SNV 溯源比对"
                            if is_red
                            else "gside_species_conflict: 多档位物种鉴定存在跨种冲突，"
                            "禁止纳入 SKA2 SNV 溯源比对"
                        )
                    ]
                    raw_cm2 = steps.get("checkm2")
                    cm2_map: Mapping[str, Any] = (
                        raw_cm2 if isinstance(raw_cm2, Mapping) else {}
                    )
                    rev_store.upsert_profile(
                        sample_id=sample_id,
                        run_id=run_id,
                        species_code=str(rev_prev.get("species_code") or ""),
                        species_name=str(rev_prev.get("species_name") or ""),
                        mlst_st=str(rev_prev.get("mlst_st") or ""),
                        skf_path="",
                        skf_sha256="",
                        profile_key=str(rev_prev.get("profile_key") or ""),
                        checkm2_completeness=_finite_float(cm2_map.get("completeness")),
                        checkm2_contamination=_finite_float(cm2_map.get("contamination")),
                        checkm2_source=str(cm2_map.get("source") or ""),
                        gate_status=revoked_status,
                        gate_reasons=rev_reasons,
                        owner_user_id=owner_user_id,
                    )
                    rev_store.clear_sample_distances(sample_id)
                    rev_store.supersede_stale_alerts(sample_id)
                    if rev_bucket is not None:
                        rev_store.recompute_snp_addresses(
                            rev_bucket[0],
                            rev_bucket[1],
                            thresholds=conf.snp_address_thresholds,
                            min_shared_fraction=conf.min_shared_fraction,
                        )
                    return {
                        "indexed": True,
                        "status": revoked_status,
                        "snp_address": "",
                        "compared": 0,
                        "alerts": [],
                    }
            return {
                "indexed": False,
                "status": revoked_status,
                "alerts": [],
            }
        return {"indexed": False, "status": "absent", "alerts": []}

    gate_status = str(snv_step.get("status") or "").strip() or "unknown"
    species_code = str(snv_step.get("species_code") or "").strip().upper()
    species_name = str(snv_step.get("species_name") or "").strip()
    skf_path_s = str(snv_step.get("skf_path") or "").strip()
    skf_sha256 = str(snv_step.get("skf_sha256") or "").strip()
    profile_key = str(snv_step.get("profile_key") or "").strip()
    reasons_raw = snv_step.get("reasons")
    reasons = [str(r) for r in reasons_raw] if isinstance(reasons_raw, list) else []
    if is_red:
        gate_status = "blocked_genome_qc_red"
        skf_path_s = ""
        skf_sha256 = ""
        red_reason = "CheckM2 基因组质控未通过（红色），禁止纳入 SNV 溯源比对"
        if red_reason not in reasons:
            reasons.append(red_reason)
    elif has_species_conflict and gate_status == "ok":
        gate_status = "skipped_gate"
        skf_path_s = ""
        skf_sha256 = ""
        reasons.append(
            "gside_species_conflict: 多档位物种鉴定存在跨种冲突，禁止纳入 SKA2 SNV 溯源比对"
        )

    raw_checkm2 = snv_step.get("checkm2")
    checkm2: Mapping[str, Any] = raw_checkm2 if isinstance(raw_checkm2, Mapping) else {}
    comp = _finite_float(checkm2.get("completeness"))
    cont = _finite_float(checkm2.get("contamination"))
    c_src = str(checkm2.get("source") or "")
    if comp is None or cont is None:
        from bacmap.core.analysis.snv_gate import extract_checkm2_metrics

        fallback_pairs: tuple[tuple[str, Literal["checkm2_qc", "taxonomy_validation"]], ...] = (
            ("checkm2", "checkm2_qc"),
            ("taxonomy_validation", "taxonomy_validation"),
        )
        for fallback_key, fb_source in fallback_pairs:
            raw_fb = steps.get(fallback_key)
            if isinstance(raw_fb, Mapping):
                m_fb = extract_checkm2_metrics(raw_fb, source=fb_source)
                if m_fb is not None:
                    comp = m_fb.completeness
                    cont = m_fb.contamination
                    c_src = c_src or m_fb.source
                    break

    mlst = steps.get("mlst")
    mlst_st = str(mlst.get("st") or "") if isinstance(mlst, Mapping) else str(mlst or "")

    store = SnvIndexStore(Path(home) / "data" / "snv.sqlite")
    prev = store.get_profile(sample_id)
    prev_bucket: tuple[str, str] | None = None
    if (
        prev is not None
        and prev.get("gate_status") == "ok"
        and prev.get("species_code")
        and prev.get("profile_key")
    ):
        prev_bucket = (str(prev["species_code"]), str(prev["profile_key"]))

    live_skf = (
        resolve_live_skf_path(
            Path(home), sample_id, skf_path_s, expected_sha256=skf_sha256
        )
        if gate_status == "ok"
        else None
    )
    effective_skf_str = str(live_skf) if live_skf is not None else skf_path_s

    if gate_status != "ok" or not species_code or not profile_key or not effective_skf_str:
        store.upsert_profile(
            sample_id=sample_id,
            run_id=run_id,
            species_code=species_code,
            species_name=species_name,
            mlst_st=mlst_st,
            skf_path=effective_skf_str,
            skf_sha256=skf_sha256,
            profile_key=profile_key,
            checkm2_completeness=comp,
            checkm2_contamination=cont,
            checkm2_source=c_src,
            gate_status=gate_status,
            gate_reasons=reasons,
            owner_user_id=owner_user_id,
        )
        store.clear_sample_distances(sample_id)
        store.supersede_stale_alerts(sample_id)
        if prev_bucket is not None:
            store.recompute_snp_addresses(
                prev_bucket[0],
                prev_bucket[1],
                thresholds=conf.snp_address_thresholds,
                min_shared_fraction=conf.min_shared_fraction,
            )
        return {
            "indexed": True,
            "status": gate_status,
            "snp_address": "",
            "compared": 0,
            "alerts": [],
        }

    if live_skf is None:
        existing_addr = str(prev.get("snp_address") or "") if prev is not None else ""
        return {
            "indexed": False,
            "status": "compare_failed",
            "error": f"missing skf: {skf_path_s}",
            "snp_address": existing_addr,
            "compared": 0,
            "alerts": [],
        }

    peers = store.list_comparable_profiles(
        species_code, profile_key, exclude_sample=sample_id, limit=50_000
    )
    peer_skfs: list[Path] = []
    for p in peers:
        resolved_peer = resolve_live_skf_path(
            Path(home),
            str(p["sample_id"]),
            str(p.get("skf_path") or ""),
            expected_sha256=str(p.get("skf_sha256") or ""),
        )
        if resolved_peer is not None:
            peer_skfs.append(resolved_peer)

    cmp_res = _compare_skf_with_cohort_detailed(
        live_skf,
        peer_skfs,
        ska_bin=ska_bin,
        threads=conf.threads,
    )
    if not cmp_res.ok:
        # Preserve previously recorded profile, distances, SNP addresses, and active alerts
        # when transient ska/IO failures occur so surveillance graphs are never split-brained.
        existing_addr = str(prev.get("snp_address") or "") if prev is not None else ""
        return {
            "indexed": False,
            "status": "compare_failed",
            "error": cmp_res.error,
            "snp_address": existing_addr,
            "compared": 0,
            "alerts": [],
        }

    store.upsert_profile(
        sample_id=sample_id,
        run_id=run_id,
        species_code=species_code,
        species_name=species_name,
        mlst_st=mlst_st,
        skf_path=effective_skf_str,
        skf_sha256=skf_sha256,
        profile_key=profile_key,
        checkm2_completeness=comp,
        checkm2_contamination=cont,
        checkm2_source=c_src,
        gate_status=gate_status,
        gate_reasons=reasons,
        owner_user_id=owner_user_id,
    )

    store.clear_sample_distances(sample_id)
    if prev_bucket is not None and prev_bucket != (species_code, profile_key):
        store.recompute_snp_addresses(
            prev_bucket[0],
            prev_bucket[1],
            thresholds=conf.snp_address_thresholds,
            min_shared_fraction=conf.min_shared_fraction,
        )

    relevant = [
        pair
        for pair in cmp_res.pairs
        if (pair["sample_a"] == sample_id or pair["sample_b"] == sample_id)
        and pair["sample_a"] != pair["sample_b"]
    ]
    if relevant:
        store.record_distances(species_code, profile_key, relevant)

    addresses = store.recompute_snp_addresses(
        species_code,
        profile_key,
        thresholds=conf.snp_address_thresholds,
        min_shared_fraction=conf.min_shared_fraction,
    )
    my_address = addresses.get(sample_id, "")

    threshold = species_alert_threshold(species_code, conf)
    triggered: list[dict[str, Any]] = []
    for pair in relevant:
        raw_snps = pair.get("snps")
        if isinstance(raw_snps, bool) or not isinstance(raw_snps, (int, float)):
            continue
        if isinstance(raw_snps, float) and not math.isfinite(raw_snps):
            continue
        snps = int(raw_snps)
        if snps < 0:
            continue
        shared = pair.get("shared_fraction")
        if shared is not None:
            parsed_shared = _finite_float(shared)
            if parsed_shared is None or parsed_shared < conf.min_shared_fraction:
                continue
        if snps <= threshold:
            neighbor = (
                pair["sample_b"] if pair["sample_a"] == sample_id else pair["sample_a"]
            )
            triggered.append(
                {
                    "sample_id": sample_id,
                    "neighbor_id": neighbor,
                    "species_code": species_code,
                    "profile_key": profile_key,
                    "snps": snps,
                    "threshold": threshold,
                    "shared_fraction": shared,
                    "snp_address": my_address,
                    "run_id": run_id,
                    "task_id": task_id,
                }
            )
    stored_alerts = store.record_alerts(triggered)
    store.supersede_stale_alerts(
        sample_id, keep_alert_ids=[str(a["alert_id"]) for a in stored_alerts]
    )
    return {
        "indexed": True,
        "status": "ok",
        "snp_address": my_address,
        "compared": len(relevant),
        "alerts": stored_alerts,
    }
