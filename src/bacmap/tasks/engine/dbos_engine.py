"""DBOS-backed TaskEngine（ADR-06 默认实现；ADR-02：唯一导入 dbos 的模块群）。

analyze 任务为直线工作流（冻结设计 §5）：运行 → 运行记录 → 最小 GOM 入库
→ 分析结论门。门产出 NEEDS_HUMAN_REVIEW 时任务进入 AWAITING_APPROVAL，
approve() 后落 SUCCEEDED。

步骤与工作流采用 DBOS 规范的模块级装饰器（恢复语义要求步骤身份跨执行
稳定）；测试经模块级可注入辅助（_run_snakemake 等）monkeypatch。

**本模块只保留 step/workflow 编排核**（step 与其可注入辅助、workflow 与其
step 必须同模块——DBOS 恢复语义与测试 monkeypatch 契约）。其余职责拆至：
- ``_runtime``：DBOS 单例生命周期；
- ``_outcomes``：审批副作用 + 工作流状态→任务终态映射；
- ``task_engine``：DbosTaskEngine（tasks.sqlite CRUD/对账/审批落库）。

下方 re-export 保持 ``bacmap.tasks.engine.dbos_engine`` 的模块契约不变
（测试与既有导入路径继续生效）。
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import logging
import os
import socket
import sqlite3
import stat
import threading
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlparse
from uuid import NAMESPACE_URL, uuid5

from dbos import DBOS

from bacmap.tasks.spec import Approval, TaskId, TaskState  # noqa: F401 — re-export（模块契约）

logger = logging.getLogger(__name__)
_DEPLOY_LOCK = threading.RLock()

# --- 拆分模块 re-export（模块契约：测试/既有导入路径不变） ---------------------
from bacmap.tasks.engine._outcomes import (  # noqa: F401,E402
    _APPROVE_FINALIZERS,
    _MINE_INTERNAL_FILES,
    _finalize_curate_approval,
    _finalize_mine_approval,
    _map_workflow_outcome,
    _mine_artifacts,
)
from bacmap.tasks.engine._runtime import (  # noqa: F401,E402
    _dbos_ready,
    init_dbos,
    shutdown_dbos,
)


def _clear_stale_snakemake_locks(home: Path) -> bool:
    """陈旧 snakemake 目录锁清理：本机无 snakemake 进程时锁必为 SIGKILL 残留。

    返回 True 表示已清除（调用方应立即重试）。仍有进程在跑（可能是并发
    analyze 合法持锁）→ False，走正常退避。
    """
    import shutil
    import subprocess as _sp

    try:
        alive = _sp.run(["pgrep", "-x", "snakemake"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return False
    if alive:
        return False

    locks = home / "workflows/bacmap/.snakemake/locks"
    if locks.is_dir():
        shutil.rmtree(locks, ignore_errors=True)
        logger.info("cleared stale snakemake locks (no snakemake process alive)")
        return True
    return False


def _run_targets_with_retry(
    runner: Any,
    targets: list[str],
    cores: int,
    overrides: dict[str, str] | None,
    home: Path,
    task_id: str,
    params: dict[str, Any],
    env_overrides: dict[str, str] | None = None,
    *,
    link_alias: bool = True,
) -> Any:
    """带锁自愈/退避的目标执行（v1.10.23 抽取复用：prelim 与最终两阶段共用）。

    ``link_alias=False`` 用于 reanalyze：latest 别名切换必须在工作流确认任务
    未被取消/暂停之后由外层显式执行，不能在 helper 内部抢先发生。
    """
    import time as _time
    from types import SimpleNamespace

    for attempt in range(4):
        if task_id and _task_state_cancelled(task_id, str(home)):
            return SimpleNamespace(returncode=1, stdout="", stderr="task stopped before run")
        result = runner.run(
            targets=targets,
            cores=cores,
            config_overrides=overrides,
            env_overrides=env_overrides,
        )
        if result.returncode == 0:
            from bacmap.store.results_layout import link_run_results

            if link_alias and task_id and not _task_state_cancelled(task_id, str(home)):
                link_run_results(home, task_id, params["samples"])
            return result
        if task_id and _task_state_cancelled(task_id, str(home)):
            return result
        if "LockException" not in (result.stderr or ""):
            return result
        if _clear_stale_snakemake_locks(home):
            continue
        wait_s = 45 * (attempt + 1)
        logger.warning("snakemake 目录锁被占用（attempt %d/4），%ds 后重试", attempt + 1, wait_s)
        remaining = float(wait_s)
        while remaining > 0:
            if task_id and _task_state_cancelled(task_id, str(home)):
                return result
            step = min(1.0, remaining)
            _time.sleep(step)
            remaining -= step
    return result


def _panel_selection(
    home: Path,
    params: dict[str, Any],
    *,
    fallback_panels: list[str] | None = None,
) -> Any:
    """本次运行的 panel 覆盖（任务参数 > 流程模板编译配置 > 管理员默认值）。"""
    selected = params.get("panel_databases")
    if selected is None and fallback_panels:
        selected = list(fallback_panels)
    if selected is None:
        return None
    from bacmap.core.analysis.database_panels import groups_from_databases
    from bacmap.core.tool_selection import PanelSelection, load_selection

    selection = load_selection(home=home)
    return selection.model_copy(
        update={"panels": PanelSelection(**groups_from_databases(selected))}
    )


def _merge_config(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """深合并两份部署配置（后者覆盖前者），与 Snakefile 的双 configfile 语义一致。"""
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge_config(out[key], value)
        else:
            out[key] = value
    return out


def _deployed_config(deployed: Path) -> dict[str, Any]:
    """读取部署目录的 config.yaml + config.local.yaml（部署本地覆盖优先）。"""
    import yaml

    cfg: dict[str, Any] = {}
    for name in ("config.yaml", "config.local.yaml"):
        path = Path(deployed) / "config" / name
        if not path.is_file():
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:  # 配置不可读时不阻断分析（core 解析有兜底）
            logger.warning("deployed config unreadable: %s", path, exc_info=True)
            continue
        if isinstance(data, dict):
            cfg = _merge_config(cfg, data)
    return cfg


def _snakemake_cores(deployed: Path, params: dict[str, Any]) -> int:
    """``--cores`` = 并发总线程数（v1.10.27）。

    历史上 ``--cores`` 与规则线程都取 ``threads``，因而无法"少线程、多并发"。
    现在优先读部署配置的 ``cores``，缺省回退 ``threads``（旧行为不变）。
    """
    if params.get("cores"):
        try:
            return int(params["cores"])
        except (TypeError, ValueError):
            pass
    cfg = _deployed_config(deployed)
    try:
        return int(cfg.get("cores") or cfg.get("threads", 8))
    except (TypeError, ValueError):
        return 8


def _cohort_targets(  # noqa: C901 — 按物种/reads/ToolSelection 过滤 SNP 与 cgMLST 队列目标
    deployed: Path, params: dict[str, Any], run_dir: Path
) -> list[str]:
    """本次运行的样本所涉及的 cohort 产物（v1.10.28）。

    cohort 规则（cgMLST 距离矩阵/MST/SNP 树）只挂在 Snakefile 的 ``rule all`` 下，
    而引擎按样本传显式目标（``<sample>/report/<sample>_summary.json``）——于是
    ``cgmlst_summary.json`` 从未进入 DAG，cohort 永远不产出。这里按运行样本的
    物种把对应 group 的 cohort 摘要追加为目标；只取与本次样本有交集的组，
    不会把 samples.tsv 里其它批次的样本拖进来。
    """
    import csv as _csv

    samples = params.get("samples") or []
    if not samples:
        return []
    cfg = _deployed_config(deployed)
    tsv = Path(deployed) / "config" / "samples.tsv"
    species: dict[str, str] = {}
    reads: dict[str, bool] = {}
    if tsv.is_file():
        with tsv.open(encoding="utf-8", newline="") as fh:
            for row in _csv.DictReader(fh, delimiter="\t"):
                sid = (row.get("sample") or "").strip()
                if sid:
                    species[sid] = (row.get("species") or "").strip()
                    reads[sid] = bool(
                        (row.get("R1") or "").strip() and (row.get("R2") or "").strip()
                    )

    from bacmap.core.pathogen_registry import (
        get_workflow_tables,
        load_registry,
        resolve_species,
    )
    from bacmap.core.tool_selection import load_selection
    from bacmap.workflow.selection_path import resolve_tool_selection_path

    tables = get_workflow_tables()
    registry = load_registry()
    codes_by_sample = {
        str(s): resolve_species(species.get(str(s), "")) for s in samples
    }
    targets: list[str] = []
    # SNP cohort 摘要只挂 rule all，此前从未作为显式目标传给 Snakemake → 永不产出，
    # 而 ingestion 却在找 snp/*/snp_summary.json。按本次样本（reads 且同 SNP 组 ≥2，
    # 且病原注册表 plan.snp=true）追加目标，与 snp.smk:30-43 严格一致。
    for group, spec in tables.snp_groups.items():
        group_species = set(spec.get("species") or [])
        members: list[str] = []
        for s in samples:
            sid = str(s)
            if not reads.get(sid):
                continue
            code = codes_by_sample.get(sid)
            if not code or code not in group_species:
                continue
            pathogen_spec = registry.pathogens.get(code)
            if pathogen_spec is None or not pathogen_spec.wants("snp"):
                continue
            members.append(sid)
        if len(members) >= 2:
            targets.append(str(Path(run_dir) / "snp" / group / "snp_summary.json"))
    if cfg.get("cgmlst", {}).get("run_cgmlst_cohort"):
        home_raw = str(params.get("home") or "").strip()
        if home_raw:
            project_root = Path(home_raw)
        else:
            raw_pr = str(cfg.get("project_root") or "").strip()
            project_root = (
                Path(raw_pr).expanduser()
                if raw_pr and Path(raw_pr).expanduser().is_absolute()
                else Path(deployed)
            )
        run_sel_path = Path(run_dir) / "tool_selection.yaml"
        sel_path = (
            run_sel_path
            if run_sel_path.is_file()
            else resolve_tool_selection_path(cfg, project_root)
        )
        selection = load_selection(sel_path)

        def _effective_cgmlst_scheme(sample_id: str) -> str:
            code = codes_by_sample.get(sample_id)
            if not code:
                return ""
            plan = selection.effective_gmlst(code, sample=sample_id)
            if "cgmlst" in plan.modes:
                return str(plan.schemes.get("cgmlst", "") or "")
            if "wgmlst" in plan.modes:
                return str(plan.schemes.get("wgmlst", "") or "")
            return ""

        for group, spec in tables.cgmlst_species_groups.items():
            group_species = set(spec.get("species") or [])
            schemes: list[str] = []
            for s in samples:
                sid = str(s)
                if codes_by_sample.get(sid) not in group_species:
                    continue
                scheme = _effective_cgmlst_scheme(sid)
                if scheme:
                    schemes.append(scheme)
            # 与 cgmlst.smk:236-277 保持一致：至少 2 株启用了 cgmlst/wgmlst 且共享
            # 同一个非空 scheme 才构成 cohort 目标。
            if len(schemes) >= 2 and len(set(schemes)) == 1:
                targets.append(str(Path(run_dir) / "cgmlst" / group / "cgmlst_summary.json"))
    return targets


def _write_run_samples(deployed: Path, params: dict[str, Any], run_dir: Path) -> Path | None:
    """生成本次运行专属 samples.tsv（仅含 params.samples 行）。

    snp.smk / cgmlst.smk 的分组样本从 ``SAMPLES`` 派生；不限定的话，引擎请求
    cohort 目标会把 samples.tsv 中其它批次的样本一起拖进 DAG。
    """
    tsv = Path(deployed) / "config" / "samples.tsv"
    samples = [str(item) for item in (params.get("samples") or [])]
    if not tsv.is_file() or not samples:
        return None
    wanted = set(samples)
    try:
        with tsv.open(encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh, delimiter="\t")
            fieldnames = reader.fieldnames
            if not fieldnames:
                return None
            rows = [
                row for row in reader
                if (row.get("sample") or "").strip() in wanted
            ]
    except OSError:
        logger.warning("cannot read samples.tsv for run scoping", exc_info=True)
        return None
    if not rows:
        return None
    target = run_dir / ".bacmap_samples.tsv"
    tmp = run_dir / f".bacmap_samples.{os.getpid()}.tmp"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(
                fh, fieldnames=fieldnames, delimiter="\t", extrasaction="ignore"
            )
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        logger.warning("cannot write run-scoped samples.tsv", exc_info=True)
        return None
    return target


def _deploy_for_home(home: Path) -> Path:
    """以显式引擎 home 为 project_root/WORKFLOWS_DIR 幂等部署工作流模板。

    ``workflow.runner.deploy`` 目前没有 home 参数、只读模块全局 BACMAP_HOME/
    WORKFLOWS_DIR；任务层在锁内临时绑定到本引擎 home（并恢复），确保
    ``--home`` 实例的部署/config/project_root 不会被串到全局 home。
    （跨范围后续：建议 workflow.runner.deploy 原生接受 home=... 参数。）
    """
    import bacmap.workflow.runner as wf_runner

    home = Path(home).resolve()
    with _DEPLOY_LOCK:
        old_home = getattr(wf_runner, "BACMAP_HOME", None)
        old_workflows = getattr(wf_runner, "WORKFLOWS_DIR", None)
        wf_runner.BACMAP_HOME = home
        wf_runner.WORKFLOWS_DIR = home / "workflows"
        try:
            deployed = wf_runner.deploy()
        finally:
            if old_home is not None:
                wf_runner.BACMAP_HOME = old_home
            if old_workflows is not None:
                wf_runner.WORKFLOWS_DIR = old_workflows
    return Path(deployed)


def _verify_deployed_project_root(deployed: Path, home: Path) -> None:
    """部署配置 project_root 与引擎 home 不一致时 fail-closed（而非仅告警）。"""
    cfg = _deployed_config(deployed)
    if not cfg or "project_root" not in cfg:
        return
    raw = str(cfg.get("project_root") or "").strip()
    if not raw:
        return
    root = Path(raw).expanduser()
    root = (
        root.resolve()
        if root.is_absolute()
        else (Path(deployed) / root).resolve()
    )
    if root != Path(home).resolve():
        raise RuntimeError(
            f"deployed workflow project_root {root} does not match engine home "
            f"{Path(home).resolve()}; refusing to run (misconfigured --home/BACMAP_HOME)"
        )


def _merge_task_tool_params(
    compiled: dict[str, Any], raw_tool_params: Any
) -> dict[str, Any]:
    """把任务级类型化 ``tool_params`` 合并到 ``compiled_config``（任务显式覆盖优先于模板）。"""
    if not isinstance(raw_tool_params, dict):
        return {}
    applied: dict[str, Any] = {}
    tools_cfg = compiled.get("tools")
    merged_tools: dict[str, dict[str, Any]] = (
        {
            str(k): dict(v)
            for k, v in tools_cfg.items()
            if isinstance(v, dict)
        }
        if isinstance(tools_cfg, dict)
        else {}
    )
    for tool_name, section in raw_tool_params.items():
        if not isinstance(section, dict) or not section:
            continue
        sec_clean = {k: v for k, v in section.items() if v is not None}
        if not sec_clean:
            continue
        applied[str(tool_name)] = dict(sec_clean)
        if tool_name == "fastp" and "kraken2_prefilter" in sec_clean:
            compiled["kraken2_prefilter"] = bool(sec_clean.pop("kraken2_prefilter"))
        if sec_clean:
            merged_tools.setdefault(str(tool_name), {}).update(sec_clean)
    if merged_tools:
        compiled["tools"] = merged_tools
    return applied


def _resolve_analyze_pipeline_state(
    home: Path,
    params: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    """统一编译 analyze 运行期流程状态（供运行时清单与 preflight 共用，避免逻辑漂移）。"""
    from bacmap.core.pipeline.definitions import apply_skip_steps
    from bacmap.store.pipelines import build_runtime_manifest

    manifest = build_runtime_manifest(home, params.get("pipeline"))
    compiled: dict[str, Any] = dict(manifest.get("compiled_config") or {})
    if isinstance(compiled.get("tools"), dict):
        compiled["tools"] = {
            str(k): dict(v) if isinstance(v, dict) else v
            for k, v in compiled["tools"].items()
        }
    mods = set(manifest.get("enabled_modules") or [])

    skip_steps = [
        str(s).strip()
        for s in (params.get("skip_steps") or [])
        if str(s).strip()
    ]
    if skip_steps:
        mods = apply_skip_steps(mods, skip_steps)

    # 模板未包含 annotation 或任务显式跳过（annotation=False / skip_steps 含 annotation）时关闭。
    annotation = bool(params.get("annotation", True)) and ("annotation" in mods)
    if not annotation:
        mods.discard("annotation")

    species_mode = str(
        params.get("species_mode")
        or compiled.get("species_mode")
        or cfg.get("species_mode")
        or "marker"
    )
    species_escalation = (
        bool(params.get("species_escalation"))
        if params.get("species_escalation") is not None
        else bool(compiled.get("species_escalation", cfg.get("species_escalation", False)))
    )
    species_mode_max = str(
        params.get("species_mode_max")
        or compiled.get("species_mode_max")
        or cfg.get("species_mode_max")
        or "all"
    )
    from bacmap.core.analysis.species_modes import parse_species_dbs

    raw_species_db = (
        params.get("species_db")
        if params.get("species_db")
        else (
            compiled.get("species_db")
            if compiled.get("species_db")
            else cfg.get("species_db")
        )
    )
    species_db = parse_species_dbs(raw_species_db) if raw_species_db else []
    if "taxonomy_validate" in skip_steps:
        taxonomy_validation = False
    elif params.get("taxonomy_validation") is not None:
        taxonomy_validation = bool(params["taxonomy_validation"])
    elif "taxonomy_validate" in mods:
        taxonomy_validation = True
    else:
        taxonomy_validation = bool(
            compiled.get("taxonomy_validation", cfg.get("taxonomy_validation", False))
        )
    if taxonomy_validation:
        mods.add("taxonomy_validate")
    else:
        mods.discard("taxonomy_validate")

    applied_tool_params = _merge_task_tool_params(compiled, params.get("tool_params"))
    input_assumptions = [
        str(item).strip()
        for item in (params.get("input_assumptions") or [])
        if str(item).strip()
    ]

    compiled["annotation"] = annotation
    compiled["species_mode"] = species_mode
    compiled["species_escalation"] = species_escalation
    compiled["species_mode_max"] = species_mode_max
    if species_db:
        compiled["species_db"] = species_db
    compiled["taxonomy_validation"] = taxonomy_validation
    compiled["snv_enabled"] = ("snv_ska" in mods) or ("checkm2_qc" in mods)
    compiled["snv_ska_enabled"] = "snv_ska" in mods
    manifest["enabled_modules"] = sorted(mods)
    manifest["compiled_config"] = compiled
    manifest["skip_steps"] = skip_steps
    manifest["tool_params"] = applied_tool_params
    manifest["input_assumptions"] = input_assumptions

    request_meta = {
        "samples": list(params.get("samples") or []),
        "pipeline": manifest["pipeline_name"],
        "enabled_modules": sorted(mods),
        "skip_steps": skip_steps,
        "tool_params": applied_tool_params,
        "input_assumptions": input_assumptions,
        "annotation": annotation,
        "species_mode": species_mode,
        "species_escalation": species_escalation,
        "species_mode_max": species_mode_max,
        "species_db": species_db,
        "taxonomy_validation": taxonomy_validation,
    }
    return manifest, mods, request_meta


def _prepare_pipeline_runtime(
    home: Path,
    run_dir: Path,
    params: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[dict[str, Any], set[str], dict[str, str], dict[str, Any]]:
    """编译 analyze 声明式流程清单并合并默认选项（任务显式参数优先于流程模板）。"""
    manifest, mods, request_meta = _resolve_analyze_pipeline_state(home, params, cfg)
    compiled = manifest["compiled_config"]
    annotation = bool(request_meta["annotation"])
    species_escalation = bool(request_meta["species_escalation"])
    taxonomy_validation = bool(request_meta["taxonomy_validation"])

    manifest_path = run_dir / ".bacmap_pipeline.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    env_overrides = {
        "BACMAP_ANNOTATION_ENABLED": "1" if annotation else "0",
        "BACMAP_HOME": str(home),
        "BACMAP_PIPELINE_MANIFEST": str(manifest_path),
        "BACMAP_TAXONOMY_VALIDATION": "1" if taxonomy_validation else "0",
    }
    if params.get("species_escalation") is not None or "species_escalation" in compiled:
        env_overrides["BACMAP_SPECIES_ESCALATION"] = "1" if species_escalation else "0"
    if request_meta.get("species_db"):
        env_overrides["BACMAP_SPECIES_DB"] = json.dumps(
            request_meta["species_db"], ensure_ascii=False
        )
    return manifest, mods, env_overrides, request_meta


def _effective_genome_qc_config(
    cfg: dict[str, Any], compiled: dict[str, Any]
) -> Any:
    """合并工作流与流程模板的 ``genome_qc`` / ``snv`` 阈值。"""
    from bacmap.core.analysis.genome_qc import GenomeQcConfig

    merged_cfg: dict[str, Any] = {}
    base_gqc = cfg.get("genome_qc")
    comp_gqc = compiled.get("genome_qc")
    if isinstance(base_gqc, dict) or isinstance(comp_gqc, dict):
        gqc_map = dict(base_gqc) if isinstance(base_gqc, dict) else {}
        if isinstance(comp_gqc, dict):
            gqc_map.update(comp_gqc)
        merged_cfg["genome_qc"] = gqc_map
    base_snv = cfg.get("snv")
    comp_snv = compiled.get("snv")
    if isinstance(base_snv, dict) or isinstance(comp_snv, dict):
        snv_map = dict(base_snv) if isinstance(base_snv, dict) else {}
        if isinstance(comp_snv, dict):
            snv_map.update(comp_snv)
        merged_cfg["snv"] = snv_map
    return GenomeQcConfig.from_workflow_config(merged_cfg)


def _checkm2_gate_runtime_ready() -> bool:
    """本机是否已安装 checkm2 与 CHECKM2DB（仅在就绪时激活 Stage 0 预门控）。"""
    from bacmap.core.analysis.genome_qc import checkm2_runtime_ready

    binary, db_path = checkm2_runtime_ready()
    return binary is not None and db_path is not None


def _emit_genome_qc_alert(
    home: Path, task_id: str, sample_id: str, verdict: Any
) -> None:
    """将红/黄基因组质控警告写入事件日志（供 Web LIVE WIRE 与任务时间线即时提示）。"""
    db = home / "tasks.sqlite"
    if not db.is_file():
        return
    try:
        from bacmap.tasks.events import EventLog, EventType
        from bacmap.tools.spec import DataClass

        EventLog(db).append(
            EventType.GENOME_QC_ALERT,
            task_id=task_id or None,
            actor="checkm2_qc",
            data_class=DataClass.D2,
            idempotency_key=f"genome_qc:{task_id or 'run'}:{sample_id}:{verdict.status}",
            payload={
                "sample_id": sample_id,
                "status": str(verdict.status),
                "label": str(verdict.label),
                "completeness": verdict.completeness,
                "contamination": verdict.contamination,
                "blocked": bool(verdict.blocks_downstream),
                "reasons": list(verdict.reasons),
            },
        )
    except Exception:
        logger.warning("failed to record genome.qc_alert for %s", sample_id, exc_info=True)


def _write_red_blocked_summary(
    run_dir: Path,
    sample: str,
    checkm2_payload: dict[str, Any],
    verdict: Any,
) -> None:
    """为红色未通过 CheckM2 质控的基因组写出阻断摘要，不含任何下游分型/耐药/注释结果。"""
    from bacmap.core.analysis.assembly_qc import from_seqkit_tsv

    sample_dir = run_dir / sample
    asm_stats_path = sample_dir / "assembly" / "assembly_stats.tsv"
    quast_path = sample_dir / "assembly" / "quast" / "report.tsv"
    contig_stats_path = sample_dir / "assembly" / "contig_stats.tsv"

    asm_text = (
        asm_stats_path.read_text(encoding="utf-8", errors="replace").strip()
        if asm_stats_path.is_file()
        else ""
    )
    quast_text = (
        quast_path.read_text(encoding="utf-8", errors="replace").strip()
        if quast_path.is_file()
        else ""
    )
    contig_metrics = (
        from_seqkit_tsv(str(contig_stats_path)) if contig_stats_path.is_file() else None
    )
    verdict_dict = verdict.model_dump(mode="json")
    steps: dict[str, Any] = {
        "qc": {"after_filtering": {}, "before_filtering": {}},
        "assembly": asm_text,
        "checkm2": checkm2_payload,
        "genome_qc": verdict_dict,
        "species": {
            "verdict": "QC_BLOCKED",
            "status": "blocked_by_checkm2_qc",
            "reasons": list(verdict.reasons),
        },
        "mlst": {"st": "N/A", "scheme": "", "alleles": {}},
        "amr": {},
        "plasmid": {},
    }
    if quast_text:
        steps["assembly_quast"] = quast_text
    if contig_metrics:
        steps["assembly_contig_stats"] = contig_metrics
    summary_payload = {
        "sample": sample,
        "qc_blocked": True,
        "genome_qc": verdict_dict,
        "steps": steps,
    }
    out_path = sample_dir / "report" / f"{sample}_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, out_path)


def _run_checkm2_pre_gate(
    *,
    runner: Any,
    home: Path,
    deployed: Path,
    run_dir: Path,
    task_id: str,
    params: dict[str, Any],
    pipeline_mods: set[str],
    compiled_cfg: dict[str, Any],
    cfg: dict[str, Any],
    cores: int,
    overrides: dict[str, str],
    env_overrides: dict[str, str],
) -> tuple[Any | None, list[str], list[str]]:
    """Stage 0（仅在本机已安装 checkm2 + CHECKM2DB 时运行）：组装/直入 FASTA 先过 CheckM2 门。

    返回 ``(early_result_or_None, passed_samples, red_samples)``：
    - ``green`` / ``yellow`` / ``unchecked`` → 进入 ``passed_samples`` 继续下游分析（黄灯发警告）；
    - ``red`` → 写入阻断摘要并从 ``passed_samples`` 剔除，绝不进入分型/耐药/cgMLST/SNP/注释/SKA2。
    """
    all_samples = list(params.get("samples") or [])
    gqc_cfg = _effective_genome_qc_config(cfg, compiled_cfg)
    if (
        not all_samples
        or "checkm2_qc" not in pipeline_mods
        or not gqc_cfg.enabled
        or not _checkm2_gate_runtime_ready()
    ):
        return None, all_samples, []

    from bacmap.core.analysis.genome_qc import evaluate_genome_qc

    _progress(params, "checkm2_qc")
    qc_targets = [str(run_dir / s / "qc" / "checkm2.json") for s in all_samples]
    qc_res = _run_targets_with_retry(
        runner,
        qc_targets,
        cores,
        overrides,
        home,
        task_id,
        params,
        env_overrides,
        link_alias=False,
    )
    if (task_id and _task_state_cancelled(task_id, str(home))) or qc_res.returncode != 0:
        return qc_res, [], []

    passed_samples: list[str] = []
    red_samples: list[str] = []
    red_records: dict[str, tuple[dict[str, Any], Any]] = {}
    for sample in all_samples:
        cpath = run_dir / sample / "qc" / "checkm2.json"
        raw_payload: dict[str, Any] = {}
        if cpath.is_file():
            try:
                loaded = json.loads(cpath.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_payload = loaded
            except (OSError, ValueError):
                raw_payload = {}
        verdict = evaluate_genome_qc(raw_payload, gqc_cfg)
        if verdict.status in {"red", "yellow"}:
            _emit_genome_qc_alert(home, task_id, sample, verdict)
        if verdict.blocks_downstream:
            red_samples.append(sample)
            red_records[sample] = (raw_payload, verdict)
        else:
            passed_samples.append(sample)

    if red_samples:
        red_asm_targets: list[str] = []
        for sample in red_samples:
            red_asm_targets.extend(
                [
                    str(run_dir / sample / "assembly" / "assembly_stats.tsv"),
                    str(run_dir / sample / "assembly" / "quast" / "report.tsv"),
                    str(run_dir / sample / "assembly" / "contig_stats.tsv"),
                ]
            )
        asm_res = _run_targets_with_retry(
            runner,
            red_asm_targets,
            cores,
            overrides,
            home,
            task_id,
            params,
            env_overrides,
            link_alias=False,
        )
        if task_id and _task_state_cancelled(task_id, str(home)):
            return asm_res, [], red_samples
        for sample in red_samples:
            raw_payload, verdict = red_records[sample]
            _write_red_blocked_summary(run_dir, sample, raw_payload, verdict)
        if not passed_samples:
            from types import SimpleNamespace

            return SimpleNamespace(returncode=0, stdout="", stderr=""), [], red_samples

    return None, passed_samples, red_samples


def _filtered_cohort_targets(
    deployed: Path,
    params: dict[str, Any],
    run_dir: Path,
    pipeline_mods: set[str],
) -> list[str]:
    cohort_tgts = _cohort_targets(deployed, params, run_dir)
    if "snp" not in pipeline_mods:
        cohort_tgts = [t for t in cohort_tgts if "/snp/" not in t]
    if "cgmlst" not in pipeline_mods:
        cohort_tgts = [t for t in cohort_tgts if "/cgmlst/" not in t]
    return cohort_tgts


def _build_filtered_run_targets(
    *,
    deployed: Path,
    run_dir: Path,
    params: dict[str, Any],
    request_meta: dict[str, Any],
    pipeline_mods: set[str],
    active_samples: list[str],
    overrides: dict[str, str],
) -> tuple[list[str], list[str]]:
    """红色基因组剔除后，重建仅含通过样本的 samples.tsv、request manifest 与 Snakemake 目标。"""
    filtered_params = {**params, "samples": active_samples}
    filtered_samples_tsv = _write_run_samples(deployed, filtered_params, run_dir)
    if filtered_samples_tsv is not None:
        overrides["samples_file"] = str(filtered_samples_tsv)
    try:
        filtered_req = {**request_meta, "samples": active_samples}
        (run_dir / ".bacmap_request.json").write_text(
            json.dumps(filtered_req, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        logger.warning("cannot update filtered request manifest", exc_info=True)
    prelim_targets = [
        str(run_dir / s / "report" / f"{s}_summary.prelim.json")
        for s in active_samples
    ]
    targets = [
        str(run_dir / s / "report" / f"{s}_summary.json")
        for s in active_samples
    ]
    targets += _filtered_cohort_targets(deployed, filtered_params, run_dir, pipeline_mods)
    return prelim_targets, targets


def _run_snakemake(params: dict[str, Any]) -> Any:
    from bacmap.workflow.runner import WorkflowRunner

    home = Path(params["home"])
    # home-scoped deploy：全新 home 下 <home>/workflows/bacmap 不存在时由
    # deploy() 幂等复制模板并把 config.yaml 的 project_root 重写为该 home。
    deployed = _deploy_for_home(home)
    if deployed != home / "workflows" / "bacmap":
        logger.warning(
            "engine home %s 与规范部署目录 %s 不一致（BACMAP_HOME 未对齐？）", home, deployed
        )
    _verify_deployed_project_root(deployed, home)
    from bacmap.store.results_layout import link_run_results, run_results_dir

    task_id = str(params.get("task_id", ""))
    run_dir = run_results_dir(home, task_id) if task_id else home / "results"
    run_dir.mkdir(parents=True, exist_ok=True)
    cfg = _deployed_config(deployed)
    _pm, pipeline_mods, env_overrides, request_meta = _prepare_pipeline_runtime(
        home, run_dir, params, cfg
    )
    # 供 Snakemake 的 database_preflight 规则读取本次真实样本子集（而不是
    # 全量 samples.tsv），直跑场景也有一致的缺库检查。
    try:
        (run_dir / ".bacmap_request.json").write_text(
            json.dumps(request_meta, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        logger.warning("cannot write run request manifest for preflight", exc_info=True)
    runner = WorkflowRunner(deployed_dir=deployed, timeout=params.get("timeout", 12 * 3600))
    # v1.10.23 流式两阶段：阶段1 目标=prelim summary（快步骤：物种/分型/AMR，
    # 分钟级）→ 完成即出初步报告（web 可见）；阶段2 目标=最终 summary
    # （注释 Bakta/eggNOG 在此自然垫底）→ 完整报告升级。
    prelim_targets = [
        str(run_dir / s / "report" / f"{s}_summary.prelim.json") for s in params["samples"]
    ]
    targets = [str(run_dir / s / "report" / f"{s}_summary.json") for s in params["samples"]]
    targets += _filtered_cohort_targets(deployed, params, run_dir, pipeline_mods)
    # 同一部署目录有 Snakemake 目录锁：并发 analyze（TUI+CLI 同时提交是合法用户行为）
    # 会撞 LockException——退避重试而非直接失败（v1.4.39）。

    overrides = {"workdir": f"results/runs/{task_id}"} if task_id else {}
    overrides["project_root"] = str(home)
    if request_meta.get("species_mode"):
        overrides["species_mode"] = str(request_meta["species_mode"])
    if request_meta.get("species_mode_max"):
        overrides["species_mode_max"] = str(request_meta["species_mode_max"])
    run_samples = _write_run_samples(deployed, params, run_dir)
    if run_samples is not None:
        overrides["samples_file"] = str(run_samples)
    # v1.10.72：用户在提交时勾选或流程模板指定的毒力/耐药/质粒面板 → 运行专属
    # tool_selection.yaml（保留管理员默认的物种特异库与 gmlst 选择）。
    raw_compiled_panels = (_pm.get("compiled_config") or {}).get("panel_databases")
    fallback_panels = (
        [str(d) for d in raw_compiled_panels]
        if isinstance(raw_compiled_panels, list) and raw_compiled_panels
        else None
    )
    selection = _panel_selection(home, params, fallback_panels=fallback_panels)
    if selection is not None:
        from bacmap.core.tool_selection import write_selection

        selection_path = run_dir / "tool_selection.yaml"
        write_selection(selection, selection_path, backup=False)
        overrides["tool_selection"] = str(selection_path)
    # Host-aware budget (v1.10.72): fixed threads/cores are unsafe on a 30 GB
    # workstation or while the LLM/Web UI is busy.  The plan caps the
    # deployment maxima by available RAM, current load and requested profile;
    # the same values also feed Snakemake's mem_mb scheduler.
    from bacmap.core.resources import detect_resources, plan_resources

    configured_cores = _snakemake_cores(deployed, {})
    try:
        configured_threads = int(cfg.get("threads") or configured_cores)
    except (TypeError, ValueError):
        configured_threads = configured_cores
    resource_plan = plan_resources(
        detect_resources(home),
        profile=str(params.get("resource_profile") or cfg.get("resource_profile") or "auto"),
        configured_cores=configured_cores,
        configured_threads=configured_threads,
        requested_cores=params.get("cores"),
        requested_threads=params.get("threads"),
    )
    cores = resource_plan.cores
    overrides["threads"] = str(resource_plan.threads)
    env_overrides["BACMAP_SNAKEMAKE_MEM_MB"] = str(resource_plan.mem_budget_mb)
    logger.info(
        "resource plan: cores=%d threads=%d mem_mb=%d profile=%s (%s)",
        resource_plan.cores,
        resource_plan.threads,
        resource_plan.mem_budget_mb,
        resource_plan.profile,
        resource_plan.reason,
    )
    # 步级实时推送（v1.10.x）：runner.run() 整包阻塞期间，daemon 线程轮询
    # run 目录产物——物种/MLST/耐药等快步骤一落盘就写 task.step 富化事件，
    # 前端经 SSE 渐进渲染，不再等整条管线跑完。事件是观察不是真相：
    # watcher 任何失败都不影响分析本身。
    from bacmap.tasks.engine.step_watch import StepWatcher

    watcher = StepWatcher(
        home=home,
        task_id=task_id,
        run_dir=run_dir,
        samples=list(params.get("samples") or []),
    )
    watcher.start()
    try:
        # 阶段0（条件启用）：本机安装 checkm2 时，FASTA 直入或组装完成后先过 CheckM2
        # 红/黄/绿质控门；红色基因组生成阻断摘要并剔除出后续所有下游分析。
        early_result, active_samples, red_samples = _run_checkm2_pre_gate(
            runner=runner,
            home=home,
            deployed=deployed,
            run_dir=run_dir,
            task_id=task_id,
            params=params,
            pipeline_mods=pipeline_mods,
            compiled_cfg=dict(_pm.get("compiled_config") or {}),
            cfg=cfg,
            cores=cores,
            overrides=overrides,
            env_overrides=env_overrides,
        )
        if early_result is not None:
            result = early_result
        else:
            if red_samples:
                prelim_targets, targets = _build_filtered_run_targets(
                    deployed=deployed,
                    run_dir=run_dir,
                    params=params,
                    request_meta=request_meta,
                    pipeline_mods=pipeline_mods,
                    active_samples=active_samples,
                    overrides=overrides,
                )

            # 阶段1：prelim（快步骤）。失败不致命——最终阶段会重跑并补全；
            # 成功即建立扁平别名（web 立即可读 live 步骤状态与 prelim 报告）。
            prelim = _run_targets_with_retry(
                runner,
                prelim_targets,
                cores,
                overrides,
                home,
                task_id,
                params,
                env_overrides,
            )
            if task_id and _task_state_cancelled(task_id, str(home)):
                return prelim
            if prelim.returncode == 0:
                _progress(params, "prelim_ready")
            # 阶段2：最终 summary（注释在此自然垫底）+ 失败语义与历史一致。
            result = _run_targets_with_retry(
                runner, targets, cores, overrides, home, task_id, params, env_overrides
            )
    finally:
        # stop() 收尾会做最后一次强制扫描，补齐末段落盘产物的步级事件。
        watcher.stop()
    if result.returncode == 0:
        if task_id and not _task_state_cancelled(task_id, str(home)):
            link_run_results(home, task_id, params["samples"])
        return result
    return result


def _run_results_base(home: Path, run_dir_s: str | None) -> Path:
    """本次运行的物理结果目录；目录不存在时回落旧扁平布局（仅兼容夹具/旧任务）。

    真实分析在启动 Snakemake 前就创建 ``results/runs/<task_id>/``，因此生产路径
    一旦有 run 目录就只读它，绝不跟随可能已被并发任务重链的"最新运行"别名。
    """
    if run_dir_s:
        rd = Path(run_dir_s)
        if rd.is_dir():
            return rd
    return home / "results"


def _load_summary(home: Path, sample: str, run_dir: Path | None = None) -> dict[str, Any]:
    """读取样本 summary；``run_dir`` 存在时只读该次运行的物理目录（v1.9.3）。"""
    base = _run_results_base(home, str(run_dir) if run_dir is not None else None)
    p = base / sample / "report" / f"{sample}_summary.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _fastqs(home: Path, samples: list[str]) -> list[Path]:
    """样本输入文件解析：samples.tsv 登记优先（路径相对部署目录 workflows/bacmap），
    gs/ 约定布局回退——登记在任意位置的样本不再丢失 input_files（C4 证据链）。
    v1.4.33：assembly 直入样本（无 R1/R2，登记 assembly 列）以 FASTA 入证据链。"""
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    registered: dict[str, tuple[str, str]] = {}
    registered_asm: dict[str, str] = {}
    if tsv.is_file():
        with tsv.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                sid = (row.get("sample") or "").strip()
                r1 = (row.get("R1") or "").strip()
                r2 = (row.get("R2") or "").strip()
                asm = (row.get("assembly") or "").strip()
                if sid and r1 and r2:
                    registered[sid] = (r1, r2)
                elif sid and asm:
                    registered_asm[sid] = asm
    out: list[Path] = []
    for s in samples:
        if s in registered:
            # samples.tsv 的相对路径基准是 PROJECT_ROOT（BACMAP_HOME），与 Snakefile
            # 的 r1_path/r2_path 一致；此前按部署目录解析会漏掉证据链 input_files。
            pair = [home / p for p in registered[s]]
        elif s in registered_asm:
            # assembly 直入：与 Snakefile assembly_path 同约定（相对 BACMAP_HOME）
            pair = [home / registered_asm[s]]
        else:
            pair = [home / "gs" / s / f"{s}_{r}.fastq.gz" for r in ("R1", "R2")]
        out.extend(f for f in pair if f.exists())
    return out


# ---------------------------------------------------------------------------
# DBOS steps（模块级装饰：步骤身份稳定，崩溃恢复可对齐）
# ---------------------------------------------------------------------------


def _memory_arbiter(home: Path | None = None) -> Any:
    """构建本地模型资源仲裁器（ADR-17 / §4.5 ``[llm.resources]``）。

    模型与管线同机（co_located=true）时启用：内存密集步骤前检查可用内存，
    不足则 POST /unload 释放 Strata，步骤后 /load 恢复；模型独立主机或仅配置
    云端端点时直通。测试可 monkeypatch 本函数以隔离内存探测与网络。
    """
    from bacmap.agent.llm.arbitration import StrataArbiter
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.config import config_path

    cfg = load_llm_config(config_path(home))
    if not cfg.resources.co_located:
        return StrataArbiter(enabled=False)
    local_endpoints = [
        ep
        for ep in cfg.endpoints.values()
        if ep.enabled and ep.location in {"local", "lan"}
    ]
    strata = cfg.endpoints.get("strata")
    endpoint = (
        strata
        if strata is not None and strata.enabled and strata.location in {"local", "lan"}
        else (local_endpoints[0] if local_endpoints else None)
    )
    if endpoint is None:
        if cfg.endpoints:
            # Only cloud/disabled endpoints are configured; never probe a cloud URL
            # as a local Strata admin endpoint.
            return StrataArbiter(enabled=False)
        admin_url = "http://127.0.0.1:8080"
    elif endpoint.admin_url:
        admin_url = endpoint.admin_url
    else:
        admin_url = endpoint.base_url.rstrip("/")
        if admin_url.endswith("/v1"):
            admin_url = admin_url[: -len("/v1")]
    return StrataArbiter(
        admin_url=admin_url,
        enabled=True,
        min_free_gb=cfg.resources.min_free_ram_gb_for_heavy_steps,
    )


_DEFAULT_MEMORY_ARBITER = _memory_arbiter


def _memory_arbiter_for(home: Path | None) -> Any:
    if _memory_arbiter is _DEFAULT_MEMORY_ARBITER:
        return _memory_arbiter(home)
    return _memory_arbiter()


def _progress(params: dict[str, Any], step: str) -> None:
    try:
        from bacmap.tasks.engine._progress import record_step

        record_step(Path(params["home"]), str(params.get("task_id", "")), step)
    except Exception:  # 进度只是展示信息：记录失败只告警，不得影响分析
        logger.warning("progress record failed at step %s", step, exc_info=True)


@DBOS.step()
def _step_run(params: dict[str, Any]) -> dict[str, Any]:
    """跑管线并回传**真实执行区间**（v1.10.25）。

    时间戳在 step 内取：step 结果被 DBOS 记忆化，工作流重放时直接复用，
    不会产生新的"开始/结束"时间。
    """
    started_at = datetime.now(UTC)
    try:
        _progress(params, "pipeline")
        home_p = Path(params["home"]) if params.get("home") else None
        with _memory_arbiter_for(home_p).heavy_step():
            proc = _run_snakemake(params)
    except Exception as exc:  # 记录而非静默：失败以 FAILED + message 呈现，不留裸 DBOS 堆栈
        logger.exception("analyze step failed")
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


def _run_times(
    run_result: dict[str, Any], params: dict[str, Any]
) -> tuple[datetime | None, datetime | None]:
    """``_step_run`` 结果 → (started_at, finished_at)；缺失时退回提交时间。"""

    def _parse(value: Any) -> datetime | None:
        try:
            return datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None

    started = _parse(run_result.get("started_at")) or _parse(params.get("submitted_at"))
    ended = _parse(run_result.get("ended_at"))
    return started, ended


def _latest_baseline_version(home: Path) -> str | None:
    db = home / "baseline.sqlite"
    if not db.is_file():
        return None
    from bacmap.store._sqlite import sqlite_ro_uri

    try:
        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=10)) as conn:
            row = conn.execute(
                "SELECT MAX(version) FROM baseline_releases"
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    try:
        return f"v{int(row[0])}"
    except (TypeError, ValueError):
        return None


@DBOS.step()
def _step_create_run(params: dict[str, Any]) -> dict[str, Any]:
    from bacmap.store import runs

    _progress(params, "run_record")
    home = Path(params["home"])
    # 真实执行区间由 _step_run 产出、经 params["_run_times"] 传入（v1.10.25）；
    # 本 step 保持单参签名，测试对它的 monkeypatch 契约不变。
    started_at, finished_at = _run_times(params.get("_run_times") or {}, params)
    baseline_version = (
        str(params.get("baseline_version") or "") or _latest_baseline_version(home)
    )
    run = runs.create_run(
        workflow="bacmap",
        workflow_dir=home / "workflows" / "bacmap",
        strain_ids=params["samples"],
        input_files=_fastqs(home, params["samples"]),
        db_path=home / "runs.sqlite",
        task_id=params.get("task_id", ""),
        started_at=started_at,
        finished_at=finished_at,
        base_run_id=str(params.get("base_run_id") or ""),
        reanalysis_steps=list(params.get("steps") or []),
        baseline_version=baseline_version or None,
    )
    return {"run_id": run.run_id}


def mark_task_terminal(home: Path, task_id: str, result: dict[str, Any]) -> bool:
    """把工作流终态写回 ``tasks.sqlite``；返回是否真的发生了状态迁移（v1.10.25）。

    历史行为：终态只在 ``DbosTaskEngine.status()`` 被读取时才对账写入——任务
    00:26 已跑完，库里却直到 06:21 有人打开界面才变成 succeeded，运行记录
    因此显示错误的结束时间。终态必须在工作流结束时落库；读取侧对账保留为
    崩溃/恢复兜底（条件更新保证终态不被降级）。
    """
    from bacmap.tasks.events import EventLog, EventType
    from bacmap.tools.spec import DataClass

    if not task_id:
        return False
    mapped = _map_workflow_outcome("SUCCESS", result, None)
    if mapped is None:
        return False
    state, message = mapped
    db = Path(home) / "tasks.sqlite"
    if not db.is_file():
        return False
    from bacmap.tasks import notifications

    event_log = EventLog(db)
    # 状态迁移 + TASK_STATE 事件 + finished 通知同事务提交（崩溃可重试且不丢
    # 事件/通知）；网络投递由后台 notifier 负责，绝不在 DBOS 步骤里同步 HTTP。
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks)")}
        has_fin = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='approval_finalizations'"
            ).fetchone()
        )
        fin_guard = (
            " AND NOT EXISTS (SELECT 1 FROM approval_finalizations"
            " WHERE task_id = tasks.task_id AND status = 'pending')"
            if has_fin
            else ""
        )
        now = datetime.now(UTC).isoformat()
        terminal = state.value in {"succeeded", "failed", "cancelled"}
        conn.execute("BEGIN IMMEDIATE")
        try:
            if "finished_at" in cols and terminal:
                changed = (
                    conn.execute(
                        "UPDATE tasks SET state = ?, message = COALESCE(?, message),"  # noqa: S608
                        " updated_at = ?, finished_at = CASE WHEN finished_at IS NULL"
                        " OR finished_at = '' THEN ? ELSE finished_at END"
                        " WHERE task_id = ? AND state = ?" + fin_guard,
                        (state.value, message, now, now, task_id, "running"),
                    ).rowcount
                    > 0
                )
            else:
                changed = (
                    conn.execute(
                        "UPDATE tasks SET state = ?, message = COALESCE(?, message),"  # noqa: S608
                        " updated_at = ? WHERE task_id = ? AND state = ?" + fin_guard,
                        (state.value, message, now, task_id, "running"),
                    ).rowcount
                    > 0
                )
            if changed:
                task_type_row = conn.execute(
                    "SELECT task_type FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
                task_type = (
                    str(task_type_row[0])
                    if task_type_row is not None and task_type_row[0]
                    else ""
                )
                event_payload: dict[str, Any] = {
                    "state": state.value,
                    "message": message or "",
                }
                if task_type:
                    event_payload["task_type"] = task_type
                affected = result.get("affected_strain_ids")
                if isinstance(affected, list):
                    event_payload["affected_strain_ids"] = [
                        str(item) for item in affected if str(item).strip()
                    ]
                event_log.append_on(
                    conn,
                    EventType.TASK_STATE,
                    task_id=task_id,
                    actor="engine",
                    payload=event_payload,
                    data_class=DataClass.D2,
                )
                if state is TaskState.AWAITING_APPROVAL:
                    notif_kind = "awaiting_approval"
                    notif_pct: int | None = 90
                elif state is TaskState.PAUSED:
                    notif_kind = "paused"
                    notif_pct = None
                else:
                    notif_kind = "finished"
                    notif_pct = 100
                notifications.append_on(
                    conn,
                    task_id,
                    notif_kind,
                    state=state.value,
                    progress_pct=notif_pct,
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return changed


def wait_record_task(
    engine: DbosTaskEngine,
    task_id: TaskId,
    params: dict[str, Any],
    submitted_by: str,
) -> dict[str, Any]:
    """Wait synchronously for a fast ``record`` workflow to complete.

    Falls back to running ``_step_record`` + ``mark_task_terminal`` only when
    ``DBOS.start_workflow`` was stubbed out in tests and registered no handle.
    """
    from bacmap.tasks.engine.task_engine import _is_workflow_not_found

    try:
        handle: Any = DBOS.retrieve_workflow(str(task_id))
    except Exception as exc:
        if not _is_workflow_not_found(exc):
            raise
        full = {
            **params,
            "home": str(engine.home),
            "task_id": str(task_id),
            "submitted_by": submitted_by,
        }
        try:
            out = _step_record(full)
        except _TaskStopped:
            return _stopped_output(full) or _stopped_envelope(str(task_id), "cancelled")
        except Exception as step_exc:
            logger.exception("wait_record_task fallback step failed for %s", task_id)
            failed: dict[str, Any] = {
                "status": "FAILED",
                "message": f"{type(step_exc).__name__}: {step_exc}",
            }
            mark_task_terminal(Path(engine.home), str(task_id), failed)
            return failed
        if _status_is_stopped(out):
            if _is_checkpoint_pause(out):
                mark_task_terminal(Path(engine.home), str(task_id), out)
            return out
        if out.get("status") != "SUCCEEDED":
            failed_out = {**out, "status": "FAILED"}
            mark_task_terminal(Path(engine.home), str(task_id), failed_out)
            return failed_out
        if "affected_strain_ids" not in out:
            try:
                from bacmap.tasks.records import parse_record

                affected_ids = _record_affected_strain_ids(
                    Path(engine.home), parse_record(full), out
                )
                if affected_ids:
                    out = {**out, "affected_strain_ids": affected_ids}
            except Exception:
                logger.warning("record affected-strain resolution failed", exc_info=True)
        mark_task_terminal(Path(engine.home), str(task_id), out)
        return out
    raw = handle.get_result()
    return raw if isinstance(raw, dict) else {}


@DBOS.step()
def _step_mark_terminal(params: dict[str, Any], result: dict[str, Any]) -> None:
    mark_task_terminal(Path(params["home"]), str(params.get("task_id") or ""), result)


@DBOS.step()
def _step_load_summary(
    home_s: str, sample: str, run_dir_s: str | None = None
) -> dict[str, Any]:
    """DBOS step wrapper for reading a sample summary deterministically on replay."""
    return _load_summary(Path(home_s), sample, Path(run_dir_s) if run_dir_s else None)


@DBOS.step()
def _step_build_and_store_mine_manifest(
    home_s: str,
    task_id: str,
    workspace_s: str,
    script_text: str,
    sandbox_image: str,
    command: list[str],
) -> dict[str, Any]:
    """DBOS step wrapper for building & persisting the immutable mine manifest."""
    from bacmap.tasks.engine._outcomes import _build_mine_manifest, store_task_manifest

    manifest = _build_mine_manifest(
        Path(workspace_s),
        script_text=script_text,
        sandbox_image=sandbox_image,
        command=command,
    )
    store_task_manifest(Path(home_s), task_id, manifest)
    return manifest


@DBOS.step()
def _step_finish_run(run_id: str, params: dict[str, Any]) -> None:
    from bacmap.store import runs

    _progress(params, "ingest_and_gates")
    home = Path(params["home"])
    runs.finalize_run(run_id, home / "runs.sqlite", home / "runs")


def _analysis_provenance(home: Path, run_id: str) -> dict[str, Any]:
    """ANALYSIS 对象的证据链字段（C4/ADR-18）：流程版本 + 数据库/工具实测版本。

    pipeline_version 优先取运行记录的工作流 Git commit，缺省回退部署期工作流内容哈希
    （`.bacmap_workflow_sha`）；tool_versions 由运行记录 probe 保证非空。
    """
    from bacmap.store import runs

    stamp = home / "workflows" / "bacmap" / ".bacmap_workflow_sha"
    fallback = stamp.read_text(encoding="utf-8").strip() if stamp.is_file() else "unknown"
    fallback = fallback or "unknown"
    run = runs.read_run(run_id, home / "runs.sqlite")
    if run is None:
        return {
            "pipeline_version": fallback,
            "database_versions": {},
            "tool_versions": {"workflow": fallback},
        }
    pipeline_version = run.workflow_commit or fallback
    return {
        "pipeline_version": pipeline_version,
        "database_versions": {r.name: r.version for r in run.ref_databases},
        "tool_versions": dict(run.tool_versions) or {"workflow": pipeline_version},
    }


def _ingest_analysis_object(
    home: Path,
    object_id: str,
    strain_id: str,
    payload: dict[str, Any],
    provenance: dict[str, Any],
    organism: str | None,
) -> str:
    """幂等写入一个 ANALYSIS 对象；同 object_id 已存在（崩溃恢复重跑）则返回既有 id。"""
    from bacmap.store.genome_object_service import (
        GenomeObject,
        GenomeObjectService,
        GOMImmutableError,
        ObjectType,
    )

    try:
        with GenomeObjectService(home / "gom.sqlite") as gos:
            created = gos.create(
                GenomeObject(
                    object_id=object_id,
                    object_type=ObjectType.ANALYSIS,
                    version=1,
                    schema_version="1.0.0",
                    created_at=datetime.now(UTC),
                    created_by="bacmap.tasks",
                    payload=payload,
                    pipeline_version=provenance["pipeline_version"],
                    database_versions=provenance["database_versions"],
                    tool_versions=provenance["tool_versions"],
                    organism=organism or None,
                    strain_id=strain_id,
                )
            )
        return created.object_id
    except GOMImmutableError:
        return object_id


@DBOS.step()
def _step_ingest_gom(home_s: str, sample: str, run_id: str, summary: dict[str, Any]) -> str:
    """把单样本分析结果入库 GOM（ANALYSIS，指向 run_id）并同步特征索引。

    payload 采用"扁平分型视图 + 完整 summary"：扁平键（species_verdict/serotype/
    mlst/amr/dec/plasmid）供 `bio_search_samples` 与特征索引读取，`summary` 保留
    原始结果供比较运行（compare_runs）与报告。
    """
    from bacmap.core.analysis.assembly_qc import summary_metrics
    from bacmap.core.analysis.genome_qc import (
        extract_genome_qc_from_summary,
        is_red_genome_summary,
    )
    from bacmap.store.catalog import library_identity
    from bacmap.store.strain_index import StrainGenotypeIndex, _extract_genotype

    home = Path(home_s)
    steps = summary.get("steps", {}) or {}
    metrics = summary_metrics(steps if isinstance(steps, dict) else {})
    gqc = extract_genome_qc_from_summary(summary)
    qc_blocked = is_red_genome_summary(summary)
    sp = steps.get("species", {}) or {}
    species = str(sp.get("verdict") or sp.get("species") or "") if isinstance(sp, dict) else str(sp)
    payload: dict[str, Any] = {
        "analysis_type": "sample_analysis",
        "sample_id": sample,
        "run_id": run_id,
        "species_verdict": species,
        "serotype": steps.get("serotype") if isinstance(steps.get("serotype"), dict) else {},
        "mlst": steps.get("mlst") or "",
        "amr": steps.get("amr") if isinstance(steps.get("amr"), dict) else {},
        "dec": steps.get("dec") if isinstance(steps.get("dec"), dict) else {},
        "plasmid": steps.get("plasmid") if isinstance(steps.get("plasmid"), dict) else {},
        "genome_qc": gqc.model_dump(mode="json") if gqc is not None else None,
        "qc_blocked": qc_blocked,
        "summary": summary,
    }
    provenance = _analysis_provenance(home, run_id)
    object_id = _ingest_analysis_object(
        home, f"analysis:{sample}:{run_id}", sample, payload, provenance, species or None
    )

    # 同步本地菌株特征索引（ADR-19 读回/去重）：与 GOM 同库，供 bio_search_samples。
    genotype = _extract_genotype(payload)
    identity = library_identity(home, sample)
    genes = [] if qc_blocked else genotype["amr_genes"]
    idx = StrainGenotypeIndex(home / "gom.sqlite")
    try:
        idx.upsert(
            strain_id=sample,
            organism="" if qc_blocked else species,
            species="" if qc_blocked else genotype["species"],
            serotype="" if qc_blocked else genotype["serotype"],
            serotype_method="" if qc_blocked else genotype["serotype_method"],
            mlst_scheme="" if qc_blocked else genotype["mlst_scheme"],
            mlst_st="" if qc_blocked else genotype["mlst_st"],
            plasmid_types=[] if qc_blocked else genotype["plasmid_types"],
            amr_genes=genes,
            object_id=object_id,
            analysis_date=datetime.now(UTC).isoformat(),
            pipeline_version=provenance["pipeline_version"],
            specimen_id=identity["specimen_id"],
            isolate_id=identity["isolate_id"],
            genome_size=metrics.get("genome_size"),
            contigs=metrics.get("contigs"),
            gc_pct=metrics.get("gc_pct"),
            n_card=sum(
                1
                for g in genes
                if str(g.get("database", "")).lower()
                in {
                    "card",
                    "argannot",
                    "bacmet2",
                    "ncbi",
                    "megares",
                    "resfinder",
                    "amrfinderplus",
                }
            ),
            n_vfdb=sum(
                1
                for g in genes
                if str(g.get("database", "")).lower() in {"vfdb", "victors"}
            ),
            n_plasmid=0 if qc_blocked else len(genotype["plasmid_types"]),
            owner_user_id=identity["owner_user_id"],
            qc_status=gqc.status if gqc is not None else ("red" if qc_blocked else None),
            checkm2_completeness=gqc.completeness if gqc is not None else None,
            checkm2_contamination=gqc.contamination if gqc is not None else None,
            qc_reasons=list(gqc.reasons) if gqc is not None else [],
        )
    finally:
        idx.close()

    if qc_blocked and not isinstance(steps.get("snv"), dict):
        return object_id

    run_rec: Any = None
    run_task_id: str | None = None
    try:
        from bacmap.store import runs as run_store

        run_rec = run_store.read_run(run_id, home / "runs.sqlite")
        if run_rec is not None and run_rec.task_id:
            run_task_id = str(run_rec.task_id)
    except Exception:
        logger.warning("failed to resolve run record for %s", run_id, exc_info=True)

    # 多档位物种鉴定跨种硬冲突事件（D2，仅含样本编号与档位摘要；复合群歧义不触发硬冲突事件）。
    try:
        from bacmap.core.analysis.species_modes import extract_species_diagnostics

        sp_diag = extract_species_diagnostics(
            steps.get("species") if isinstance(steps.get("species"), dict) else None
        )
        if sp_diag.conflict_level == "hard_conflict" and (home / "tasks.sqlite").is_file():
            from bacmap.tasks.events import EventLog, EventType
            from bacmap.tools.spec import DataClass

            EventLog(home / "tasks.sqlite").append(
                EventType.SPECIES_CONFLICT,
                task_id=run_task_id,
                actor="species_id",
                data_class=DataClass.D2,
                idempotency_key=f"species_conflict:{run_id}:{sample}",
                payload={
                    "sample_id": str(sample),
                    "run_id": str(run_id),
                    "species": str(sp_diag.species or ""),
                    "agreement": str(sp_diag.agreement or ""),
                    "scope": str(sp_diag.scope or ""),
                    "basis": list(sp_diag.basis),
                    "conflict_summary": str(sp_diag.conflict_summary or ""),
                    "tier_results": [
                        {
                            "tier": tr.tier,
                            "species": tr.species,
                            "confidence": tr.confidence,
                            "status": tr.status,
                        }
                        for tr in sp_diag.tier_results
                    ],
                },
            )
    except Exception:
        logger.warning(
            "failed to record species.conflict event for sample %s", sample, exc_info=True
        )

    # CheckM2 + gside 双门控 SKA2 增量 SNV 溯源索引与预警（失败不阻断主分析入库）。
    try:
        from bacmap.store.results_layout import run_results_dir
        from bacmap.workflow.snv_surveillance import ingest_sample_snv, load_snv_config

        snv_overrides: dict[str, Any] | None = None
        if run_task_id:
            pm_file = run_results_dir(home, run_task_id) / ".bacmap_pipeline.json"
            if pm_file.is_file():
                try:
                    pm_data = json.loads(pm_file.read_text(encoding="utf-8"))
                    snv_raw = (pm_data.get("compiled_config") or {}).get("snv")
                    if isinstance(snv_raw, dict):
                        snv_overrides = snv_raw
                except (OSError, ValueError):
                    snv_overrides = None
        snv_cfg = load_snv_config(home, overrides=snv_overrides)

        snv_res = ingest_sample_snv(
            home,
            sample_id=sample,
            run_id=run_id,
            summary_payload=summary,
            owner_user_id=identity["owner_user_id"],
            cfg=snv_cfg,
        )
        alerts = snv_res.get("alerts") or []
        if alerts:
            from bacmap.tasks.events import EventLog, EventType
            from bacmap.tools.spec import DataClass

            events = EventLog(home / "tasks.sqlite")
            for alert in alerts:
                events.append(
                    EventType.SNV_ALERT,
                    task_id=run_task_id,
                    actor="snv_surveillance",
                    data_class=DataClass.D2,
                    idempotency_key=f"snv_alert:{alert['alert_id']}",
                    payload={
                        "alert_id": str(alert["alert_id"]),
                        "sample_id": str(alert["sample_id"]),
                        "neighbor_id": str(alert["neighbor_id"]),
                        "species_code": str(alert["species_code"]),
                        "snps": int(alert["snps"]),
                        "threshold": int(alert["threshold"]),
                        "snp_address": str(alert.get("snp_address") or ""),
                        "run_id": str(run_id),
                    },
                )
    except Exception:
        logger.warning("snv surveillance ingest failed for sample %s", sample, exc_info=True)
    return object_id


@DBOS.step()
def _step_ingest_cgmlst_profiles(
    home_s: str, samples: list[str], run_id: str, run_dir_s: str | None = None
) -> int:
    """入库逐样本 cgMLST 谱（ANALYSIS cgmlst_profile，指向 run_id）。"""
    from bacmap.core.utils import parse_cgmlst_profile

    home = Path(home_s)
    base = _run_results_base(home, run_dir_s)
    provenance = _analysis_provenance(home, run_id)
    count = 0
    for sample in samples:
        # v1.10.26：per-sample 结果为 cgmlst.json；旧运行目录回退 cgmlst.tsv。
        json_path = base / sample / "typing" / "cgmlst.json"
        tsv_path = base / sample / "typing" / "cgmlst.tsv"
        path = json_path if json_path.is_file() else tsv_path
        if not path.is_file():
            continue
        try:
            profile = parse_cgmlst_profile(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            logger.exception("cgmlst profile parse failed for %s", sample)
            continue
        if not profile.scheme or profile.n_total == 0:
            continue
        payload: dict[str, Any] = {
            "analysis_type": "cgmlst_profile",
            "sample_id": profile.sample_id or sample,
            "scheme": profile.scheme,
            "n_loci": profile.n_total,
            "st_raw": profile.st_raw,
            "alleles": dict(profile.alleles),
            "n_called": profile.n_called,
            "n_total": profile.n_total,
            "missing_loci": list(profile.missing_loci),
            "novel_loci": list(profile.novel_loci),
            "ambiguous_loci": list(profile.ambiguous_loci),
        }
        _ingest_analysis_object(
            home, f"cgmlst_profile:{sample}:{run_id}", sample, payload, provenance, None
        )
        count += 1
    return count


@DBOS.step()
def _step_ingest_cohorts(home_s: str, run_id: str, run_dir_s: str | None = None) -> int:
    """入库队列级 SNP / cgMLST 汇总（ANALYSIS，strain_id = cohort:<group>-<kind>）。"""
    home = Path(home_s)
    base = _run_results_base(home, run_dir_s)
    provenance = _analysis_provenance(home, run_id)
    specs = (
        ("snp", "snp_summary.json", "-snp", "snp_cohort"),
        ("cgmlst", "cgmlst_summary.json", "-cgmlst", "cgmlst_cohort"),
    )
    count = 0
    for sub, filename, suffix, analysis_type in specs:
        cohort_dir = base / sub
        if not cohort_dir.is_dir():
            continue
        for summary_path in sorted(cohort_dir.glob(f"*/{filename}")):
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                logger.exception("cohort summary read failed: %s", summary_path)
                continue
            if not isinstance(summary, dict):
                continue
            group = summary_path.parent.name
            payload = dict(summary)
            payload["analysis_type"] = analysis_type
            payload["run_id"] = run_id
            payload.setdefault("group", group)
            strain_id = f"cohort:{group}{suffix}"
            organism = summary.get("organism")
            _ingest_analysis_object(
                home,
                f"{strain_id}:{run_id}",
                strain_id,
                payload,
                provenance,
                organism if isinstance(organism, str) else None,
            )
            count += 1
    # 逐样本 GOM + cgMLST 谱均已在上一步入库；队列汇总是最后一步 → 标记运行记录入库时间。
    from bacmap.store import runs as runs_store

    runs_store.mark_ingested(run_id, home / "runs.sqlite")
    return count


@DBOS.step()
def _step_gate(
    home_s: str, sample: str, interpretation_text: str, run_dir_s: str | None = None
) -> dict[str, Any]:
    from bacmap.tasks import gates

    summary = _load_summary(Path(home_s), sample, Path(run_dir_s) if run_dir_s else None)
    if not summary:
        return {
            "gate": "analysis_claims",
            "verdict": "reject",
            "details": {"reason": "summary_missing", "sample_id": sample},
        }
    result = gates.evaluate_analysis_claims(interpretation_text, summary, sample)
    return result.model_dump(mode="json")


@DBOS.step()
def _step_record_gate(home_s: str, object_id: str, gate_result: dict[str, Any]) -> None:
    """把门评估写入 GOM events（§4.2 / ADR-07：event_type = "gate.<name>"）。"""
    from bacmap.store.genome_object_service import record_gate_event

    record_gate_event(Path(home_s) / "gom.sqlite", object_id, gate_result)


def _ensure_task_object(home: Path, task_id: str) -> str:
    """为任务建一个 GOM TASK 对象作门事件锚点（幂等，object_id == task_id）。

    mine / write / curate 的门没有样本对象可挂，§4.2 要求每次门评估留痕，
    故以任务对象为锚。
    """
    from bacmap.store.genome_object_service import (
        GenomeObject,
        GenomeObjectService,
        GOMNotFoundError,
        ObjectType,
    )

    gos = GenomeObjectService(home / "gom.sqlite")
    with gos:
        try:
            gos.get_latest_version(task_id)
            return task_id
        except GOMNotFoundError:
            pass
        obj = GenomeObject(
            object_id=task_id,
            object_type=ObjectType.TASK,
            version=1,
            schema_version="1.0.0",
            created_at=datetime.now(UTC),
            created_by="bacmap.tasks",
            payload={},
        )
        created = gos.create(obj)
        return created.object_id


@DBOS.step()
def _step_gate_audit(home_s: str, task_id: str, gate_result: dict[str, Any]) -> None:
    """把无样本锚点的门评估写入 GOM 任务对象（§4.2/ADR-07）。"""
    from bacmap.store.genome_object_service import record_gate_event
    from bacmap.tasks.engine._progress import record_step

    home = Path(home_s)
    record_step(home, task_id, "gate")
    object_id = _ensure_task_object(home, task_id)
    record_gate_event(home / "gom.sqlite", object_id, gate_result)


# ---------------------------------------------------------------------------
# analyze 工作流（模块级装饰；函数体经模块名引用步骤，测试可替换）
# ---------------------------------------------------------------------------


def _report_skipped_inputs(params: dict[str, Any], skipped: list[dict[str, str]]) -> None:
    """把登记阶段被跳过的文件写进日志与任务事件（v1.10.47）。

    此前只有"全部样本都失败"才会提到 skipped，部分失败从日志到事件到结果页全静默，
    导致 28 个 FASTA 只登记 24 株而无人知晓。事件流是 D1：只记文件名与原因，
    不写本机绝对路径。
    """
    if not skipped:
        return
    names = ", ".join(Path(str(item.get("file", ""))).name for item in skipped)
    logger.warning("input registration skipped %d file(s): %s", len(skipped), names)
    task_id = str(params.get("task_id") or "")
    home_raw = str(params.get("home") or "")
    if not task_id or not home_raw:
        return
    payload = {
        "step": "register_inputs",
        "skipped": [
            {
                "file": Path(str(item.get("file", ""))).name,
                "reason": str(item.get("reason", "")),
            }
            for item in skipped
        ],
    }
    try:
        from bacmap.tasks.events import EventLog, EventType

        EventLog(Path(home_raw) / "tasks.sqlite").append(
            EventType.TASK_STEP,
            task_id=task_id,
            actor="engine",
            payload=cast("dict[str, Any]", payload),
        )
    except Exception:  # 展示信息：记录失败不得影响分析
        logger.warning("cannot record skipped inputs for %s", task_id, exc_info=True)


@DBOS.step()
def _step_register_inputs(params: dict[str, Any]) -> dict[str, Any]:
    """输入登记：``sample_sheet_id``（Web XLSX 登记表）、``fasta_dir``（物种逐株
    gside 自动识别）或 ``fastq_dir``（配对识别，species 省略时登记 UNK）→ samples.tsv。
    登记是写操作，经由任务引擎执行（助手可直接规划这些参数）。"""
    from bacmap.workflow.samples_registry import (
        register_fastas,
        register_fastqs_dir,
        register_sample_sheet_file,
    )

    _progress(params, "register_inputs")
    home = Path(params["home"])
    species = str(params.get("species") or "")
    owner = str(params.get("owner_user_id") or "")
    if params.get("sample_sheet_id"):
        reg = register_sample_sheet_file(
            home, str(params["sample_sheet_id"]), owner_user_id=owner
        )
    elif params.get("fasta_dir"):
        reg = register_fastas(
            home,
            Path(str(params["fasta_dir"])).expanduser(),
            species,
            owner_user_id=owner,
        )
    else:
        reg = register_fastqs_dir(
            home,
            Path(str(params["fastq_dir"])).expanduser(),
            species,
            owner_user_id=owner,
        )
    if owner:
        from bacmap.store.catalog import sample_owner

        denied = [
            str(sample)
            for sample in reg.get("samples", [])
            if sample_owner(home, str(sample)) not in ("", owner)
        ]
        if denied:
            raise ValueError("samples are assigned to another user: " + ", ".join(denied[:5]))
    _report_skipped_inputs(params, list(reg.get("skipped") or []))
    return reg


def _task_row_state(task_id: str, home_s: str) -> str:
    """读取任务行当前 state；库/行缺失或读取失败返回空串（未知按运行中处理？→不得）。"""
    import sqlite3

    from bacmap.store._sqlite import sqlite_ro_uri

    db = Path(home_s) / "tasks.sqlite"
    if not db.is_file() or not task_id:
        return ""
    try:
        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=5.0)) as conn:
            row = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row else ""


def _task_state_cancelled(task_id: str, home_s: str) -> bool:
    """任务行是否已进入人工终态/停止态（cancelled/failed/paused）——测试直调。

    DBOS 在进程重启时会恢复一切非终态工作流——若任务行已标记 cancelled
    而工作流被重放，这里返回 True 让工作流立即以停止信封收场（终态），
    不再占用管线锁。取消语义从"只改任务行"升级为"任务行 + 工作流双终态"。
    """
    # paused 与 cancelled/failed 同为工作流停止态：用户暂停后，重放的工作流
    # 在边界即刻收场（resume 经 task_engine.resume 重建工作流续跑）。
    return _task_row_state(task_id, home_s) in {"cancelled", "failed", "paused"}


def _step_cancelled(task_id: str, home_s: str) -> bool:
    """工作流体内实时读取任务状态（刻意不装饰为 DBOS step）。

    若记忆化为 step，崩溃恢复会直接重放旧的 ``False``，用户取消/暂停在恢复后
    失效（升级前 guard ① 的实际缺陷）。读取只依赖 tasks.sqlite 当前任务行；
    已取消任务提前返回 CANCELLED 信封正是期望的恢复行为。
    """
    return _task_state_cancelled(task_id, home_s)


def _cancelled_envelope(task_id: str) -> dict[str, Any]:
    return {
        "status": "CANCELLED",
        "snakemake_returncode": 0,
        "message": f"task {task_id} cancelled; workflow replay suppressed",
        "gates": {},
    }


def _stopped_envelope(task_id: str, state: str) -> dict[str, Any]:
    status = {
        "cancelled": "CANCELLED",
        "paused": "PAUSED",
        "failed": "FAILED",
        "succeeded": "SUCCEEDED",
        "awaiting_approval": "AWAITING_APPROVAL",
    }.get(state, "CANCELLED")
    return {
        "status": status,
        "snakemake_returncode": 0,
        "message": f"task {task_id} {state or 'stopped'}; workflow replay suppressed",
        "gates": {},
    }


_WORKFLOW_STOP_STATES = frozenset(
    {"cancelled", "failed", "paused", "succeeded", "awaiting_approval"}
)


def _workflow_guard(params: dict[str, Any]) -> dict[str, Any] | None:
    """统一工作流/副作用守卫：任务行进入终态/暂停/待审即返回停止信封。

    返回 None 表示可继续；非 None 时调用方必须立即返回且不执行任何后续副作用
    （建 run、切别名、入库、LLM/远程调用、写库等）。
    """
    task_id = str(params.get("task_id") or "")
    home_s = str(params.get("home") or "")
    if not task_id:
        return None
    state = _task_row_state(task_id, home_s)
    if state not in _WORKFLOW_STOP_STATES:
        return None
    envelope = (
        _cancelled_envelope(task_id)
        if state == "cancelled"
        else _stopped_envelope(task_id, state)
    )
    if state in {"cancelled", "failed", "paused"}:
        try:
            _step_mark_terminal(params, envelope)
        except Exception:  # 观察/落库失败不改变“停止”决定
            logger.warning("workflow guard mark terminal failed for %s", task_id, exc_info=True)
    return envelope


def _status_is_stopped(out: dict[str, Any]) -> bool:
    return str(out.get("status") or "") in {"CANCELLED", "PAUSED"}


def _is_checkpoint_pause(out: dict[str, Any]) -> bool:
    return (
        str(out.get("status") or "") == "PAUSED"
        and str(out.get("message") or "").startswith("checkpoint:")
    )


def _stopped_output(params: dict[str, Any]) -> dict[str, Any] | None:
    """步骤体内（DBOS step）使用的轻量停止检查：返回停止信封而不写终态。"""
    task_id = str(params.get("task_id") or "")
    home_s = str(params.get("home") or "")
    if not task_id:
        return None
    state = _task_row_state(task_id, home_s)
    if state not in _WORKFLOW_STOP_STATES:
        return None
    return (
        _cancelled_envelope(task_id)
        if state == "cancelled"
        else _stopped_envelope(task_id, state)
    )


@DBOS.step()
def _step_preflight_analyze(params: dict[str, Any]) -> dict[str, Any] | None:
    """analyze 资源预检（DBOS 步骤：重放必须看到同一结果，不能在工作流体读盘分支）。"""
    from bacmap.core.pipeline.definitions import pipeline_preflight_stages
    from bacmap.core.pipeline.resources import preflight_resources, workflow_config

    home = Path(str(params["home"]))

    cfg = workflow_config(home)
    try:
        manifest, mods, request_meta = _resolve_analyze_pipeline_state(home, params, cfg)
    except (FileNotFoundError, ValueError) as exc:
        return {
            "ok": False,
            "failure_message": f"分析流程配置无效：{exc}",
            "decisions": [],
            "warning": str(exc),
        }
    compiled = dict(manifest.get("compiled_config") or {})
    annotation = bool(request_meta["annotation"])
    taxonomy_validation = bool(request_meta["taxonomy_validation"])
    species_mode = str(request_meta["species_mode"])
    species_escalation = bool(request_meta["species_escalation"])
    species_mode_max = str(request_meta["species_mode_max"])
    raw_compiled_panels = compiled.get("panel_databases")
    fallback_panels = (
        [str(d) for d in raw_compiled_panels]
        if isinstance(raw_compiled_panels, list) and raw_compiled_panels
        else None
    )
    stages = pipeline_preflight_stages(mods)
    if not annotation:
        stages = stages - {"annotation"}
    try:
        preflight = preflight_resources(
            home,
            list(params.get("samples") or []),
            annotation=annotation,
            selection=_panel_selection(home, params, fallback_panels=fallback_panels),
            stages=stages,
            taxonomy_validation=taxonomy_validation,
            species_mode=species_mode,
            species_escalation=species_escalation,
            species_mode_max=species_mode_max,
        )
    except Exception:  # 预检自身异常不应把可运行的分析判死
        logger.exception("resource preflight crashed; continuing without it")
        return None
    if preflight is None:
        return None
    return {
        "ok": bool(preflight.ok),
        "failure_message": preflight.failure_message() if not preflight.ok else "",
        "decisions": [str(item.name) for item in preflight.decisions],
        "warning": preflight.warning,
    }


@DBOS.workflow()
def analyze_workflow(params: dict[str, Any]) -> dict[str, Any]:
    home = Path(params["home"])

    # 防唤醒守卫①：工作流入口（DBOS 重放的已取消/暂停/失败任务在此即刻终止）。
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped

    if params.get("fasta_dir") or params.get("fastq_dir") or params.get("sample_sheet_id"):
        try:
            reg = _step_register_inputs(params)
        except Exception as exc:
            # 登记失败（目录不存在/非法样本名/写盘失败）要给可执行原因，而不是
            # 让 DBOS 只留下 "workflow ERROR"（v1.9.2 巡检）。
            logger.exception("input registration failed")
            failed = {
                "status": "FAILED",
                "snakemake_returncode": 0,
                "message": f"输入登记失败：{type(exc).__name__}: {exc}",
                "gates": {},
            }
            _step_mark_terminal(params, failed)
            return failed
        if not reg["samples"]:
            reasons = "；".join(f"{s['file']}: {s['reason']}" for s in reg["skipped"][:3])
            failed = {
                "status": "FAILED",
                "snakemake_returncode": 0,
                "message": f"输入登记后无可分析样本。{reasons}",
                "gates": {},
            }
            _step_mark_terminal(params, failed)
            return failed
        params = {**params, "samples": reg["samples"]}

    # 数据库/参考基因组预检：缺库时秒级失败，不进入 DAG、不创建 run。
    preflight = _step_preflight_analyze(params)
    if preflight is not None and not preflight["ok"]:
        failed = {
            "status": "FAILED",
            "snakemake_returncode": 0,
            "message": "数据库预检失败：\n" + str(preflight.get("failure_message") or ""),
            "gates": {},
        }
        _step_mark_terminal(params, failed)
        return failed
    if preflight is not None and preflight.get("decisions"):
        # 不失败（不装 MLST 可能是刻意选择），但必须进日志：否则该步静默写 N/A。
        logger.warning(
            "typing schemes available but not enabled: %s",
            ", ".join(str(name) for name in preflight["decisions"]),
        )

    rc = _step_run(params)
    params = {
        **params,
        "_run_times": {"started_at": rc.get("started_at"), "ended_at": rc.get("ended_at")},
    }
    # 防唤醒守卫②：管线可能运行数小时，期间用户可能取消——结束后
    # 再查一次，已取消/暂停则不再入库/出报告，直接终态收场。
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    if rc["returncode"] != 0:
        detail = rc.get("error") or rc.get("stderr_tail") or "无 stderr 输出"
        failed = {
            "status": "FAILED",
            "snakemake_returncode": rc["returncode"],
            "message": f"snakemake 退出码 {rc['returncode']}：{detail}",
            "gates": {},
        }
        _step_mark_terminal(params, failed)
        return failed

    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    run = _step_create_run(params)
    _step_finish_run(run["run_id"], params)

    # 本次运行的物理目录：后续入库/门/报告都只读这里，避免并发同 dataset 分析
    # 互相读到对方刚建立的"最新运行"别名（v1.9.3）。
    from bacmap.store.results_layout import run_results_dir

    task_id = str(params.get("task_id") or "")
    run_dir = run_results_dir(home, task_id) if task_id else None
    run_dir_s = str(run_dir) if run_dir is not None else None

    out: dict[str, Any] = {"status": "SUCCEEDED", "run_id": run["run_id"], "gates": {}}
    text = params.get("interpretation_text", "")
    for s in params["samples"]:
        summary = _step_load_summary(str(home), s, run_dir_s)
        object_id: str | None = None
        if summary:
            object_id = _step_ingest_gom(str(home), s, run["run_id"], summary)
        gate_out = _step_gate(str(home), s, text, run_dir_s)
        if object_id is not None:
            _step_record_gate(str(home), object_id, gate_out)
        out["gates"][s] = gate_out
        out.setdefault("reports", {})[s] = _step_report(s, run_dir_s)
    out["cgmlst_profiles_ingested"] = _step_ingest_cgmlst_profiles(
        str(home), params["samples"], run["run_id"], run_dir_s
    )
    out["cohorts_ingested"] = _step_ingest_cohorts(str(home), run["run_id"], run_dir_s)
    # v1.10.20：冷产物压缩（Bakta 导出/annotation.json/eggNOG 中间表 ≈ 单株
    # 80+MB → gzip ~20MB）；热路径（summary/gspec/报告/contigs）保持明文。
    if run_dir_s is not None:
        out["compacted"] = _step_compact(run_dir_s, params["samples"])
    if any(g["verdict"] != "pass" for g in out["gates"].values()):
        out["status"] = "AWAITING_APPROVAL"
    # v1.10.25：终态在工作流结束时落库，而不是等下一次 status() 读取。
    _step_mark_terminal(params, out)
    return out


def _generate_report_for(sample_id: str, results_dir: str | None = None) -> dict[str, Any]:
    """任务末尾模板化分析报告（冻结 §2 注①：确定性路径、C3 无 LLM 可用）。

    ``results_dir`` 指定本次运行的物理目录（v1.9.3）；报告失败不拖垮分析任务——
    返回 error 信封供人审跟进。
    """
    from bacmap.tools.pipeline import generate_report

    payload: dict[str, Any] = {"sample_id": sample_id}
    if results_dir:
        payload["results_dir"] = results_dir
    try:
        raw = generate_report(payload)
        parsed = json.loads(raw) if isinstance(raw, str) else {"error": str(raw)}
        return dict(parsed)
    except Exception as exc:  # 报告为呈现层：任何失败降级为 error 信封
        logger.exception("report generation failed for %s", sample_id)
        return {"error": f"report generation failed: {exc}"}


@DBOS.step()
def _step_report(sample_id: str, results_dir_s: str | None = None) -> dict[str, Any]:
    return _generate_report_for(sample_id, results_dir_s)


@DBOS.step()
def _step_compact(run_dir_s: str, samples: list[str]) -> dict[str, Any]:
    """冷产物压缩（见 store.results_layout.compact_run_artifacts）。"""
    from bacmap.store.results_layout import compact_run_artifacts

    return compact_run_artifacts(run_dir_s, samples)


def _run_sandbox(spec: Any) -> Any:
    """可注入的沙箱执行（测试 monkeypatch 点；默认 Apptainer/Podman 回退链）。"""
    from bacmap.agent.sandbox import SandboxExecutor

    return SandboxExecutor().run(spec)


def _sandbox_backend_name() -> str:
    """实际执行时会用的后端名（可注入；用于沙箱访问面/context 决策）。"""
    from bacmap.agent.sandbox import SandboxExecutor

    return SandboxExecutor().backend_name()


# ---------------------------------------------------------------------------
# mine / write 工作流（迁移第 10 步：开放路径 + V11⑤⑥）
# ---------------------------------------------------------------------------


def _clean_mine_workspace(workspace: Path) -> None:
    """清理 mine 工作区中上一次失败尝试遗留的非 repairs 产物，避免污染新 manifest。"""
    import shutil

    if workspace.is_symlink() or not workspace.is_dir():
        return
    root = workspace.resolve()
    for entry in list(workspace.iterdir()):
        if entry.name == "repairs":
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink(missing_ok=True)
                continue
            try:
                resolved_repairs = entry.resolve()
            except OSError:
                continue
            if resolved_repairs == root or not resolved_repairs.is_relative_to(root):
                continue
            for child in list(entry.iterdir()):
                if child.is_symlink():
                    child.unlink(missing_ok=True)
            continue
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink(missing_ok=True)
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        if resolved == root or not resolved.is_relative_to(root):
            continue
        shutil.rmtree(entry)


@DBOS.step()
def _step_mine_run(params: dict[str, Any]) -> dict[str, Any]:
    """登记外部数据（零拷贝）→ 只读挂载 → 沙箱执行脚本（L2，ADR-11）。"""
    from bacmap.agent import roledef
    from bacmap.agent.sandbox.access import (
        allowed_roots,
        build_access,
        reject_protected_home_path,
        role_allowed_roots,
        validate_input_path,
    )
    from bacmap.store.datasets import DatasetRegistry

    _progress(params, "sandbox")
    home = Path(params["home"])
    workspace = home / "workspaces" / params["task_id"]
    workspace.mkdir(parents=True, exist_ok=True)
    role_placeholders = {
        "GOM_EXPORT": home / "gom.sqlite",
        "RESULTS_EXPORT": home / "results",
        "TASK_WORKSPACE": workspace,
    }
    miner_role = roledef.load_role_def("miner")
    miner_role.ensure_task_type_allowed("mine")
    miner_role.ensure_network_allowed(requested=False)
    miner_role.ensure_fs_scope_path("write", workspace, role_placeholders)
    _clean_mine_workspace(workspace)
    script = workspace / "analysis.py"
    script.write_text(params.get("script", "# no-op\n"), encoding="utf-8")

    # A：登记用户给定的数据路径（SHA256 证据链，零拷贝），随后只读挂载进沙箱。
    datasets: list[Any] = []
    input_paths = params.get("input_paths") or []
    if input_paths:
        validated_paths: list[Path] = []
        for path in input_paths:
            resolved_in = validate_input_path(path)
            reject_protected_home_path(resolved_in, home)
            validated_paths.append(resolved_in)
        registry = DatasetRegistry(home / "gom.sqlite")
        try:
            for resolved_in in validated_paths:
                datasets.append(
                    registry.register(
                        resolved_in,
                        registered_by=params.get("submitted_by", "task"),
                        data_class=params.get("input_data_class", "D3"),
                    )
                )
        finally:
            registry.close()

    backend = _sandbox_backend_name()
    mounts, context = build_access(
        backend,
        results_dir=home / "results",
        gom_db=home / "gom.sqlite",
        datasets=datasets,
    )
    (workspace / "context.json").write_text(
        json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    explicit_roots = allowed_roots(
        results_dir=home / "results", gom_db=home / "gom.sqlite", datasets=datasets
    )
    role_roots = role_allowed_roots(
        "miner",
        results_dir=home / "results",
        gom_db=home / "gom.sqlite",
        workspace=workspace,
    )
    allowed_readonly = tuple(dict.fromkeys((*explicit_roots, *role_roots)))
    spec = _build_sandbox_spec(
        params.get("sandbox_image"),
        script.name,
        workspace,
        readonly_mounts=mounts,
        allowed_readonly_roots=allowed_readonly,
    )
    try:
        result = _run_sandbox(spec)
    except Exception as exc:
        # 环境级失败（无沙箱后端等）不是脚本问题：带回可操作原因，而非笼统 workflow ERROR。
        result = _mine_sandbox_failure(exc, workspace, datasets)
    from bacmap.tasks.engine._outcomes import _build_mine_manifest

    manifest = _build_mine_manifest(
        workspace,
        script_text=str(params.get("script", "")),
        sandbox_image=str(params.get("sandbox_image") or "docker://python:3.12-slim"),
        command=["python", script.name],
    )
    return {
        "returncode": result.returncode,
        "artifacts": manifest["artifacts"],
        "script_sha256": manifest["script_sha256"],
        "manifest": manifest,
        "workspace": str(workspace),
        "datasets": [d.dataset_id for d in datasets],
        # 失败时把脚本 stderr 带回任务 message（便于在 TUI/Web 直接看到原因）；
        # 保留 4k 供自动修复使用，展示时再截断。
        "stderr": (getattr(result, "stderr", "") or "").strip()[-4000:],
    }


def _mine_sandbox_failure(exc: Exception, workspace: Path, datasets: list[Any]) -> Any:
    """沙箱启动失败 → rc=1 结果信封（stderr 带原因；mine_workflow 转成 FAILED message）。"""
    from bacmap.agent.sandbox import SandboxResult

    hint = (
        "（安装 Apptainer 或 Podman 即解，见安装指南 §6；受控开发环境可设 "
        "BACMAP_ALLOW_UNSANDBOXED=1）"
        if "no apptainer" in str(exc)
        else ""
    )
    return SandboxResult(
        returncode=1,
        stdout="",
        stderr=f"沙箱启动失败：{type(exc).__name__}: {exc}{hint}",
        backend="unavailable",
    )


def _build_sandbox_spec(
    image: str | None,
    script_name: str,
    workspace: Path,
    readonly_mounts: dict[str, str] | None = None,
    allowed_readonly_roots: tuple[Path, ...] = (),
) -> Any:
    from bacmap.agent.sandbox import SandboxSpec

    return SandboxSpec(
        image=image or "docker://python:3.12-slim",
        command=["python", script_name],
        workspace=workspace,
        readonly_mounts=dict(readonly_mounts or {}),
        allowed_readonly_roots=tuple(allowed_readonly_roots),
    )


@DBOS.step()
def _step_mining_gate(artifacts: list[dict[str, Any]], signed_by: str | None) -> dict[str, Any]:
    from bacmap.tasks import gates

    result = gates.evaluate_mining({"artifacts": artifacts, "signed_by": signed_by})
    return result.model_dump(mode="json")


_MINE_CONTEXT_MAX_BYTES = 2 * 1024 * 1024


def _read_confined_mine_schema(workspace: Path) -> dict[str, Any]:
    """Read ``workspace/context.json`` schema without following symlinks or special files."""
    if workspace.is_symlink() or not workspace.is_dir():
        return {}
    try:
        workspace_root = workspace.resolve(strict=True)
    except OSError:
        return {}
    context_file = workspace / "context.json"
    try:
        st_l = context_file.lstat()
    except OSError:
        return {}
    if stat.S_ISLNK(st_l.st_mode) or not stat.S_ISREG(st_l.st_mode):
        logger.warning("ignoring non-regular mine context.json: %s", context_file)
        return {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(context_file, flags)
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MINE_CONTEXT_MAX_BYTES:
            return {}
        if not context_file.resolve(strict=True).is_relative_to(workspace_root):
            return {}
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_MINE_CONTEXT_MAX_BYTES + 1)
    except OSError:
        return {}
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MINE_CONTEXT_MAX_BYTES:
        return {}
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if isinstance(loaded, dict) and isinstance(loaded.get("schema"), dict):
        return dict(loaded["schema"])
    return {}


@DBOS.step()
def _step_mine_repair(
    params: dict[str, Any], result: dict[str, Any], attempt: int
) -> dict[str, Any]:
    """脚本失败后用 LLM 修复一次：返回新脚本并留痕到工作区 repairs/。

    data_class 取 mine 的 ``input_data_class``（保守上界），由 LlmGateway 按
    ``[llm.data_policy]`` 复核；云端 D1 下 D2+ 会 fail-closed，不会外发。
    """
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.agent.llm.gateway import LlmGateway
    from bacmap.config import config_path
    from bacmap.tasks.engine.mine_repair import (
        MineRepairOutput,
        build_repair_prompt,
        clean_script,
        record_repair,
    )
    from bacmap.tools.spec import DataClass

    home = Path(params["home"])
    if _stopped_output(params) is not None:
        return {"ok": False, "reason": "task stopped; repair skipped"}
    workspace = home / "workspaces" / params["task_id"]
    try:
        cfg = load_llm_config(config_path(home))
    except Exception as exc:
        return {"ok": False, "reason": f"LLM 配置不可读：{type(exc).__name__}"}
    purpose = "chat" if cfg.resolve("chat") is not None else "interpretation"
    if cfg.resolve(purpose) is None:
        return {"ok": False, "reason": "未配置可用的 LLM 端点"}
    schema = _read_confined_mine_schema(workspace)
    prompt = build_repair_prompt(
        objective=str(params.get("objective", "")),
        script=str(params.get("script", "")),
        stderr=str(result.get("stderr", "")),
        schema=schema,
    )
    try:
        data_class = DataClass[params.get("input_data_class", "D3")]
    except KeyError:
        data_class = DataClass.D3
    try:
        out = cast(
            MineRepairOutput,
            LlmGateway(cfg).structured(
                purpose, prompt, MineRepairOutput, data_class=data_class
            ),
        )
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:300]}
    script = clean_script(out.script)
    if not script:
        return {"ok": False, "reason": "LLM 返回了空脚本"}
    try:
        record_repair(
            workspace,
            attempt=attempt,
            script=script,
            diagnosis=out.diagnosis,
            stderr=str(result.get("stderr", "")),
        )
    except (ValueError, OSError) as exc:
        logger.warning("mine record_repair failed for %s: %s", workspace, exc)
        return {"ok": False, "reason": f"修复留痕失败：{type(exc).__name__}: {exc}"[:300]}
    return {"ok": True, "script": script, "diagnosis": out.diagnosis}


@DBOS.workflow()
def mine_workflow(params: dict[str, Any]) -> dict[str, Any]:
    """沙箱运行 →（可选 LLM 修复重跑）→ 产物清单 → 挖掘门 → AWAITING_APPROVAL。

    修复次数由计划参数 ``max_repairs``（0-5，默认 0）控制；每次修复的脚本、
    诊断和错误都留痕在工作区 ``repairs/``，最终产物仍须人工签字。
    approve() 时重新计算工作区 manifest 并与执行时不可变清单精确比对，
    再带 signed_by 重过挖掘门（V11⑤：未签字/被篡改产物不得进入报告）。
    """
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    try:
        max_repairs = max(0, min(int(params.get("max_repairs", 0) or 0), 5))
    except (TypeError, ValueError):
        max_repairs = 0
    repairs: list[dict[str, Any]] = []
    try:
        result = _step_mine_run(params)
    except Exception as exc:
        logger.exception("mine sandbox preparation failed")
        failed = {
            "status": "FAILED",
            "sandbox_returncode": 1,
            "message": f"沙箱准备失败：{type(exc).__name__}: {exc}",
            "gates": {},
        }
        _step_mark_terminal(params, failed)
        return failed
    while result["returncode"] != 0 and len(repairs) < max_repairs:
        stopped = _workflow_guard(params)
        if stopped is not None:
            return stopped
        attempt = len(repairs) + 1
        try:
            repair = _step_mine_repair(params, result, attempt)
        except Exception as exc:
            logger.exception("mine repair step failed")
            repair = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        repairs.append(
            {k: repair.get(k) for k in ("ok", "reason", "diagnosis") if k in repair}
        )
        if not repair.get("ok"):
            break
        stopped = _workflow_guard(params)
        if stopped is not None:
            return stopped
        params = {**params, "script": repair["script"]}
        try:
            result = _step_mine_run(params)
        except Exception as exc:
            logger.exception("mine sandbox preparation failed after repair")
            result = {
                "returncode": 1,
                "stderr": f"沙箱准备失败：{type(exc).__name__}: {exc}",
                "artifacts": [],
                "workspace": str(Path(params["home"]) / "workspaces" / params["task_id"]),
            }
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    if result["returncode"] != 0:
        detail = (result.get("stderr") or "").strip() or "无 stderr 输出"
        tried = f"（已自动修复 {len(repairs)} 次）" if repairs else ""
        failed = {
            "status": "FAILED",
            "sandbox_returncode": result["returncode"],
            "message": f"沙箱脚本退出码 {result['returncode']}{tried}：{detail[-500:]}",
            "gates": {},
            "repairs": repairs,
        }
        _step_mark_terminal(params, failed)
        return failed
    workspace = Path(
        result.get("workspace")
        or (Path(params["home"]) / "workspaces" / str(params["task_id"]))
    )
    manifest = _step_build_and_store_mine_manifest(
        str(params["home"]),
        str(params.get("task_id") or ""),
        str(workspace),
        str(params.get("script", "")),
        str(params.get("sandbox_image") or "docker://python:3.12-slim"),
        ["python", "analysis.py"],
    )
    gate = _step_mining_gate(manifest["artifacts"], None)
    _step_gate_audit(params["home"], params["task_id"], gate)
    out = {
        "status": "AWAITING_APPROVAL",
        "gates": gate,
        "artifacts": manifest["artifacts"],
        "script_sha256": manifest["script_sha256"],
        "manifest": manifest,
        "workspace": str(workspace),
        "repairs": repairs,
    }
    _step_mark_terminal(params, out)
    return out


# ---------------------------------------------------------------------------
# research 工作流（v1.10.11，ADR-22/23：研究分析经计划确认后执行）
# ---------------------------------------------------------------------------


@DBOS.step()
def _step_research_session(params: dict[str, Any]) -> dict[str, Any]:
    """session：从既有 run 创建确定性 AMR 关联草案（P1 薄链路，无 LLM）。"""
    from bacmap.research.models import CreateSessionRequest, ResearchProfile
    from bacmap.research.service import ResearchService

    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    _progress(params, "research_session")
    home = Path(params["home"])
    service = ResearchService(home)
    try:
        profile = ResearchProfile(params.get("profile", "research"))
    except ValueError:
        profile = ResearchProfile.RESEARCH
    view = service.create_session(
        CreateSessionRequest(
            run_id=str(params.get("run_id", "")),
            gene=str(params.get("gene", "")),
            test_name=str(params.get("test_name", "")),
            profile=profile,
            note=str(params.get("note", "")),
        ),
        actor=str(params.get("submitted_by", "research")),
    )
    return {
        "status": "SUCCEEDED",
        "analysis": "session",
        "session_id": view.session.session_id,
        "n": view.stat.n if view.stat else None,
        "artifacts": [a.path for a in view.artifacts],
    }


def _advstats_failure_result(
    home: Path,
    task_id: str,
    params: dict[str, Any],
    message: str,
    *,
    script: str = "",
    image: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> dict[str, Any]:
    """Persist structured failure metadata and ledger entry (ADR-22)."""
    from bacmap.research import advstats
    from bacmap.research.store import ResearchStore

    out_dir = home / "research" / "advstats" / task_id
    method = str(params.get("method", ""))
    summary = advstats.summarize_run(
        None,
        method=method,
        returncode=returncode,
        stderr=stderr,
        result_error=message,
    )
    summary["task_id"] = task_id
    summary.update(
        advstats.artifact_hashes(
            spec=params,
            script=script,
            stderr=stderr,
            payload_text="",
            image=image,
        )
    )
    summary["image"] = image
    result_path = out_dir / "result.json"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        if script:
            (out_dir / "advstats.R").write_text(script, encoding="utf-8")
        (out_dir / "stderr.log").write_text(stderr, encoding="utf-8")
        result_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        logger.warning("could not persist advstats failure artifacts", exc_info=True)
    try:
        with ResearchStore(home) as store:
            store.ledger(
                None,
                "research.advstats",
                str(params.get("submitted_by", "research")),
                advstats.ledger_entry(summary, result_path=result_path),
            )
    except Exception:
        logger.warning("could not persist advstats failure ledger", exc_info=True)
    return {
        "status": "FAILED",
        "analysis": "advstats",
        "message": message,
        "error": summary.get("error", message),
        "script_sha256": summary.get("script_sha256", ""),
        "result": str(result_path),
    }


@DBOS.step()
def _step_research_advstats(params: dict[str, Any]) -> dict[str, Any]:
    """advstats（ADR-22）：类型化规格 → bacmap 渲染 R 脚本 → 固定镜像沙箱 → 归一。

    脚本由 bacmap 从类型化参数渲染（非 agent 编写），计划确认即授权，无挖掘门；
    spec/脚本/输出全部留 SHA-256，写入 ``research/advstats/<task_id>/``。
    """
    from bacmap.research import advstats
    from bacmap.research.advstats import AnalysisSpec

    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    _progress(params, "advstats_sandbox")
    home = Path(params["home"])
    task_id = str(params.get("task_id", "")) or "advstats"
    workspace = home / "workspaces" / task_id
    workspace.mkdir(parents=True, exist_ok=True)

    # 数据零拷贝登记（同 mine：SHA256 证据链）→ 只读挂载
    raw_source = str(params.get("data_path", ""))
    try:
        from bacmap.agent.sandbox.access import (
            reject_protected_home_path,
            validate_input_path,
        )

        source = validate_input_path(raw_source)
        reject_protected_home_path(source, home)
    except Exception as exc:
        return _advstats_failure_result(
            home, task_id, params, f"数据表路径未通过安全校验：{exc}"
        )
    if not source.is_file():
        return _advstats_failure_result(
            home, task_id, params, f"数据表不存在：{source}"
        )
    try:
        from bacmap.store.datasets import DatasetRegistry

        registry = DatasetRegistry(home / "gom.sqlite")
        try:
            dataset = registry.register(
                source,
                registered_by=str(params.get("submitted_by", "research")),
                data_class="D2",
            )
        finally:
            registry.close()
    except Exception as exc:
        return _advstats_failure_result(
            home,
            task_id,
            params,
            f"数据表登记失败：{type(exc).__name__}: {exc}",
        )

    try:
        spec: AnalysisSpec = advstats.AnalysisSpec(
            method=params.get("method", "mixed_logistic"),
            data_path=dataset.mount_guest,
            outcome=str(params.get("outcome", "")),
            treatment=str(params.get("treatment", "")),
            predictors=list(params.get("predictors", []) or []),
            confounders=list(params.get("confounders", []) or []),
            group=str(params.get("group", "")),
            time=str(params.get("time", "")),
            event=str(params.get("event", "")),
            alpha=float(params.get("alpha", 0.05)),
        )
        script = advstats.render_r_script(spec)
    except Exception as exc:
        return _advstats_failure_result(
            home,
            task_id,
            params,
            f"统计规格无效：{type(exc).__name__}: {exc}",
        )
    script_path = workspace / "advstats.R"
    script_path.write_text(script, encoding="utf-8")

    from bacmap.agent.sandbox import SandboxSpec

    image = str(params.get("image") or advstats.DEFAULT_IMAGE)
    sandbox_spec = SandboxSpec(
        image=image,
        command=["Rscript", script_path.name],
        workspace=workspace,
        readonly_mounts={str(source): dataset.mount_guest},
        allowed_readonly_roots=(source,),
    )
    try:
        result = _run_sandbox(sandbox_spec)
    except Exception as exc:  # 环境级失败带回可操作原因
        logger.exception("advstats sandbox failed to start")
        return _advstats_failure_result(
            home,
            task_id,
            params,
            f"沙箱启动失败：{type(exc).__name__}: {exc}",
            script=script,
            image=image,
        )

    out_dir = home / "research" / "advstats" / task_id
    summary = advstats.prepare_result(
        workspace=workspace,
        out_dir=out_dir,
        task_id=task_id,
        params=params,
        script=script,
        image=image,
        method=str(params.get("method", "")),
        returncode=int(result.returncode),
        stderr=str(getattr(result, "stderr", "") or ""),
    )
    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    from bacmap.research.store import ResearchStore

    with ResearchStore(home) as store:
        store.ledger(
            None,
            "research.advstats",
            str(params.get("submitted_by", "research")),
            advstats.ledger_entry(summary, result_path=out_dir / "result.json"),
        )
    if not summary["ok"]:
        return {
            "status": "FAILED",
            "analysis": "advstats",
            "message": str(summary.get("error") or "统计模型运行失败"),
            "script_sha256": summary.get("script_sha256", ""),
            "result": str(out_dir / "result.json"),
        }
    return {
        "status": "SUCCEEDED",
        "analysis": "advstats",
        "method": summary["method"],
        "n": summary.get("n"),
        "estimates": summary.get("estimates", []),
        "diagnostics": summary.get("diagnostics", {}),
        "script_sha256": summary.get("script_sha256", ""),
        "result": str(out_dir / "result.json"),
    }


def _is_local_or_private_gaxis_url(url: str) -> bool:
    """ADR-16: gaxis task execution may only target loopback/private HTTP(S) endpoints."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except OSError:
        return False
    addresses = {str(info[4][0]).split("%", 1)[0] for info in infos}
    if not addresses:
        return False
    for raw in addresses:
        try:
            ip = ip_address(raw)
        except ValueError:
            return False
        eff = ip.ipv4_mapped if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None else ip
        if eff.is_unspecified or eff.is_multicast or eff.is_reserved:
            return False
        if not (eff.is_loopback or (eff.is_private and not eff.is_link_local)):
            return False
    return True


