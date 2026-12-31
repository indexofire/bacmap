"""DBOS-backed TaskEngine（ADR-06 默认实现；ADR-02：唯一导入 dbos 的模块群）。

analyze 任务为直线工作流（冻结设计 §5）：运行 → 运行记录 → 最小 GOM 入库
→ 分析结论门。门产出 NEEDS_HUMAN_REVIEW 时任务进入 AWAITING_APPROVAL，
approve() 后落 SUCCEEDED。

步骤与工作流采用 DBOS 规范的模块级装饰器（恢复语义要求步骤身份跨执行
稳定）；测试经模块级可注入辅助（_run_snakemake 等）monkeypatch。

**本模块只保留 step/workflow 编排核与可注入运行时钩子**（所有 ``@DBOS.step()``
与 ``@DBOS.workflow()`` 保持在 ``bacmap.tasks.engine.dbos_engine`` 模块命名空间内，
确保持久化检查点与测试 monkeypatch 契约 100% 兼容）。其余领域实现拆至：
- ``_runtime``：DBOS 单例生命周期；
- ``_outcomes``：审批副作用 + 工作流状态→任务终态映射；
- ``_analyze_pipeline``：analyze 管线解析、队列目标构建与 CheckM2 预检；
- ``_ingest_helpers``：GOM / cgMLST / 队列汇总入库；
- ``_mine_helpers``：mine 沙箱执行、工作区清扫与 LLM 自修复；
- ``_research_gaxis_helpers``：科研 advstats 沙箱统计与 gaxis 远程图表协作；
- ``_record_ops``：湿实验元数据/标本/分离株/化验/批量记录与 CAS；
- ``_reanalyze_helpers``：部分重分析预检、清单改写与执行实现；
- ``task_engine``：DbosTaskEngine（tasks.sqlite CRUD/对账/审批落库）。
"""

from __future__ import annotations

import csv
import json
import logging
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dbos import DBOS

from bacmap.tasks.spec import Approval, TaskId, TaskState  # noqa: F401 — re-export（模块契约）

logger = logging.getLogger(__name__)
_DEPLOY_LOCK = threading.RLock()

