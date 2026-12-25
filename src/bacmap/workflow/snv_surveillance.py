"""SKA2 增量 SNV 溯源比对与近缘聚集预警编排（workflow 层，不导入 tasks/interfaces）。

职责：
- 读取单样本 ``summary.steps.snv``（经 CheckM2 + gside 双门控产出的状态与 ``.skf``）；
- 始终在 ``$BACMAP_HOME/data/snv.sqlite`` 记录每株门控结论（通过或跳过原因）；
- 仅当门控通过且 ``.skf`` 与 ``ska`` 二进制均就绪时，从索引取出**同物种、同
  ``profile_key``** 的可比历史 ``.skf``，在临时目录调用 ``ska merge`` + ``ska distance``
  增量计算 pairwise SNV 距离，更新 UKHSA 7 级 ``snp_address`` 并生成近缘聚集预警。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from bacmap.core.analysis.snv_gate import (
    SnvGateConfig,
    parse_ska_distance_tsv,
    species_alert_threshold,
)
from bacmap.store.snv_index import SnvIndexStore

logger = logging.getLogger(__name__)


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


def resolve_live_skf_path(home: Path, sample_id: str, recorded_path: str) -> Path | None:
    """定位样本当前有效的 ``.skf`` 路径（原 run 路径已 purge 时回退扁平 results 别名）。"""
    if recorded_path:
        cand = Path(recorded_path)
        if cand.is_file():
            return cand
    fallback = Path(home) / "results" / sample_id / "snv" / f"{sample_id}.skf"
    if fallback.is_file():
        return fallback
    return None


@dataclass(frozen=True)
class CohortCompareResult:
    """Result of incremental SKA2 cohort comparison."""

    ok: bool
    pairs: list[dict[str, Any]]
    error: str = ""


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
    existing = [p for p in cohort_skfs if p.is_file() and p.resolve() != new_skf.resolve()]
    if not existing:
        return CohortCompareResult(ok=True, pairs=[])
    binary = ska_bin or find_ska_binary()
    if binary is None:
        return CohortCompareResult(ok=False, pairs=[], error="ska binary not found")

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
            m_proc = subprocess.run(
                merge_cmd,
                capture_output=True,
                text=True,
                timeout=max(1, int(timeout)),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("ska merge failed: %s", exc)
            return CohortCompareResult(ok=False, pairs=[], error=f"ska merge failed: {exc}")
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
            d_proc = subprocess.run(
                dist_cmd,
                capture_output=True,
                text=True,
                timeout=max(1, int(timeout)),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("ska distance failed: %s", exc)
            return CohortCompareResult(ok=False, pairs=[], error=f"ska distance failed: {exc}")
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
    snv_step = steps.get("snv")
    if not isinstance(snv_step, Mapping):
        return {"indexed": False, "status": "absent", "alerts": []}

    gate_status = str(snv_step.get("status") or "").strip() or "unknown"
    species_code = str(snv_step.get("species_code") or "").strip().upper()
    species_name = str(snv_step.get("species_name") or "").strip()
    skf_path_s = str(snv_step.get("skf_path") or "").strip()
    skf_sha256 = str(snv_step.get("skf_sha256") or "").strip()
    profile_key = str(snv_step.get("profile_key") or "").strip()
    reasons_raw = snv_step.get("reasons")
    reasons = [str(r) for r in reasons_raw] if isinstance(reasons_raw, list) else []

    raw_checkm2 = snv_step.get("checkm2")
    checkm2: Mapping[str, Any] = raw_checkm2 if isinstance(raw_checkm2, Mapping) else {}
    comp = checkm2.get("completeness")
    cont = checkm2.get("contamination")
    c_src = str(checkm2.get("source") or "")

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
        resolve_live_skf_path(Path(home), sample_id, skf_path_s)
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
            checkm2_completeness=float(comp) if isinstance(comp, (int, float)) else None,
            checkm2_contamination=float(cont) if isinstance(cont, (int, float)) else None,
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
            Path(home), str(p["sample_id"]), str(p.get("skf_path") or "")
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
        checkm2_completeness=float(comp) if isinstance(comp, (int, float)) else None,
        checkm2_contamination=float(cont) if isinstance(cont, (int, float)) else None,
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
        if pair["sample_a"] == sample_id or pair["sample_b"] == sample_id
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
        snps = int(pair["snps"])
        shared = pair.get("shared_fraction")
        if shared is not None and float(shared) < conf.min_shared_fraction:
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