def _validate_gaxis_local_path(raw: str, home: Path | None, *, label: str) -> str:
    """Validate local gaxis file path against sandbox input & protected-home rules."""
    from bacmap.agent.sandbox.access import (
        reject_protected_home_path,
        validate_input_path,
    )

    resolved = validate_input_path(raw)
    if home is not None:
        reject_protected_home_path(resolved, home)
    if not resolved.is_file():
        raise ValueError(f"{label} does not exist or is not a regular file: {resolved}")
    return str(resolved)


def _resolve_gaxis_paths(
    action: str, params: dict[str, Any], home: Path | None
) -> tuple[str, str | None, str]:
    """Resolve and confine local file paths referenced by a gaxis task."""
    code_path_val = ""
    data_path_val: str | None = None
    source_val = str(params.get("source", "")).strip()
    if action == "reproduce":
        raw_code = str(params.get("code_path", "")).strip()
        code_path_val = _validate_gaxis_local_path(raw_code, home, label="code_path")
        raw_data = str(params.get("data_path", "")).strip()
        if raw_data:
            data_path_val = _validate_gaxis_local_path(raw_data, home, label="data_path")
    elif source_val:
        low = source_val.lower()
        if low.startswith("file:"):
            parsed_src = urlparse(source_val)
            source_val = _validate_gaxis_local_path(
                unquote(parsed_src.path), home, label="source"
            )
        elif source_val.startswith(("/", "~")) or (
            not low.startswith(("http://", "https://")) and Path(source_val).exists()
        ):
            source_val = _validate_gaxis_local_path(source_val, home, label="source")
    return code_path_val, data_path_val, source_val