# --- 拆分模块 re-export（模块契约：测试/既有导入路径不变） ---------------------
from bacmap.tasks.engine._analyze_pipeline import (  # noqa: F401,E402
    _build_filtered_run_targets,
    _cohort_targets,
    _deployed_config,
    _effective_genome_qc_config,
    _emit_genome_qc_alert,
    _filtered_cohort_targets,
    _merge_config,
    _merge_task_tool_params,
    _panel_selection,
    _prepare_pipeline_runtime,
    _resolve_analyze_pipeline_state,
    _run_checkm2_pre_gate_impl,
    _write_red_blocked_summary,
    _write_run_samples,
)
from bacmap.tasks.engine._ingest_helpers import (  # noqa: F401,E402
    _analysis_provenance,
    _ensure_task_object,
    _ingest_analysis_object,
    _ingest_cgmlst_profiles_impl,
    _ingest_cohorts_impl,
    _ingest_gom_impl,
    _report_skipped_inputs,
    _run_results_base,
)
from bacmap.tasks.engine._mine_helpers import (  # noqa: F401,E402
    _MINE_CONTEXT_MAX_BYTES,
    _clean_mine_workspace,
    _mine_repair_impl,
    _mine_run_impl,
    _mine_sandbox_failure,
    _read_confined_mine_schema,
)
from bacmap.tasks.engine._outcomes import (  # noqa: F401,E402
    _APPROVE_FINALIZERS,
    _MINE_INTERNAL_FILES,
    _finalize_curate_approval,
    _finalize_mine_approval,
    _map_workflow_outcome,
    _mine_artifacts,
)
from bacmap.tasks.engine._reanalyze_helpers import (  # noqa: F401,E402
    _preflight_reanalyze_impl,
    _reanalyze_env_flags,
    _run_reanalyze_impl,
    _sample_is_red_in_dir,
    _update_reanalyze_pipeline_manifest,
)
from bacmap.tasks.engine._record_ops import (  # noqa: F401,E402
    _claim_record_owners,
    _create_isolate,
    _create_specimen,
    _data_db,
    _delete_isolate_record,
    _delete_library_metadata,
    _delete_metadata_record,
    _delete_specimen_metadata,
    _delete_specimen_record,
    _deterministic_lab_id,
    _execute_record_step,
    _lab_affected_strains,
    _lab_insert_tx,
    _library_metadata_upsert_tx,
    _metadata_upsert_tx,
    _parse_extra,
    _record_affected_strain_ids,
    _resolve_affected_strains,
    _specimen_metadata_upsert_tx,
    _TaskStopped,
    _update_lab_record,
    _validate_record_cas,
    _write_batch_records,
    _write_lab_record,
    _write_library_metadata,
    _write_metadata_record,
    _write_specimen_metadata,
)
from bacmap.tasks.engine._research_gaxis_helpers import (  # noqa: F401,E402
    _advstats_failure_result,
    _is_local_or_private_gaxis_url,
    _resolve_gaxis_paths,
    _run_advstats_impl,
    _run_gaxis_action_impl,
    _validate_gaxis_local_path,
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


def _checkm2_gate_runtime_ready() -> bool:
    """本机是否已安装 checkm2 与 CHECKM2DB（仅在就绪时激活 Stage 0 预门控）。"""
    from bacmap.core.analysis.genome_qc import checkm2_runtime_ready

    binary, db_path = checkm2_runtime_ready()
    return binary is not None and db_path is not None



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
    return _run_checkm2_pre_gate_impl(
        runner=runner,
        home=home,
        deployed=deployed,
        run_dir=run_dir,
        task_id=task_id,
        params=params,
        pipeline_mods=pipeline_mods,
        compiled_cfg=compiled_cfg,
        cfg=cfg,
        cores=cores,
        overrides=overrides,
        env_overrides=env_overrides,
        checkm2_ready_fn=_checkm2_gate_runtime_ready,
        run_targets_fn=_run_targets_with_retry,
        progress_fn=_progress,
        task_cancelled_fn=_task_state_cancelled,
    )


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



@DBOS.step()
def _step_ingest_gom(home_s: str, sample: str, run_id: str, summary: dict[str, Any]) -> str:
    return _ingest_gom_impl(home_s, sample, run_id, summary)


@DBOS.step()
def _step_ingest_cgmlst_profiles(
    home_s: str, samples: list[str], run_id: str, run_dir_s: str | None = None
) -> int:
    return _ingest_cgmlst_profiles_impl(home_s, samples, run_id, run_dir_s)


@DBOS.step()
def _step_ingest_cohorts(home_s: str, run_id: str, run_dir_s: str | None = None) -> int:
    return _ingest_cohorts_impl(home_s, run_id, run_dir_s)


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


@DBOS.step()
def _step_gate_audit(home_s: str, task_id: str, gate_result: dict[str, Any]) -> None:
    """把无样本锚点的门评估写入 GOM 任务对象（§4.2/ADR-07）。"""
    from bacmap.store.genome_object_service import record_gate_event
    from bacmap.tasks.engine._progress import record_step

    home = Path(home_s)
    record_step(home, task_id, "gate")
    object_id = _ensure_task_object(home, task_id)
    record_gate_event(home / "gom.sqlite", object_id, gate_result)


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



@DBOS.step()
def _step_mine_run(params: dict[str, Any]) -> dict[str, Any]:
    return _mine_run_impl(
        params,
        build_sandbox_spec_fn=_build_sandbox_spec,
        progress_fn=_progress,
        run_sandbox_fn=_run_sandbox,
        sandbox_backend_name_fn=_sandbox_backend_name,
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



@DBOS.step()
def _step_mine_repair(
    params: dict[str, Any], result: dict[str, Any], attempt: int
) -> dict[str, Any]:
    return _mine_repair_impl(
        params,
        result,
        attempt,
        stopped_output_fn=_stopped_output,
    )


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



@DBOS.step()
def _step_research_advstats(params: dict[str, Any]) -> dict[str, Any]:
    return _run_advstats_impl(
        params,
        progress_fn=_progress,
        run_sandbox_fn=_run_sandbox,
        stopped_output_fn=_stopped_output,
    )


@DBOS.step()
def _step_gaxis_action(params: dict[str, Any]) -> dict[str, Any]:
    return _run_gaxis_action_impl(
        params,
        progress_fn=_progress,
        stopped_output_fn=_stopped_output,
    )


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



@DBOS.step()
def _step_record(params: dict[str, Any]) -> dict[str, Any]:
    return _execute_record_step(
        params,
        progress_fn=_progress,
        stopped_output_fn=_stopped_output,
        task_cancelled_fn=_task_state_cancelled,
    )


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



@DBOS.step()
def _step_run_reanalyze(params: dict[str, Any], prepared: dict[str, Any]) -> dict[str, Any]:
    return _run_reanalyze_impl(
        params,
        prepared,
        deploy_for_home_fn=_deploy_for_home,
        memory_arbiter_for_fn=_memory_arbiter_for,
        run_targets_with_retry_fn=_run_targets_with_retry,
        snakemake_cores_fn=_snakemake_cores,
        stopped_output_fn=_stopped_output,
        verify_deployed_project_root_fn=_verify_deployed_project_root,
    )


@DBOS.step()
def _step_preflight_reanalyze(params: dict[str, Any]) -> dict[str, Any] | None:
    return _preflight_reanalyze_impl(params)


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


# DbosTaskEngine 延迟 re-export（task_engine 反向引用本模块的 workflow，
# 必须在 workflow 全部定义完后再导入）。
from bacmap.tasks.engine.task_engine import DbosTaskEngine  # noqa: E402
