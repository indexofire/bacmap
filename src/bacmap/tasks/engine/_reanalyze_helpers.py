"""DBOS 部分重分析（reanalyze）预检、清单改写与阶段执行助手。"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.tasks.engine._analyze_pipeline import (
    _deployed_config,
    _effective_genome_qc_config,
    _write_run_samples,
)

logger = logging.getLogger(__name__)


def _update_reanalyze_pipeline_manifest(
    run_dir: Path, steps: list[str], annotation: bool
) -> list[str] | None:
    """将本次补跑的 stage 并入新 run 目录的 ``.bacmap_pipeline.json``。

    若 base run 由 fast-surveillance/qc-assembly-only 或 skip_steps 产出，其
    ``enabled_modules`` 缺少本次要补跑的阶段（annotation/mlst/amr）；不并入的话，
    Snakefile 的 ``ACTIVE_MODULES`` 会让 ``report.smk`` 丢弃新产物、preflight 跳过检查。
    原子写入同时打破可能残留的硬链接，绝不修改 base run。
    """
    manifest_path = run_dir / ".bacmap_pipeline.json"
    if not manifest_path.is_file():
        return None
    try:
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("cannot parse reanalyze pipeline manifest", exc_info=True)
        return None
    if not isinstance(loaded, dict):
        return None
    raw_mods = loaded.get("enabled_modules")
    if isinstance(raw_mods, list):
        mods = {str(m).strip() for m in raw_mods if str(m).strip()}
    else:
        mods = set()
    for step in steps:
        token = str(step).strip()
        if token:
            mods.add(token)
    updated_mods = sorted(mods)
    loaded["enabled_modules"] = updated_mods
    compiled = (
        dict(loaded["compiled_config"])
        if isinstance(loaded.get("compiled_config"), dict)
        else {}
    )
    if annotation:
        compiled["annotation"] = True
    loaded["compiled_config"] = compiled
    tmp = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(loaded, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, manifest_path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        logger.warning("cannot update reanalyze pipeline manifest", exc_info=True)
    return updated_mods


def _reanalyze_env_flags(
    run_dir: Path, samples: list[str], cfg: dict[str, Any]
) -> tuple[bool, bool]:
    """Derive ``(taxonomy_validation, species_escalation)`` from the base run manifest.

    Always returns explicit booleans so ``_step_run_reanalyze`` overrides any inherited
    ``BACMAP_TAXONOMY_VALIDATION`` / ``BACMAP_SPECIES_ESCALATION`` host env vars.
    """
    manifest_path = run_dir / ".bacmap_pipeline.json"
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            raw_mods = loaded.get("enabled_modules")
            mods = (
                {str(m).strip() for m in raw_mods if str(m).strip()}
                if isinstance(raw_mods, list)
                else None
            )
            compiled = (
                dict(loaded["compiled_config"])
                if isinstance(loaded.get("compiled_config"), dict)
                else {}
            )
            if "taxonomy_validation" in compiled:
                tax_enabled = bool(compiled["taxonomy_validation"])
            elif mods is not None:
                tax_enabled = "taxonomy_validate" in mods
            else:
                tax_enabled = bool(cfg.get("taxonomy_validation", False))
            escalation_enabled = bool(
                compiled.get("species_escalation", cfg.get("species_escalation", False))
            )
            return tax_enabled, escalation_enabled
    has_existing_tax = any(
        (run_dir / sample / "taxonomy" / "validation.json").is_file()
        or (run_dir / sample / "species" / "taxonomy_validation.json").is_file()
        for sample in samples
    )
    return (
        has_existing_tax or bool(cfg.get("taxonomy_validation", False)),
        bool(cfg.get("species_escalation", False)),
    )


def _run_reanalyze_impl(
    params: dict[str, Any],
    prepared: dict[str, Any],
    *,
    deploy_for_home_fn: Callable[[Path], Path],
    memory_arbiter_for_fn: Callable[[Path], Any],
    run_targets_with_retry_fn: Callable[..., Any],
    snakemake_cores_fn: Callable[[Path, dict[str, Any]], int],
    stopped_output_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
    verify_deployed_project_root_fn: Callable[[Path, Path], None],
) -> dict[str, Any]:
    from bacmap.workflow.runner import WorkflowRunner

    started_at = datetime.now(UTC)
    home = Path(params["home"])
    stopped = stopped_output_fn(params)
    if stopped is not None:
        return stopped
    run_dir = Path(prepared["run_dir"])
    steps = list(params["steps"])
    # 仅当本次显式重跑 annotation 时才开启注释规则；未选中阶段已由
    # prepare_reanalysis 在工作区展开为独立明文副本，保持关闭分支时
    # Snakemake 视既有 annotation.json 为最新产物，不会写 disabled 占位。
    annotation = "annotation" in steps
    updated_mods = _update_reanalyze_pipeline_manifest(run_dir, steps, annotation)
    request = run_dir / ".bacmap_request.json"
    req_tmp = run_dir / f".bacmap_request.{os.getpid()}.tmp"
    req_payload: dict[str, Any] = {
        "samples": list(params["samples"]),
        "annotation": annotation,
    }
    if updated_mods is not None:
        req_payload["enabled_modules"] = updated_mods
    try:
        req_tmp.write_text(
            json.dumps(req_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(req_tmp, request)
    except OSError:
        with contextlib.suppress(OSError):
            req_tmp.unlink(missing_ok=True)
        logger.warning("cannot write reanalyze request manifest", exc_info=True)

    try:
        with memory_arbiter_for_fn(home).heavy_step():
            deployed = deploy_for_home_fn(home)
            verify_deployed_project_root_fn(deployed, home)
            runner = WorkflowRunner(deployed_dir=deployed, timeout=params.get("timeout", 12 * 3600))
            from bacmap.tasks.reanalyze import reanalysis_targets

            targets = reanalysis_targets(run_dir, list(params["samples"]), steps)
            overrides = {
                "workdir": f"results/runs/{params['task_id']}",
                "project_root": str(home),
            }
            run_samples = _write_run_samples(deployed, params, run_dir)
            if run_samples is not None:
                overrides["samples_file"] = str(run_samples)
            selection_path = run_dir / "tool_selection.yaml"
            if selection_path.is_file():
                overrides["tool_selection"] = str(selection_path)
            from bacmap.core.pipeline.resources import workflow_config
            from bacmap.core.resources import detect_resources, plan_resources

            cfg = workflow_config(home)
            configured_cores = snakemake_cores_fn(deployed, {})
            try:
                configured_threads = int(cfg.get("threads") or configured_cores)
            except (TypeError, ValueError):
                configured_threads = configured_cores
            resource_plan = plan_resources(
                detect_resources(home),
                profile=str(
                    params.get("resource_profile") or cfg.get("resource_profile") or "auto"
                ),
                configured_cores=configured_cores,
                configured_threads=configured_threads,
                requested_cores=params.get("cores"),
                requested_threads=params.get("threads"),
            )
            cores = resource_plan.cores
            overrides["threads"] = str(resource_plan.threads)
            taxonomy_validation, species_escalation = _reanalyze_env_flags(
                run_dir, list(params["samples"]), cfg
            )
            env_overrides: dict[str, str] = {
                "BACMAP_ANNOTATION_ENABLED": "1" if annotation else "0",
                "BACMAP_HOME": str(home),
                "BACMAP_SNAKEMAKE_MEM_MB": str(resource_plan.mem_budget_mb),
                "BACMAP_TAXONOMY_VALIDATION": "1" if taxonomy_validation else "0",
                "BACMAP_SPECIES_ESCALATION": "1" if species_escalation else "0",
            }
            pipeline_manifest_path = run_dir / ".bacmap_pipeline.json"
            if pipeline_manifest_path.is_file():
                env_overrides["BACMAP_PIPELINE_MANIFEST"] = str(pipeline_manifest_path)
            # 部分重跑同样步级推送，但只推本次真正再生的产物：reanalyze 复用
            # 同一 run 目录，原始运行的旧产物（mtime 早于监听启动）不重推。
            import time as _time

            from bacmap.tasks.engine.step_watch import StepWatcher

            watcher = StepWatcher(
                home=home,
                task_id=str(params["task_id"]),
                run_dir=run_dir,
                samples=list(params["samples"]),
                since=_time.time(),
            )
            watcher.start()
            try:
                proc = run_targets_with_retry_fn(
                    runner,
                    targets,
                    cores,
                    overrides,
                    home,
                    str(params["task_id"]),
                    params,
                    env_overrides,
                    link_alias=False,
                )
            finally:
                watcher.stop()
    except Exception as exc:
        logger.exception("reanalyze preparation failed")
        return {
            "returncode": 1,
            "error": f"{type(exc).__name__}: {exc}",
            "started_at": started_at.isoformat(),
            "ended_at": datetime.now(UTC).isoformat(),
        }
    return {
        "returncode": proc.returncode,
        "error": None,
        "stderr_tail": (getattr(proc, "stderr", "") or "").strip()[-500:],
        "started_at": started_at.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
    }


def _sample_is_red_in_dir(run_dir: Path, sample: str, gqc_cfg: Any) -> bool:
    """检查指定结果目录中样本的 summary / checkm2 产物是否触发红色质控阻断。"""
    from bacmap.core.analysis.genome_qc import evaluate_genome_qc, is_red_genome_summary

    summary_path = run_dir / sample / "report" / f"{sample}_summary.json"
    if summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            if is_red_genome_summary(loaded, gqc_cfg):
                return True
            raw_steps = loaded.get("steps")
            if isinstance(raw_steps, dict):
                raw_cm2 = raw_steps.get("checkm2")
                if (
                    isinstance(raw_cm2, dict)
                    and raw_cm2
                    and evaluate_genome_qc(raw_cm2, gqc_cfg).status == "red"
                ):
                    return True
    checkm2_path = run_dir / sample / "qc" / "checkm2.json"
    if checkm2_path.is_file():
        try:
            loaded_cm2 = json.loads(checkm2_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded_cm2 = None
        if (
            isinstance(loaded_cm2, dict)
            and loaded_cm2
            and evaluate_genome_qc(loaded_cm2, gqc_cfg).status == "red"
        ):
            return True
    return False


def _preflight_reanalyze_impl(params: dict[str, Any]) -> dict[str, Any] | None:
    """reanalyze 资源与质控预检（DBOS 步骤：重放结果确定性）。"""
    from bacmap.core.pipeline.resources import preflight_resources
    from bacmap.store.strain_index import red_strain_ids
    from bacmap.tasks.reanalyze import ReanalyzeError, resolve_base_run

    home = Path(str(params["home"]))
    samples = list(params.get("samples") or [])
    steps = list(params.get("steps") or [])

    base_run_dir: Path | None = None
    base_compiled: dict[str, Any] = {}
    if samples:
        try:
            base_info = resolve_base_run(
                home, samples, str(params.get("base_run_id") or "")
            )
            base_run_dir = Path(base_info["run_dir"])
        except ReanalyzeError:
            base_run_dir = None
    if base_run_dir is not None:
        pm_path = base_run_dir / ".bacmap_pipeline.json"
        if pm_path.is_file():
            try:
                pm_loaded = json.loads(pm_path.read_text(encoding="utf-8"))
                if isinstance(pm_loaded, dict) and isinstance(
                    pm_loaded.get("compiled_config"), dict
                ):
                    base_compiled = dict(pm_loaded["compiled_config"])
            except (OSError, ValueError):
                base_compiled = {}
    gqc_cfg = _effective_genome_qc_config(
        _deployed_config(home / "workflows" / "bacmap"), base_compiled
    )

    # 红色未通过 CheckM2 质控的基因组严禁纳入后续重分析（索引 + 实际 base run + 扁平别名）
    red_hits: set[str] = red_strain_ids(home, samples)
    for sample in samples:
        if sample in red_hits:
            continue
        if base_run_dir is not None and _sample_is_red_in_dir(
            base_run_dir, sample, gqc_cfg
        ):
            red_hits.add(sample)
            continue
        if _sample_is_red_in_dir(home / "results", sample, gqc_cfg):
            red_hits.add(sample)
    if red_hits:
        return {
            "ok": False,
            "failure_message": (
                "以下基因组未通过 CheckM2 质控（红色），禁止纳入后续重分析："
                + ", ".join(sorted(red_hits))
            ),
            "decisions": [],
        }

    try:
        preflight = preflight_resources(
            home,
            samples,
            annotation="annotation" in steps,
            stages=set(steps),
        )
    except Exception:
        logger.exception("reanalyze resource preflight crashed; continuing")
        return None
    if preflight is None:
        return None
    return {
        "ok": bool(preflight.ok),
        "failure_message": preflight.failure_message() if not preflight.ok else "",
        "decisions": [str(item.name) for item in preflight.decisions],
    }