@DBOS.step()
def _step_gaxis_action(params: dict[str, Any]) -> dict[str, Any]:
    """Run a long gaxis action only after the plan/task was approved."""
    import asyncio
    import os

    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    _progress(params, "gaxis_action")
    url = (os.environ.get("BACMAP_GAXIS_URL") or "").strip()
    token = (os.environ.get("BACMAP_GAXIS_TOKEN") or "").strip() or None
    if not url:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "message": "BACMAP_GAXIS_URL is not configured",
        }
    if not _is_local_or_private_gaxis_url(url):
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "message": (
                "ADR-16: BACMAP_GAXIS_URL must be a loopback or private HTTP(S) endpoint"
            ),
        }

    action = str(params.get("gaxis_action", "ingest"))
    home = Path(str(params["home"])) if params.get("home") else None
    try:
        code_path_val, data_path_val, source_val = _resolve_gaxis_paths(
            action, params, home
        )
    except Exception as exc:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "action": action,
            "message": f"gaxis path rejected: {exc}",
        }

    try:
        from gaxis.client import GaxisClient
        from gaxis.models.tools import IngestPaperRequest, ReproduceChartCodeRequest
    except Exception as exc:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "message": f"gaxis client unavailable: {exc}",
        }

    timeout = float(params.get("timeout_s") or 900)

    async def call() -> dict[str, Any]:
        async with GaxisClient(url, token=token, timeout_s=timeout) as client:
            if action == "reproduce":
                result = await client.reproduce_chart_code(
                    ReproduceChartCodeRequest(
                        manifest_id=str(params.get("manifest_id", "")),
                        code_path=code_path_val,
                        data_path=data_path_val,
                        engine=str(params.get("gaxis_engine", "podman")),
                    )
                )
                payload = result.model_dump(mode="json")
                ok = result.run_status == "success"
                return {
                    "status": "SUCCEEDED" if ok else "FAILED",
                    "analysis": "gaxis",
                    "action": "reproduce",
                    "level": result.level,
                    "run_status": result.run_status,
                    "message": result.failure_reason or "reproduced",
                    "outputs": [item.path for item in result.outputs],
                    "lint_ok": result.lint.ok,
                    "result": payload,
                }
            result = await client.ingest_paper(
                IngestPaperRequest(
                    source=source_val,
                    mode=str(params.get("gaxis_mode", "full")),
                    reproduce=str(params.get("gaxis_mode", "full")) == "full",
                )
            )
            return {
                "status": "SUCCEEDED",
                "analysis": "gaxis",
                "action": "ingest",
                "paper_id": result.paper_id,
                "manifest_ids": result.manifest_ids,
                "charts_found": result.charts_found,
                "message": result.message or "ingested",
                "result": result.model_dump(mode="json"),
            }

    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    try:
        out = asyncio.run(call())
    except Exception as exc:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "action": action,
            "message": f"{type(exc).__name__}: {exc}",
        }
    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    return out


@DBOS.step()
def _step_run_dag(params: dict[str, Any]) -> dict[str, Any]:
    """整个 DAG 执行包在单个 DBOS 步骤内。

    重放稳定性：步内以 DagStore 的已完成节点/产物（内容寻址幂等）恢复，
    不再在工作流体里按可变外部状态有条件地调用节点级 DBOS step。
    """
    from bacmap.tasks.engine.dag_engine import run_dag

    return run_dag(params)


@DBOS.workflow()
def research_workflow(params: dict[str, Any]) -> dict[str, Any]:
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    if params.get("analysis") == "gaxis":
        out = _step_gaxis_action(params)
    elif params.get("analysis") == "dag":
        out = _step_run_dag(params)
    elif params.get("analysis") == "advstats":
        out = _step_research_advstats(params)
    else:
        out = _step_research_session(params)
    if _status_is_stopped(out):
        if _is_checkpoint_pause(out):
            _step_mark_terminal(params, out)
        return out
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    _step_mark_terminal(params, out)
    return out


@DBOS.step()
def _step_write_draft(params: dict[str, Any]) -> dict[str, Any]:
    """成稿（provided-draft 模式；LLM 生成走 gateway，本步可注入）。

    引用白名单只来自本地文献知识库中已人审的条目（store.knowledge），
    不接受调用方传入的 known_citations：该参数此前可由计划/任务提交者
    伪造任意 PMID/DOI 从而绕过引用门（ADR-07/V11⑥）。
    """
    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    _progress(params, "draft")
    from bacmap.store.knowledge import KnowledgeStore

    home = Path(params["home"])
    known = KnowledgeStore(home / "data" / "knowledge.sqlite").known_citations()
    return {
        "draft": params.get("draft", ""),
        "known_citations": list(known),
    }


@DBOS.step()
def _step_citation_gate(draft: str, known: list[str]) -> dict[str, Any]:
    from bacmap.tasks import gates

    result = gates.evaluate_citation({"draft": draft, "known_citations": known})
    return result.model_dump(mode="json")


@DBOS.workflow()
def write_workflow(params: dict[str, Any]) -> dict[str, Any]:
    """成稿 → 引用门（V11⑥：不在知识库的引用 → 拒绝）→ AWAITING_APPROVAL。"""
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    draft_result = _step_write_draft(params)
    if _status_is_stopped(draft_result):
        return draft_result
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    gate = _step_citation_gate(draft_result["draft"], draft_result["known_citations"])
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    _step_gate_audit(params["home"], params["task_id"], gate)
    if gate["verdict"] != "pass":
        failed = {
            "status": "FAILED",
            "gates": {"citation": gate},
            "draft": draft_result["draft"],
        }
        _step_mark_terminal(params, failed)
        return failed
    out = {
        "status": "AWAITING_APPROVAL",
        "gates": {"citation": gate},
        "draft": draft_result["draft"],
    }
    _step_mark_terminal(params, out)
    return out


# ---------------------------------------------------------------------------
# curate 工作流（ADR-19：本地流行特征库）
# ---------------------------------------------------------------------------


@DBOS.step()
def _step_curate_build(params: dict[str, Any]) -> dict[str, Any]:
    from bacmap.store import baseline
    from bacmap.tasks import gates
    from bacmap.tasks.engine._outcomes import _canonical_manifest_sha256

    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    _progress(params, "curate_build")
    home = Path(params["home"])
    manifest = baseline.build_candidate(home, params.get("scope"))
    gate = gates.evaluate_baseline_release(manifest)
    gate_d = gate.model_dump(mode="json")
    gate_d["manifest_sha256"] = _canonical_manifest_sha256(manifest)
    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    baseline.save_candidate(home / "baseline.sqlite", params["task_id"], manifest, gate_d)
    if gate.verdict != gates.GateVerdict.PASS:
        return {"status": "FAILED", "gate": gate_d, "n_strains": 0}
    return {
        "status": "AWAITING_APPROVAL",
        "gate": gate_d,
        "n_strains": len(manifest.get("strains", [])),
        "n_excluded": len(manifest.get("excluded", [])),
    }


@DBOS.workflow()
def curate_workflow(params: dict[str, Any]) -> dict[str, Any]:
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    out = _step_curate_build(params)
    if _status_is_stopped(out):
        if _is_checkpoint_pause(out):
            _step_mark_terminal(params, out)
        return out
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    if isinstance(out.get("gate"), dict):
        _step_gate_audit(params["home"], params["task_id"], out["gate"])
    _step_mark_terminal(params, out)
    return out


# DbosTaskEngine 延迟 re-export（task_engine 反向引用本模块的 workflow，
# 顶部互相导入会循环；底部导入时双方均已定义完毕）。
from bacmap.tasks.engine.task_engine import DbosTaskEngine  # noqa: E402

# ---------------------------------------------------------------------------
# record 工作流（v1.7：元数据 / 化验 / 知识库——写操作仍只经任务层）
# ---------------------------------------------------------------------------


def _write_metadata_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.ownership import claim_owner
    from bacmap.store.strain_metadata import StrainMetadataService

    data = dict(record.fields)
    if record.sample_id:
        data["sample_id"] = record.sample_id
    data.update(record.extra)
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as store:
        store.upsert(record.strain_id, data, replace=bool(record.replace))
    claim_owner(home, "isolate", record.strain_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "strain_id": record.strain_id,
        "replaced": bool(record.replace),
        "message": f"recorded metadata for {record.strain_id}",
    }


def _delete_metadata_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.strain_metadata import StrainMetadataService

    with StrainMetadataService(home / "data" / "bacmap.sqlite") as store:
        deleted = store.delete(record.strain_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "strain_id": record.strain_id,
        "deleted": deleted,
        "message": f"deleted metadata for {record.strain_id}",
    }


def _write_specimen_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.specimen_metadata import SpecimenMetadataService

    with SpecimenMetadataService(home / "data" / "bacmap.sqlite") as store:
        merged = store.upsert(record.specimen_id, dict(record.data), replace=bool(record.replace))
    from bacmap.store.ownership import claim_owner

    claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "specimen_id": record.specimen_id,
        "replaced": bool(record.replace),
        "fields": sorted(merged),
        "message": f"recorded specimen metadata for {record.specimen_id}",
    }


def _write_library_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.catalog import library_exists, library_links
    from bacmap.store.library_metadata import LibraryMetadataService

    if not library_exists(home, record.library_id):
        raise ValueError(f"library is not registered in samples.tsv: {record.library_id}")
    links = library_links(home, record.library_id)
    specimen_id = record.specimen_id or links["specimen_id"]
    isolate_id = record.isolate_id or links["isolate_id"]
    if record.specimen_id and not links["specimen_id"]:
        raise ValueError(f"library {record.library_id} is not linked to a specimen")
    if record.isolate_id and not links["isolate_id"]:
        raise ValueError(f"library {record.library_id} is not linked to an isolate")
    if record.specimen_id and links["specimen_id"] and record.specimen_id != links["specimen_id"]:
        raise ValueError(
            f"library {record.library_id} belongs to specimen {links['specimen_id']}, "
            f"not {record.specimen_id}"
        )
    if record.isolate_id and links["isolate_id"] and record.isolate_id != links["isolate_id"]:
        raise ValueError(
            f"library {record.library_id} belongs to isolate {links['isolate_id']}, "
            f"not {record.isolate_id}"
        )
    with LibraryMetadataService(home / "data" / "bacmap.sqlite") as store:
        merged = store.upsert(
            record.library_id,
            dict(record.data),
            specimen_id=specimen_id,
            isolate_id=isolate_id,
            replace=bool(record.replace),
        )
    from bacmap.store.ownership import claim_owner

    claim_owner(home, "library", record.library_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "library_id": record.library_id,
        "specimen_id": specimen_id,
        "isolate_id": isolate_id,
        "replaced": bool(record.replace),
        "fields": sorted(merged["data"]),
        "message": f"recorded library metadata for {record.library_id}",
    }


def _create_specimen(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.ownership import claim_owner
    from bacmap.store.specimens import SpecimenService

    with SpecimenService(home / "data" / "bacmap.sqlite") as store:
        created = store.get(record.specimen_id) is None
        store.ensure(
            record.specimen_id,
            origin=record.origin,
            note=record.note,
            owner_user_id=record.owner_user_id or None,
        )
    if record.owner_user_id:
        claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "specimen_id": record.specimen_id,
        "created": created,
        "message": f"{'created' if created else 'kept'} specimen {record.specimen_id}",
    }


def _create_isolate(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.isolates import IsolateService
    from bacmap.store.ownership import claim_owner
    from bacmap.store.specimens import SpecimenService

    db = home / "data" / "bacmap.sqlite"
    if record.specimen_id:
        with SpecimenService(db) as specimens:
            if specimens.get(record.specimen_id) is None:
                raise ValueError(f"no such specimen: {record.specimen_id}")
    with IsolateService(db) as store:
        created = store.get(record.isolate_id) is None
        store.ensure(
            record.isolate_id,
            lineage_id=record.lineage_id,
            passage=record.passage,
            specimen_id=record.specimen_id or None,
            owner_user_id=record.owner_user_id or None,
        )
    if created and record.owner_user_id:
        claim_owner(home, "isolate", record.isolate_id, record.owner_user_id)
        if record.specimen_id:
            claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "isolate_id": record.isolate_id,
        "created": created,
        "message": f"{'created' if created else 'kept'} isolate {record.isolate_id}",
    }


def _delete_specimen_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.specimen_metadata import SpecimenMetadataService

    with SpecimenMetadataService(home / "data" / "bacmap.sqlite") as store:
        deleted = store.delete(record.specimen_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "specimen_id": record.specimen_id,
        "deleted": deleted,
        "message": f"deleted specimen metadata for {record.specimen_id}",
    }


def _delete_library_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.library_metadata import LibraryMetadataService

    with LibraryMetadataService(home / "data" / "bacmap.sqlite") as store:
        deleted = store.delete(record.library_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "library_id": record.library_id,
        "deleted": deleted,
        "message": f"deleted library metadata for {record.library_id}",
    }


def _lab_affected_strains(
    home: Path, strain_id: str, subject_type: str, subject_id: str
) -> list[str]:
    """按 subject_type 把化验结果主体解析到 strain_genotype_index 中的实际 strain_id。"""
    target = (subject_id or strain_id).strip()
    if not target:
        return []
    if subject_type == "specimen":
        return _resolve_affected_strains(home, specimens={target})
    ids = {item for item in (strain_id.strip(), target) if item}
    return _resolve_affected_strains(home, direct=ids, isolates=ids)


def _update_lab_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.lab_results import LabResultService

    payload = record.model_dump(exclude={"kind", "result_id"}, exclude_none=True)
    with LabResultService(home / "data" / "bacmap.sqlite") as store:
        row = store.update(record.result_id, **payload)
    if row is None:
        raise ValueError(f"no such lab result: {record.result_id}")
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": row.id,
        "strain_id": row.strain_id,
        "subject_type": row.subject_type,
        "subject_id": row.subject_id,
        "affected_strain_ids": _lab_affected_strains(
            home, row.strain_id, row.subject_type, row.subject_id
        ),
        "message": f"updated lab result {row.id}",
    }


def _delete_lab_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.lab_results import LabResultService

    with LabResultService(home / "data" / "bacmap.sqlite") as store:
        existing = store.get_by_id(record.result_id)
        deleted = store.delete(record.result_id)
    affected = (
        _lab_affected_strains(
            home, existing.strain_id, existing.subject_type, existing.subject_id
        )
        if existing is not None
        else []
    )
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": record.result_id,
        "deleted": deleted,
        "strain_id": existing.strain_id if existing is not None else "",
        "subject_type": existing.subject_type if existing is not None else "",
        "subject_id": existing.subject_id if existing is not None else "",
        "affected_strain_ids": affected,
        "message": f"deleted lab result {record.result_id}",
    }


def _delete_isolate_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.workflow.samples_registry import delete_isolate

    try:
        result = delete_isolate(home, record.isolate_id)
    except ValueError as exc:
        return {
            "status": "FAILED",
            "kind": record.kind,
            "isolate_id": record.isolate_id,
            "error_code": "conflict",
            "message": str(exc),
        }
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        **result,
        "message": (
            f"deleted isolate {record.isolate_id}"
            if result.get("deleted")
            else f"no such isolate: {record.isolate_id}"
        ),
    }


def _delete_specimen_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.workflow.samples_registry import delete_specimen

    affected_before = _resolve_affected_strains(home, specimens={record.specimen_id})
    try:
        result = delete_specimen(home, record.specimen_id, force=bool(record.force))
    except ValueError as exc:
        return {
            "status": "FAILED",
            "kind": record.kind,
            "specimen_id": record.specimen_id,
            "error_code": "conflict",
            "message": str(exc),
        }
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        **result,
        "affected_strain_ids": affected_before if result.get("deleted") else [],
        "message": (
            f"deleted specimen {record.specimen_id}"
            if result.get("deleted")
            else f"no such specimen: {record.specimen_id}"
        ),
    }


def _resolve_affected_strains(
    home: Path,
    *,
    direct: set[str] | None = None,
    isolates: set[str] | None = None,
    specimens: set[str] | None = None,
    libraries: set[str] | None = None,
) -> list[str]:
    """Resolve record subjects to concrete strain-index IDs for hotspot watcher."""
    values: set[str] = {item.strip() for item in (direct or set()) if str(item).strip()}
    isolate_ids = {item.strip() for item in (isolates or set()) if str(item).strip()}
    specimen_ids = {item.strip() for item in (specimens or set()) if str(item).strip()}
    library_ids = {item.strip() for item in (libraries or set()) if str(item).strip()}
    if library_ids:
        try:
            from bacmap.store.catalog import library_links

            for library_id in sorted(library_ids):
                links = library_links(home, library_id)
                if links.get("isolate_id"):
                    isolate_ids.add(str(links["isolate_id"]))
                if links.get("specimen_id"):
                    specimen_ids.add(str(links["specimen_id"]))
        except Exception:
            logger.warning("affected-strain library link lookup failed", exc_info=True)
    index_db = home / "gom.sqlite"
    if index_db.is_file() and (isolate_ids or specimen_ids):
        from bacmap.store._sqlite import sqlite_ro_uri

        try:
            with closing(
                sqlite3.connect(sqlite_ro_uri(index_db), uri=True, timeout=10)
            ) as conn:
                for column, ids in (("isolate_id", isolate_ids), ("specimen_id", specimen_ids)):
                    if not ids:
                        continue
                    ordered = sorted(ids)
                    for start in range(0, len(ordered), 500):
                        chunk = ordered[start : start + 500]
                        marks = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            f"SELECT strain_id FROM strain_genotype_index"  # noqa: S608
                            f" WHERE {column} IN ({marks})",
                            tuple(chunk),
                        ).fetchall()
                        values.update(str(row[0]) for row in rows if row[0])
        except sqlite3.Error:
            logger.warning("affected-strain index lookup failed", exc_info=True)
    return sorted(values)


def _record_affected_strain_ids(
    home: Path, record: Any, out: dict[str, Any]
) -> list[str]:
    """Best-effort affected strain IDs for post-task hotspot reconciliation."""
    existing = out.get("affected_strain_ids")
    if isinstance(existing, list) and existing:
        return sorted({str(item) for item in existing if str(item).strip()})
    from bacmap.tasks.records import (
        BatchRecord,
        IsolateCreate,
        IsolateDelete,
        LabResultRecord,
        LibraryMetadataDelete,
        LibraryMetadataRecord,
        MetadataDelete,
        MetadataRecord,
        SpecimenAssign,
        SpecimenCreate,
        SpecimenDelete,
        SpecimenMetadataDelete,
        SpecimenMetadataRecord,
    )

    direct: set[str] = set()
    isolates: set[str] = set()
    specimens: set[str] = set()
    libraries: set[str] = set()
    entries = list(record.rows) if isinstance(record, BatchRecord) else [record]
    for item in entries:
        if isinstance(item, (MetadataRecord, MetadataDelete)):
            direct.add(item.strain_id)
            isolates.add(item.strain_id)
        elif isinstance(
            item, (SpecimenMetadataRecord, SpecimenMetadataDelete, SpecimenCreate, SpecimenDelete)
        ):
            specimens.add(item.specimen_id)
        elif isinstance(item, (LibraryMetadataRecord, LibraryMetadataDelete)):
            libraries.add(item.library_id)
        elif isinstance(item, LabResultRecord):
            target = (item.subject_id or item.strain_id).strip()
            if target:
                if item.subject_type == "specimen":
                    specimens.add(target)
                else:
                    direct.add(target)
                    isolates.add(target)
        elif isinstance(item, IsolateCreate):
            isolates.add(item.isolate_id)
            if item.specimen_id:
                specimens.add(item.specimen_id)
        elif isinstance(item, IsolateDelete):
            isolates.add(item.isolate_id)
        elif isinstance(item, SpecimenAssign):
            direct.update(item.isolates)
            isolates.update(item.isolates)
            libraries.update(item.datasets)
            specimens.add(item.specimen_id)
    return _resolve_affected_strains(
        home,
        direct=direct,
        isolates=isolates,
        specimens=specimens,
        libraries=libraries,
    )


class _TaskStopped(Exception):
    """record 批量事务在行间检测到任务取消/暂停/失败：用于回滚事务。"""


def _deterministic_lab_id(
    task_id: str, row_index: int, payload: dict[str, Any]
) -> str:
    """由 (task_id, 行序号, 规范化载荷哈希) 派生确定性 lab_results.id。

    DBOS step 至多一次语义下，崩溃重放/任务 resume 会重复执行同一行；
    确定性主键让 INSERT 幂等，不产生重复化验结果。
    """
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode(
            "utf-8"
        )
    ).hexdigest()
    return str(uuid5(NAMESPACE_URL, f"bacmap:lab:{task_id}:{row_index}:{digest}"))


def _data_db(home: Path) -> Path:
    from bacmap.store.schema import ensure_data_schema

    db = Path(home) / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    ensure_data_schema(db)
    return db


def _parse_extra(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        loaded = json.loads(str(raw))
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _metadata_upsert_tx(
    conn: sqlite3.Connection, record: Any
) -> tuple[str, str, str | None]:
    """单事务内的 StrainMetadataService.upsert 等价写入（与 store 语义一致）。"""
    from bacmap.store.strain_metadata import METADATA_FIELDS

    core_columns = ["strain_id", *METADATA_FIELDS]
    data = dict(record.fields)
    if record.sample_id:
        data["sample_id"] = record.sample_id
    data.update(record.extra)
    row = conn.execute(
        "SELECT * FROM strain_metadata WHERE strain_id = ?", (record.strain_id,)
    ).fetchone()
    existing_extra = _parse_extra(row["extra"]) if row is not None else {}
    if record.replace:
        core: dict[str, Any] = {
            column: None for column in core_columns if column not in ("strain_id", "sample_id")
        }
        core.update({k: v for k, v in data.items() if k in core_columns})
        if not core.get("sample_id"):
            core["sample_id"] = (
                (str(row["sample_id"]) if row is not None and row["sample_id"] else "")
                or record.strain_id
            )
        merged_extra = {
            k: v
            for k, v in data.items()
            if k not in core_columns
            and k not in ("created_at", "updated_at", "strain_id", "sample_id", "extra")
        }
    else:
        core = {}
        extra_only: dict[str, Any] = {}
        for k, v in data.items():
            if k in core_columns:
                core[k] = v
            elif k not in ("created_at", "updated_at", "extra"):
                extra_only[k] = v
        merged_extra = {**existing_extra, **extra_only}
    now = datetime.now(UTC).isoformat()
    core["strain_id"] = record.strain_id
    core["extra"] = (
        json.dumps(merged_extra, ensure_ascii=False) if merged_extra else None
    )
    core["updated_at"] = now
    if row is not None:
        sets = ", ".join(f"{k} = ?" for k in core)
        conn.execute(
            f"UPDATE strain_metadata SET {sets} WHERE strain_id = ?",  # noqa: S608 — 列名来自常量
            [*core.values(), record.strain_id],
        )
    else:
        if not core.get("sample_id"):
            core["sample_id"] = record.strain_id
        core["created_at"] = now
        cols = ", ".join(core.keys())
        marks = ", ".join("?" for _ in core)
        conn.execute(
            f"INSERT INTO strain_metadata ({cols}) VALUES ({marks})",  # noqa: S608
            list(core.values()),
        )
    return ("isolate", record.strain_id, record.owner_user_id or None)


def _specimen_metadata_upsert_tx(
    conn: sqlite3.Connection, record: Any
) -> tuple[str, str, str | None]:
    from bacmap.store.specimens import validate_specimen_id

    if not validate_specimen_id(record.specimen_id):
        raise ValueError(f"invalid specimen id: {record.specimen_id!r}")
    exists = conn.execute(
        "SELECT 1 FROM specimens WHERE specimen_id = ?", (record.specimen_id,)
    ).fetchone()
    if exists is None:
        raise KeyError(f"no such specimen: {record.specimen_id}")
    existing_row = conn.execute(
        "SELECT data_json FROM specimen_metadata WHERE specimen_id = ?",
        (record.specimen_id,),
    ).fetchone()
    existing_data = _parse_extra(existing_row["data_json"]) if existing_row else {}
    merged = dict(record.data) if record.replace else {**existing_data, **record.data}
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO specimen_metadata"
        " (specimen_id, data_json, created_at, updated_at) VALUES (?,?,?,?)"
        " ON CONFLICT(specimen_id) DO UPDATE SET"
        " data_json=excluded.data_json, updated_at=excluded.updated_at",
        (record.specimen_id, json.dumps(merged, ensure_ascii=False), now, now),
    )
    return ("specimen", record.specimen_id, record.owner_user_id or None)


def _library_metadata_upsert_tx(
    conn: sqlite3.Connection, home: Path, record: Any
) -> tuple[str, str, str | None]:
    from bacmap.store.catalog import library_exists, library_links
    from bacmap.store.library_metadata import validate_library_id

    if not validate_library_id(record.library_id):
        raise ValueError(f"invalid library id: {record.library_id!r}")
    if not library_exists(home, record.library_id):
        raise ValueError(f"library is not registered in samples.tsv: {record.library_id}")
    links = library_links(home, record.library_id)
    specimen_id = record.specimen_id or links["specimen_id"]
    isolate_id = record.isolate_id or links["isolate_id"]
    if record.specimen_id and not links["specimen_id"]:
        raise ValueError(f"library {record.library_id} is not linked to a specimen")
    if record.isolate_id and not links["isolate_id"]:
        raise ValueError(f"library {record.library_id} is not linked to an isolate")
    if (
        record.specimen_id
        and links["specimen_id"]
        and record.specimen_id != links["specimen_id"]
    ):
        raise ValueError(
            f"library {record.library_id} belongs to specimen {links['specimen_id']}, "
            f"not {record.specimen_id}"
        )
    if record.isolate_id and links["isolate_id"] and record.isolate_id != links["isolate_id"]:
        raise ValueError(
            f"library {record.library_id} belongs to isolate {links['isolate_id']}, "
            f"not {record.isolate_id}"
        )
    existing_row = conn.execute(
        "SELECT * FROM library_metadata WHERE library_id = ?", (record.library_id,)
    ).fetchone()
    existing_data = (
        _parse_extra(existing_row["data_json"]) if existing_row is not None else {}
    )
    resolved_specimen = specimen_id
    resolved_isolate = isolate_id
    if resolved_specimen:
        if not links["specimen_id"]:
            raise ValueError(
                f"library {record.library_id} is not linked to a specimen"
            )
        if resolved_specimen != links["specimen_id"]:
            raise ValueError(
                f"library {record.library_id} belongs to specimen "
                f"{links['specimen_id']}, not {resolved_specimen}"
            )
        if (
            conn.execute(
                "SELECT 1 FROM specimens WHERE specimen_id = ?", (resolved_specimen,)
            ).fetchone()
            is None
        ):
            raise KeyError(f"no such specimen: {resolved_specimen}")
    if resolved_isolate:
        if not links["isolate_id"]:
            raise ValueError(f"library {record.library_id} is not linked to an isolate")
        if resolved_isolate != links["isolate_id"]:
            raise ValueError(
                f"library {record.library_id} belongs to isolate "
                f"{links['isolate_id']}, not {resolved_isolate}"
            )
        if (
            conn.execute(
                "SELECT 1 FROM isolates WHERE isolate_id = ?", (resolved_isolate,)
            ).fetchone()
            is None
        ):
            raise KeyError(f"no such isolate: {resolved_isolate}")
    merged = dict(record.data) if record.replace else {**existing_data, **record.data}
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO library_metadata"
        " (library_id, specimen_id, isolate_id, data_json, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(library_id) DO UPDATE SET"
        " specimen_id=excluded.specimen_id, isolate_id=excluded.isolate_id,"
        " data_json=excluded.data_json, updated_at=excluded.updated_at",
        (
            record.library_id,
            resolved_specimen or None,
            resolved_isolate or None,
            json.dumps(merged, ensure_ascii=False),
            now,
            now,
        ),
    )
    return ("library", record.library_id, record.owner_user_id or None)


def _lab_insert_tx(
    conn: sqlite3.Connection,
    record: Any,
    *,
    task_id: str,
    row_index: int,
) -> tuple[str, tuple[str, str | None]]:
    payload = record.model_dump(exclude={"kind", "owner_user_id"})
    strain_id = str(payload.pop("strain_id"))
    category = str(payload.pop("category"))
    test_name = str(payload.pop("test_name"))
    result_value = str(payload.pop("result"))
    result_id = _deterministic_lab_id(
        task_id,
        row_index,
        {**payload, "strain_id": strain_id, "category": category,
         "test_name": test_name, "result": result_value},
    )
    subject_type = str(payload.pop("subject_type", "isolate") or "isolate")
    if subject_type not in {"isolate", "specimen"}:
        raise ValueError("subject_type must be 'isolate' or 'specimen'")
    subject_id = str(payload.pop("subject_id", "") or strain_id)
    if not subject_id:
        raise ValueError("lab result requires a non-empty subject_id")
    if subject_type == "isolate":
        if subject_id != strain_id:
            raise ValueError("isolate lab result subject_id must equal strain_id")
    elif not strain_id:
        strain_id = subject_id
    elif subject_id != strain_id:
        raise ValueError("specimen lab result subject_id must equal strain_id")
    now = datetime.now(UTC).isoformat()
    explicit_extra = payload.pop("extra", None)
    core_fields = {
        "id": result_id,
        "strain_id": strain_id,
        "category": category,
        "test_name": test_name,
        "result": result_value,
        "method": payload.pop("method", "") or "",
        "unit": payload.pop("unit", "") or "",
        "interpretation": payload.pop("interpretation", "") or "",
        "standard": payload.pop("standard", "") or "",
        "tested_date": payload.pop("tested_date", "") or "",
        "tested_by": payload.pop("tested_by", "") or "",
        "lab": payload.pop("lab", "") or "",
        "notes": payload.pop("notes", "") or "",
        "created_at": now,
    }
    # subject_type/subject_id are migrated columns; include for schema v5+.
    extra_keys = {k: v for k, v in payload.items() if v}
    if isinstance(explicit_extra, dict):
        extra_keys = {**explicit_extra, **extra_keys}
    if conn.execute(
        "SELECT 1 FROM lab_results WHERE id = ?", (result_id,)
    ).fetchone() is not None:
        # DBOS 重放/失败任务 resume：同一确定性 ID 已存在，绝不重复插入。
        return result_id, ("isolate" if subject_id == strain_id else "specimen", subject_id)
    # lab_results has subject_type/subject_id columns since data schema migration 5.
    columns = {str(r[1]) for r in conn.execute("PRAGMA table_info(lab_results)")}
    if "subject_type" in columns:
        core_fields["subject_type"] = subject_type
    if "subject_id" in columns:
        core_fields["subject_id"] = subject_id
    core_fields["extra"] = (
        json.dumps(extra_keys, ensure_ascii=False) if extra_keys else None
    )
    cols = ", ".join(core_fields.keys())
    marks = ", ".join("?" for _ in core_fields)
    conn.execute(
        f"INSERT INTO lab_results ({cols}) VALUES ({marks})",  # noqa: S608 — 常量列名
        list(core_fields.values()),
    )
    return result_id, ("isolate" if subject_id == strain_id else "specimen", subject_id)


# Owner claim mapping for lab results follows subject_type/subject_id.
def _claim_record_owners(
    home: Path, claims: list[tuple[str, str, str | None]]
) -> None:
    from bacmap.store.ownership import claim_owner

    for kind, target_id, owner in claims:
        if owner:
            claim_owner(home, kind, target_id, owner)


def _write_lab_record(
    home: Path, record: Any, *, task_id: str = "", row_index: int = 0
) -> dict[str, Any]:
    db = _data_db(home)
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            result_id, _subject = _lab_insert_tx(
                conn, record, task_id=task_id or "lab", row_index=row_index
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    if record.owner_user_id:
        from bacmap.store.ownership import claim_owner

        claim_owner(home, "lab", result_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": result_id,
        "message": f"recorded lab result for {record.strain_id}",
    }


def _write_batch_records(
    home: Path,
    task_id: str,
    rows: list[Any],
    *,
    check_stopped: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """BatchRecord 单连接单事务写入：任一行失败整体回滚；重放按确定性 ID 幂等。"""
    db = _data_db(home)
    counts = {"metadata": 0, "specimen_metadata": 0, "library_metadata": 0, "lab_results": 0}
    claims: list[tuple[str, str, str | None]] = []
    from bacmap.tasks.records import (
        LabResultRecord,
        LibraryMetadataRecord,
        MetadataRecord,
        SpecimenMetadataRecord,
    )

    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            for index, row in enumerate(rows):
                if check_stopped is not None and check_stopped():
                    raise _TaskStopped()
                if isinstance(row, MetadataRecord):
                    claims.append(_metadata_upsert_tx(conn, row))
                    counts["metadata"] += 1
                elif isinstance(row, SpecimenMetadataRecord):
                    claims.append(_specimen_metadata_upsert_tx(conn, row))
                    counts["specimen_metadata"] += 1
                elif isinstance(row, LibraryMetadataRecord):
                    claims.append(_library_metadata_upsert_tx(conn, home, row))
                    counts["library_metadata"] += 1
                elif isinstance(row, LabResultRecord):
                    lab_id, _subject = _lab_insert_tx(
                        conn, row, task_id=task_id, row_index=index
                    )
                    if row.owner_user_id:
                        claims.append(("lab", lab_id, row.owner_user_id))
                    counts["lab_results"] += 1
            if check_stopped is not None and check_stopped():
                raise _TaskStopped()
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    _claim_record_owners(home, claims)
    return {
        "status": "SUCCEEDED",
        "kind": "batch",
        **counts,
        "message": (
            f"imported {counts['metadata']} isolate metadata, "
            f"{counts['specimen_metadata']} specimen metadata, "
            f"{counts['library_metadata']} library metadata and "
            f"{counts['lab_results']} lab result row(s)"
        ),
    }


def _validate_record_cas(home: Path, params: dict[str, Any]) -> None:
    """Recheck approval-time target existence/owner/version/members before writing."""
    target_type = str(params.get("expected_target_type") or "").strip()
    target_id = str(params.get("expected_target_id") or "").strip()
    kind = str(params.get("kind") or "").strip()
    from bacmap.store.wetlab_targets import target_exists, target_owner, target_version

    if target_type and target_id:
        expected_exists_raw = params.get("expected_target_exists")
        expected_exists = (
            bool(expected_exists_raw) if isinstance(expected_exists_raw, bool) else None
        )
        current_exists = target_exists(home, target_type, target_id)
        if kind == "lab_result" and not current_exists:
            raise ValueError(
                f"record target {target_type}:{target_id} no longer exists"
            )
        if expected_exists is not None and current_exists != expected_exists:
            raise ValueError(
                f"record target {target_type}:{target_id} existence changed since approval"
            )
        if current_exists:
            expected_owner = str(params.get("expected_owner_user_id") or "").strip()
            current_owner = target_owner(home, target_type, target_id).strip()
            if current_owner != expected_owner:
                raise ValueError(
                    f"record target {target_type}:{target_id} owner changed since approval"
                )
            expected_version = str(params.get("expected_base_version") or "").strip()
            if (
                expected_version
                and target_version(home, target_type, target_id) != expected_version
            ):
                raise ValueError(
                    f"record target {target_type}:{target_id} version changed since approval"
                )

    member_targets = params.get("expected_member_targets")
    if isinstance(member_targets, list):
        for item in member_targets:
            if not isinstance(item, dict):
                raise ValueError("invalid expected_member_targets entry")
            m_type = str(item.get("target_type") or "").strip()
            m_id = str(item.get("target_id") or "").strip()
            if not m_type or not m_id:
                raise ValueError("invalid expected_member_targets entry")
            m_expected_exists = bool(item.get("exists", True))
            m_current_exists = target_exists(home, m_type, m_id)
            if m_current_exists != m_expected_exists:
                raise ValueError(
                    f"record member target {m_type}:{m_id} existence changed since approval"
                )
            if not m_current_exists:
                continue
            m_expected_owner = str(item.get("owner") or "").strip()
            if target_owner(home, m_type, m_id).strip() != m_expected_owner:
                raise ValueError(
                    f"record member target {m_type}:{m_id} owner changed since approval"
                )
            m_expected_version = str(item.get("version") or "").strip()
            if (
                m_expected_version
                and target_version(home, m_type, m_id) != m_expected_version
            ):
                raise ValueError(
                    f"record member target {m_type}:{m_id} version changed since approval"
                )


@DBOS.step()
def _step_record(params: dict[str, Any]) -> dict[str, Any]:  # noqa: C901 — 判别联合分支集中
    """把一条记录写入对应 store；知识库导入只入暂存，审核另起一条记录任务。"""
    from bacmap.tasks.records import (
        BatchRecord,
        IsolateCreate,
        IsolateDelete,
        KnowledgeApprove,
        KnowledgeImport,
        LabResultDelete,
        LabResultRecord,
        LabResultUpdate,
        LibraryMetadataDelete,
        LibraryMetadataRecord,
        MetadataDelete,
        MetadataRecord,
        SpecimenAssign,
        SpecimenCreate,
        SpecimenDelete,
        SpecimenMetadataDelete,
        SpecimenMetadataRecord,
        parse_record,
    )

    stopped = _stopped_output(params)
    if stopped is not None:
        return stopped
    _progress(params, "record")
    home = Path(params["home"])
    _validate_record_cas(home, params)
    record = parse_record(params)
    actor = str(params.get("submitted_by") or "record")
    task_id = str(params.get("task_id") or "")

    if isinstance(record, MetadataRecord):
        return _write_metadata_record(home, record)

    if isinstance(record, SpecimenMetadataRecord):
        return _write_specimen_metadata(home, record)

    if isinstance(record, LibraryMetadataRecord):
        return _write_library_metadata(home, record)

    if isinstance(record, LabResultRecord):
        return _write_lab_record(home, record, task_id=task_id or "lab", row_index=0)

    if isinstance(record, LabResultUpdate):
        return _update_lab_record(home, record)

    if isinstance(record, LabResultDelete):
        return _delete_lab_record(home, record)

    if isinstance(record, MetadataDelete):
        return _delete_metadata_record(home, record)

    if isinstance(record, SpecimenMetadataDelete):
        return _delete_specimen_metadata(home, record)

    if isinstance(record, LibraryMetadataDelete):
        return _delete_library_metadata(home, record)

    if isinstance(record, SpecimenCreate):
        return _create_specimen(home, record)

    if isinstance(record, IsolateCreate):
        return _create_isolate(home, record)

    if isinstance(record, IsolateDelete):
        return _delete_isolate_record(home, record)

    if isinstance(record, SpecimenDelete):
        return _delete_specimen_record(home, record)

    if isinstance(record, BatchRecord):
        return _write_batch_records(
            home,
            task_id or "batch",
            list(record.rows),
            check_stopped=lambda: bool(
                task_id and _task_state_cancelled(task_id, str(home))
            ),
        )

    if isinstance(record, KnowledgeImport):
        from bacmap.store.knowledge import KnowledgeStore
        from bacmap.store.migrations import migrate
        from bacmap.store.schema import knowledge_migrations

        kdb = home / "data" / "knowledge.sqlite"
        kdb.parent.mkdir(parents=True, exist_ok=True)
        migrate(kdb, knowledge_migrations())
        # DBOS 重放幂等：同一 task 已起草过条目时返回既有 entry_id，不重复插入。
        existing_id: int | None = None
        if task_id:
            try:
                with closing(sqlite3.connect(kdb, timeout=30)) as kconn:
                    row = kconn.execute(
                        "SELECT id FROM knowledge_entries WHERE task_id = ?"
                        " ORDER BY id LIMIT 1",
                        (task_id,),
                    ).fetchone()
                if row is not None:
                    existing_id = int(row[0])
            except sqlite3.Error:
                existing_id = None
        if existing_id is not None:
            entry_id = existing_id
        else:
            payload = record.model_dump(exclude={"kind"})
            payload["kind"] = payload.pop("entry_kind", "literature")
            entry_id = KnowledgeStore(kdb).import_candidate(
                payload, imported_by=actor, task_id=task_id
            )
        return {
            "status": "SUCCEEDED",
            "kind": record.kind,
            "entry_id": entry_id,
            "staged": True,
            "message": f"staged knowledge entry {entry_id} (awaiting approval)",
        }

    if isinstance(record, SpecimenAssign):
        from bacmap.store.catalog import library_links
        from bacmap.store.isolates import IsolateService
        from bacmap.workflow.samples_registry import assign_specimens

        old_specimens: set[str] = {record.specimen_id}
        old_isolates: set[str] = set(record.isolates)
        old_libraries: set[str] = set(record.datasets)
        data_db = _data_db(home)
        with IsolateService(data_db) as isolate_store:
            for isolate_id in record.isolates:
                row = isolate_store.get(isolate_id)
                if row is not None and row.get("specimen_id"):
                    old_specimens.add(str(row["specimen_id"]))
        for library_id in record.datasets:
            links = library_links(home, library_id)
            if links.get("specimen_id"):
                old_specimens.add(str(links["specimen_id"]))
            if links.get("isolate_id"):
                old_isolates.add(str(links["isolate_id"]))
        affected_before = _resolve_affected_strains(
            home,
            isolates=old_isolates,
            specimens=old_specimens,
            libraries=old_libraries,
        )
        results: list[dict[str, Any]] = []
        if record.datasets:
            results.append(
                assign_specimens(
                    home,
                    {dataset: record.specimen_id for dataset in record.datasets},
                    by="dataset",
                )
            )
        if record.isolates:
            results.append(
                assign_specimens(
                    home,
                    {isolate: record.specimen_id for isolate in record.isolates},
                    by="isolate",
                )
            )
        from bacmap.store.ownership import claim_owner

        claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
        for isolate_id in record.isolates:
            claim_owner(home, "isolate", isolate_id, record.owner_user_id)
        for dataset_id in record.datasets:
            claim_owner(home, "library", dataset_id, record.owner_user_id)
        affected_after = _resolve_affected_strains(
            home,
            isolates=set(record.isolates),
            specimens={record.specimen_id},
            libraries=set(record.datasets),
        )
        return {
            "status": "SUCCEEDED",
            "kind": record.kind,
            "specimen_id": record.specimen_id,
            "affected_strain_ids": sorted(set(affected_before) | set(affected_after)),
            "updated": sum(int(r["updated"]) for r in results),
            "missing": sorted({m for r in results for m in r["missing"]}),
            "message": f"assigned data to specimen {record.specimen_id}",
        }

    # KNOWLEDGE_APPROVE：人审后才成为引用门认可来源
    from bacmap.store.knowledge import KnowledgeStore

    store = KnowledgeStore(home / "data" / "knowledge.sqlite")
    if not isinstance(record, KnowledgeApprove):  # pragma: no cover — 判别联合已保证
        return {"status": "FAILED", "kind": record.kind, "message": "unexpected record kind"}
    try:
        store.approve(record.entry_id, approver=actor)
    except KeyError:
        return {
            "status": "FAILED",
            "kind": record.kind,
            "message": f"no knowledge entry {record.entry_id}",
        }
    except ValueError as exc:  # 已审核：不得覆盖原审核人
        return {"status": "FAILED", "kind": record.kind, "message": str(exc)}
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "entry_id": record.entry_id,
        "approved_by": actor,
        "message": f"approved knowledge entry {record.entry_id}",
    }


@DBOS.workflow()
def record_workflow(params: dict[str, Any]) -> dict[str, Any]:
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    try:
        out = _step_record(params)
    except _TaskStopped:
        # 批量事务已整体回滚；任务行已处于取消/暂停/失败停止态，不覆盖终态。
        return _stopped_output(params) or _stopped_envelope(
            str(params.get("task_id") or ""), "cancelled"
        )
    except Exception as exc:  # 记录失败原因进任务消息，而不是只剩裸 workflow ERROR
        logger.exception("record step failed")
        stopped = _workflow_guard(params)
        if stopped is not None:
            return stopped
        failed = {"status": "FAILED", "message": f"{type(exc).__name__}: {exc}"}
        _step_mark_terminal(params, failed)
        return failed
    if _status_is_stopped(out):
        if _is_checkpoint_pause(out):
            _step_mark_terminal(params, out)
        return out
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    if out.get("status") != "SUCCEEDED":
        failed = {**out, "status": "FAILED"}
        _step_mark_terminal(params, failed)
        return failed
    if "affected_strain_ids" not in out:
        try:
            from bacmap.tasks.records import parse_record

            affected_record = parse_record(params)
            affected_ids = _record_affected_strain_ids(
                Path(params["home"]), affected_record, out
            )
            if affected_ids:
                out = {**out, "affected_strain_ids": affected_ids}
        except Exception:
            logger.warning("record affected-strain resolution failed", exc_info=True)
    _step_mark_terminal(params, out)
    return out


# ---------------------------------------------------------------------------
# reanalyze（v1.10.39）：快照 + 指定 stage 补跑
# ---------------------------------------------------------------------------


@DBOS.step()
def _step_prepare_reanalysis(params: dict[str, Any]) -> dict[str, Any]:
    from bacmap.tasks.reanalyze import prepare_reanalysis

    home = Path(params["home"])
    result = prepare_reanalysis(
        home,
        list(params["samples"]),
        list(params["steps"]),
        str(params["task_id"]),
        str(params.get("base_run_id") or ""),
        resumed=bool(params.get("resumed", False)),
    )
    return {
        "base_run_id": result["base"]["run_id"],
        "base_task_id": result["base"]["task_id"],
        "run_dir": str(result["run_dir"]),
        "annotation_preserved": bool(result.get("annotation_preserved", False)),
        "expanded_cold_artifacts": int(result.get("expanded_cold_artifacts", 0)),
    }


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


@DBOS.step()
def _step_run_reanalyze(params: dict[str, Any], prepared: dict[str, Any]) -> dict[str, Any]:
    from bacmap.workflow.runner import WorkflowRunner

    started_at = datetime.now(UTC)
    home = Path(params["home"])
    stopped = _stopped_output(params)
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
        with _memory_arbiter_for(home).heavy_step():
            deployed = _deploy_for_home(home)
            _verify_deployed_project_root(deployed, home)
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
            configured_cores = _snakemake_cores(deployed, {})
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
                proc = _run_targets_with_retry(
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


@DBOS.step()
def _step_preflight_reanalyze(params: dict[str, Any]) -> dict[str, Any] | None:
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


@DBOS.step()
def _step_link_run_results(home_s: str, task_id: str, samples: list[str]) -> None:
    from bacmap.store.results_layout import link_run_results

    link_run_results(Path(home_s), task_id, samples)


@DBOS.step()
def _step_mark_run_ingested(run_id: str, home_s: str) -> None:
    from bacmap.store import runs as runs_store

    runs_store.mark_ingested(run_id, Path(home_s) / "runs.sqlite")


@DBOS.workflow()
def reanalyze_workflow(params: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
    """在既有 run 上补跑指定阶段，生成新 run；base 保持不可变。"""
    home = Path(params["home"])
    samples = list(params["samples"])
    steps = list(params["steps"])
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped

    preflight = _step_preflight_reanalyze(params)
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    if preflight is not None and not preflight["ok"]:
        failed = {
            "status": "FAILED",
            "snakemake_returncode": 0,
            "message": "数据库预检失败：\n" + str(preflight.get("failure_message") or ""),
            "gates": {},
        }
        _step_mark_terminal(params, failed)
        return failed
    if preflight is not None and preflight.get("decisions"):
        logger.warning(
            "typing schemes available but not enabled (reanalyze): %s",
            ", ".join(str(name) for name in preflight["decisions"]),
        )

    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    try:
        prepared = _step_prepare_reanalysis(params)
    except Exception as exc:
        logger.exception("reanalyze snapshot failed")
        failed = {
            "status": "FAILED",
            "snakemake_returncode": 0,
            "message": f"补跑准备失败：{type(exc).__name__}: {exc}",
            "gates": {},
        }
        _step_mark_terminal(params, failed)
        return failed
    if _status_is_stopped(prepared):
        return prepared

    params = {
        **params,
        "base_run_id": prepared["base_run_id"],
        "base_task_id": prepared["base_task_id"],
    }
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    rc = _step_run_reanalyze(params, prepared)
    if "returncode" not in rc:
        # 步骤内已检测到任务停止并返回停止信封（或异常信封）。
        stopped = _workflow_guard(params)
        if stopped is not None:
            return stopped
        if _status_is_stopped(rc):
            return rc
    params = {
        **params,
        "_run_times": {"started_at": rc.get("started_at"), "ended_at": rc.get("ended_at")},
    }
    # 取消/暂停守卫必须在 snakemake 成功之后、任何不可逆副作用（alias 切换、
    # 新 run 记录、GOM/report）之前执行。
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    if rc["returncode"] != 0:
        detail = rc.get("error") or rc.get("stderr_tail") or "无 stderr 输出"
        failed = {
            "status": "FAILED",
            "snakemake_returncode": rc["returncode"],
            "message": f"snakemake 退出码 {rc['returncode']}：{detail}",
            "gates": {},
        }
        _step_mark_terminal(params, failed)
        return failed

    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    _step_link_run_results(str(home), str(params["task_id"]), samples)
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    run = _step_create_run(params)
    _step_finish_run(run["run_id"], params)
    run_dir = prepared["run_dir"]
    out: dict[str, Any] = {
        "status": "SUCCEEDED",
        "run_id": run["run_id"],
        "base_run_id": prepared["base_run_id"],
        "steps": steps,
        "gates": {},
    }
    for sample in samples:
        stopped = _workflow_guard(params)
        if stopped is not None:
            return stopped
        summary = _step_load_summary(str(home), sample, str(run_dir))
        object_id: str | None = None
        if summary:
            object_id = _step_ingest_gom(str(home), sample, run["run_id"], summary)
        gate_out = _step_gate(str(home), sample, "", run_dir)
        if object_id is not None:
            _step_record_gate(str(home), object_id, gate_out)
        out["gates"][sample] = gate_out
        out.setdefault("reports", {})[sample] = _step_report(sample, run_dir)
    _step_mark_run_ingested(run["run_id"], str(home))
    # reanalyze 与 analyze 保持同一冷热布局：成功收尾压缩冷产物（含本次重跑
    # annotation 留下的新明文文件）。无条件走 DBOS step，避免工作流体读盘分支。
    out["compacted"] = _step_compact(str(run_dir), samples)
    if any(gate["verdict"] != "pass" for gate in out["gates"].values()):
        out["status"] = "AWAITING_APPROVAL"
    stopped = _workflow_guard(params)
    if stopped is not None:
        return stopped
    _step_mark_terminal(params, out)
    return out
