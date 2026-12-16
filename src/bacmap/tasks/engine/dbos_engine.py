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

import csv
import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from dbos import DBOS

from bacmap.tasks.spec import Approval  # noqa: F401 — re-export（模块契约）

logger = logging.getLogger(__name__)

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
) -> Any:
    """带锁自愈/退避的目标执行（v1.10.23 抽取复用：prelim 与最终两阶段共用）。"""
    import time as _time

    for attempt in range(4):
        result = runner.run(
            targets=targets,
            cores=cores,
            config_overrides=overrides,
            env_overrides=env_overrides,
        )
        if result.returncode == 0:
            from bacmap.store.results_layout import link_run_results

            link_run_results(home, task_id, params["samples"])
            return result
        if "LockException" not in (result.stderr or ""):
            return result
        if _clear_stale_snakemake_locks(home):
            continue
        wait_s = 45 * (attempt + 1)
        logger.warning("snakemake 目录锁被占用（attempt %d/4），%ds 后重试", attempt + 1, wait_s)
        _time.sleep(wait_s)
    return result


def _panel_selection(home: Path, params: dict[str, Any]) -> Any:
    """本次运行的 panel 覆盖（None = 使用管理员默认值）。"""
    selected = params.get("panel_databases")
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


def _cohort_targets(deployed: Path, params: dict[str, Any], run_dir: Path) -> list[str]:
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

    from bacmap.core.pathogen_registry import get_workflow_tables, resolve_species

    tables = get_workflow_tables()
    codes_by_sample = {
        str(s): resolve_species(species.get(str(s), "")) for s in samples
    }
    # 按样本（不是按去重后的物种码）计数：同组 2 株必须算 2。
    run_codes = [code for code in codes_by_sample.values() if code]
    targets: list[str] = []
    # SNP cohort 摘要只挂 rule all，此前从未作为显式目标传给 Snakemake → 永不产出，
    # 而 ingestion 却在找 snp/*/snp_summary.json。按本次样本（reads 且同 SNP 组 ≥2）
    # 追加目标；snp.smk 的分组样本由 run-scoped samples_file 限定为本次样本。
    for group, spec in tables.snp_groups.items():
        group_species = set(spec.get("species") or [])
        members = [
            str(s)
            for s in samples
            if reads.get(str(s)) and codes_by_sample.get(str(s)) in group_species
        ]
        if len(members) >= 2:
            targets.append(str(Path(run_dir) / "snp" / group / "snp_summary.json"))
    if cfg.get("cgmlst", {}).get("run_cgmlst_cohort"):
        for group, spec in tables.cgmlst_species_groups.items():
            group_species = set(spec.get("species") or [])
            members = [code for code in run_codes if code in group_species]
            # 与 cgmlst.smk:222-235 / snp.smk 的“≥2 样本”门保持一致：单株组不构成
            # cohort，Snakemake 侧会跳过该组（_CGMLST_GROUP_SCHEMES 无此键），
            # 若这里仍请求目标就会在 DAG 构建期抛 KeyError(group)。
            if len(members) >= 2:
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
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(
                fh, fieldnames=fieldnames, delimiter="\t", extrasaction="ignore"
            )
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
    except OSError:
        logger.warning("cannot write run-scoped samples.tsv", exc_info=True)
        return None
    return target


def _run_snakemake(params: dict[str, Any]) -> Any:
    from bacmap.workflow.runner import WorkflowRunner, deploy

    home = Path(params["home"])
    # 必须走 deploy()：全新 BACMAP_HOME 下 <home>/workflows/bacmap 尚不存在，
    # 直接把它当 cwd 会 FileNotFoundError；而显式传 deployed_dir 又会跳过内容哈希
    # 检查（升级后仍跑旧模板）。deploy() 幂等且内容变化时自动重部署。
    deployed = deploy()
    if deployed != home / "workflows" / "bacmap":
        logger.warning(
            "engine home %s 与规范部署目录 %s 不一致（BACMAP_HOME 未对齐？）", home, deployed
        )
    from bacmap.store.results_layout import link_run_results, run_results_dir

    task_id = str(params.get("task_id", ""))
    run_dir = run_results_dir(home, task_id) if task_id else home / "results"
    run_dir.mkdir(parents=True, exist_ok=True)
    annotation = bool(params.get("annotation", True))
    env_overrides = {"BACMAP_ANNOTATION_ENABLED": "1" if annotation else "0"}
    # 供 Snakemake 的 database_preflight 规则读取本次真实样本子集（而不是
    # 全量 samples.tsv），直跑场景也有一致的缺库检查。
    try:
        (run_dir / ".bacmap_request.json").write_text(
            json.dumps(
                {"samples": list(params.get("samples") or []), "annotation": annotation},
                ensure_ascii=False,
            ),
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
    targets += _cohort_targets(deployed, params, run_dir)
    # 同一部署目录有 Snakemake 目录锁：并发 analyze（TUI+CLI 同时提交是合法用户行为）
    # 会撞 LockException——退避重试而非直接失败（v1.4.39）。

    overrides = {"workdir": f"results/runs/{task_id}"} if task_id else {}
    run_samples = _write_run_samples(deployed, params, run_dir)
    if run_samples is not None:
        overrides["samples_file"] = str(run_samples)
    # v1.10.72：用户在提交时勾选的毒力/耐药/质粒面板 → 运行专属
    # tool_selection.yaml（保留管理员默认的物种特异库与 gmlst 选择）。
    selection = _panel_selection(home, params)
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

    cfg = _deployed_config(deployed)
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


def _memory_arbiter() -> Any:
    """构建本地模型资源仲裁器（ADR-17 / §4.5 ``[llm.resources]``）。

    模型与管线同机（co_located=true）时启用：内存密集步骤前检查可用内存，
    不足则 POST /unload 释放 Strata，步骤后 /load 恢复；模型独立主机时直通。
    测试可 monkeypatch 本函数以隔离内存探测与网络。
    """
    from bacmap.agent.llm.arbitration import StrataArbiter
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.config import config_path

    cfg = load_llm_config(config_path())
    if not cfg.resources.co_located:
        return StrataArbiter(enabled=False)
    admin_url = "http://127.0.0.1:8080"
    endpoint = cfg.endpoints.get("strata") or next(iter(cfg.endpoints.values()), None)
    if endpoint is not None:
        if endpoint.admin_url:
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
        with _memory_arbiter().heavy_step():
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


@DBOS.step()
def _step_create_run(params: dict[str, Any]) -> dict[str, Any]:
    from bacmap.store import runs

    _progress(params, "run_record")
    home = Path(params["home"])
    # 真实执行区间由 _step_run 产出、经 params["_run_times"] 传入（v1.10.25）；
    # 本 step 保持单参签名，测试对它的 monkeypatch 契约不变。
    started_at, finished_at = _run_times(params.get("_run_times") or {}, params)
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
    with closing(sqlite3.connect(db, timeout=30)) as conn, conn:
        changed = (
            conn.execute(
                "UPDATE tasks SET state = ?, message = COALESCE(?, message), updated_at = ?"
                " WHERE task_id = ? AND state = ?",
                (state.value, message, datetime.now(UTC).isoformat(), task_id, "running"),
            ).rowcount
            > 0
        )
        if changed:
            event_log.append_on(
                conn,
                EventType.TASK_STATE,
                task_id=task_id,
                actor="engine",
                payload={"state": state.value, "message": message or ""},
                data_class=DataClass.D2,
            )
            notifications.append_on(
                conn,
                task_id,
                "finished",
                state=state.value,
                progress_pct=100,
            )
    return changed


@DBOS.step()
def _step_mark_terminal(params: dict[str, Any], result: dict[str, Any]) -> None:
    mark_task_terminal(Path(params["home"]), str(params.get("task_id") or ""), result)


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
    from bacmap.store.catalog import library_identity
    from bacmap.store.strain_index import StrainGenotypeIndex, _extract_genotype

    home = Path(home_s)
    steps = summary.get("steps", {}) or {}
    metrics = summary_metrics(steps if isinstance(steps, dict) else {})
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
        "summary": summary,
    }
    provenance = _analysis_provenance(home, run_id)
    object_id = _ingest_analysis_object(
        home, f"analysis:{sample}:{run_id}", sample, payload, provenance, species or None
    )

    # 同步本地菌株特征索引（ADR-19 读回/去重）：与 GOM 同库，供 bio_search_samples。
    genotype = _extract_genotype(payload)
    identity = library_identity(home, sample)
    genes = genotype["amr_genes"]
    idx = StrainGenotypeIndex(home / "gom.sqlite")
    try:
        idx.upsert(
            strain_id=sample,
            organism=species,
            species=genotype["species"],
            serotype=genotype["serotype"],
            serotype_method=genotype["serotype_method"],
            mlst_scheme=genotype["mlst_scheme"],
            mlst_st=genotype["mlst_st"],
            plasmid_types=genotype["plasmid_types"],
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
            n_plasmid=len(genotype["plasmid_types"]),
            owner_user_id=identity["owner_user_id"],
        )
    finally:
        idx.close()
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
    """目录直入登记（v1.4.38/39）：``fasta_dir``（物种逐株 gside 自动识别）或
    ``fastq_dir``（配对识别，species 省略时登记 UNK）→ samples.tsv。
    登记是写操作，经由任务引擎执行（助手可直接规划这些参数）。"""
    from bacmap.workflow.samples_registry import register_fastas, register_fastqs_dir

    _progress(params, "register_inputs")
    home = Path(params["home"])
    species = str(params.get("species") or "")
    owner = str(params.get("owner_user_id") or "")
    if params.get("fasta_dir"):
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


def _task_state_cancelled(task_id: str, home_s: str) -> bool:
    """任务行是否已进入人工终态（cancelled/failed）——纯函数，测试直调。

    DBOS 在进程重启时会恢复一切非终态工作流——若任务行已标记 cancelled
    而工作流被重放，这里返回 True 让工作流立即以 CANCELLED 收场（终态），
    不再占用管线锁。取消语义从"只改任务行"升级为"任务行 + 工作流双终态"。
    """
    import sqlite3

    db = Path(home_s) / "tasks.sqlite"
    if not db.is_file() or not task_id:
        return False
    try:
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    except sqlite3.Error:
        return False
    # paused 与 cancelled/failed 同为工作流停止态：用户暂停后，重放的工作流
    # 在边界即刻收场（resume 经 task_engine.resume_task 重建工作流续跑）。
    return bool(row) and str(row[0]) in {"cancelled", "failed", "paused"}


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


@DBOS.step()
def _step_preflight_analyze(params: dict[str, Any]) -> dict[str, Any] | None:
    """analyze 资源预检（DBOS 步骤：重放必须看到同一结果，不能在工作流体读盘分支）。"""
    from bacmap.core.pipeline.resources import preflight_resources

    home = Path(str(params["home"]))
    try:
        preflight = preflight_resources(
            home,
            list(params.get("samples") or []),
            annotation=bool(params.get("annotation", True)),
            selection=_panel_selection(home, params),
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

    # 防唤醒守卫①：工作流入口（DBOS 重放的已取消任务在此即刻终止）。
    task_id_guard = str(params.get("task_id") or "")
    if task_id_guard and _step_cancelled(task_id_guard, str(home)):
        cancelled_out = _cancelled_envelope(task_id_guard)
        _step_mark_terminal(params, cancelled_out)
        return cancelled_out

    if params.get("fasta_dir") or params.get("fastq_dir"):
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
                "message": f"目录登记后无可分析样本。{reasons}",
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
    # 再查一次，已取消则不再入库/出报告，直接终态收场。
    if task_id_guard and _step_cancelled(task_id_guard, str(home)):
        cancelled_out = _cancelled_envelope(task_id_guard)
        _step_mark_terminal(params, cancelled_out)
        return cancelled_out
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
        summary = _load_summary(home, s, run_dir)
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


@DBOS.step()
def _step_mine_run(params: dict[str, Any]) -> dict[str, Any]:
    """登记外部数据（零拷贝）→ 只读挂载 → 沙箱执行脚本（L2，ADR-11）。"""
    from bacmap.agent import roledef
    from bacmap.agent.sandbox.access import (
        allowed_roots,
        build_access,
        role_allowed_roots,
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
    script = workspace / "analysis.py"
    script.write_text(params.get("script", "# no-op\n"), encoding="utf-8")

    # A：登记用户给定的数据路径（SHA256 证据链，零拷贝），随后只读挂载进沙箱。
    datasets: list[Any] = []
    input_paths = params.get("input_paths") or []
    if input_paths:
        registry = DatasetRegistry(home / "gom.sqlite")
        try:
            for path in input_paths:
                datasets.append(
                    registry.register(
                        path,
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
    return {
        "returncode": result.returncode,
        "artifacts": _mine_artifacts(workspace),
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
    workspace = home / "workspaces" / params["task_id"]
    try:
        cfg = load_llm_config(config_path(home))
    except Exception as exc:
        return {"ok": False, "reason": f"LLM 配置不可读：{type(exc).__name__}"}
    purpose = "chat" if cfg.resolve("chat") is not None else "interpretation"
    if cfg.resolve(purpose) is None:
        return {"ok": False, "reason": "未配置可用的 LLM 端点"}
    schema: dict[str, Any] = {}
    context_file = workspace / "context.json"
    if context_file.is_file():
        try:
            schema = json.loads(context_file.read_text(encoding="utf-8")).get("schema", {})
        except (OSError, ValueError):
            schema = {}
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
    record_repair(
        workspace,
        attempt=attempt,
        script=script,
        diagnosis=out.diagnosis,
        stderr=str(result.get("stderr", "")),
    )
    return {"ok": True, "script": script, "diagnosis": out.diagnosis}


@DBOS.workflow()
def mine_workflow(params: dict[str, Any]) -> dict[str, Any]:
    """沙箱运行 →（可选 LLM 修复重跑）→ 产物清单 → 挖掘门 → AWAITING_APPROVAL。

    修复次数由计划参数 ``max_repairs``（0-5，默认 0）控制；每次修复的脚本、
    诊断和错误都留痕在工作区 ``repairs/``，最终产物仍须人工签字。
    approve() 时带 signed_by 重过挖掘门（V11⑤：未签字产物不得进入报告）。
    """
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
    gate = _step_mining_gate(result["artifacts"], None)
    _step_gate_audit(params["home"], params["task_id"], gate)
    out = {
        "status": "AWAITING_APPROVAL",
        "gates": gate,
        "artifacts": result["artifacts"],
        "workspace": result["workspace"],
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
    """advstats（ADR-22）：类型化规格 → bacmap 渲染 R 脚本 → 固定镜像沙箱 → 归一。

    脚本由 bacmap 从类型化参数渲染（非 agent 编写），计划确认即授权，无挖掘门；
    spec/脚本/输出全部留 SHA-256，写入 ``research/advstats/<task_id>/``。
    """
    from bacmap.research import advstats
    from bacmap.research.advstats import AnalysisSpec

    _progress(params, "advstats_sandbox")
    home = Path(params["home"])
    task_id = str(params.get("task_id", ""))
    workspace = home / "workspaces" / task_id
    workspace.mkdir(parents=True, exist_ok=True)

    # 数据零拷贝登记（同 mine：SHA256 证据链）→ 只读挂载
    source = Path(str(params.get("data_path", "")))
    if not source.is_file():
        return {
            "status": "FAILED",
            "analysis": "advstats",
            "message": f"数据表不存在：{source}",
        }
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
    script_path = workspace / "advstats.R"
    script_path.write_text(script, encoding="utf-8")

    from bacmap.agent.sandbox import SandboxSpec

    sandbox_spec = SandboxSpec(
        image=str(params.get("image") or advstats.DEFAULT_IMAGE),
        command=["Rscript", script_path.name],
        workspace=workspace,
        readonly_mounts={str(source): dataset.mount_guest},
        allowed_readonly_roots=(source,),
    )
    try:
        result = _run_sandbox(sandbox_spec)
    except Exception as exc:  # 环境级失败带回可操作原因
        logger.exception("advstats sandbox failed to start")
        return {
            "status": "FAILED",
            "analysis": "advstats",
            "message": f"沙箱启动失败：{type(exc).__name__}: {exc}",
        }

    out_dir = home / "research" / "advstats" / task_id
    out_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(script.encode("utf-8")).hexdigest()
    (out_dir / "advstats.R").write_text(script, encoding="utf-8")
    if result.returncode != 0:
        (out_dir / "stderr.log").write_text(result.stderr, encoding="utf-8")
        return {
            "status": "FAILED",
            "analysis": "advstats",
            "message": f"统计容器退出码 {result.returncode}：{result.stderr.strip()[-500:]}",
            "script_sha256": digest,
        }
    payload_path = workspace / "result.json"
    try:
        payload = (
            json.loads(payload_path.read_text(encoding="utf-8")) if payload_path.is_file() else {}
        )
    except json.JSONDecodeError:
        payload = {}
    if not payload:
        return {
            "status": "FAILED",
            "analysis": "advstats",
            "message": "统计容器未产出 result.json（脚本/镜像版本不匹配？）",
            "script_sha256": digest,
        }
    summary = advstats.summarize(payload)
    summary["task_id"] = task_id
    summary["spec_sha256"] = hashlib.sha256(
        json.dumps(params, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    summary["script_sha256"] = digest
    summary["image"] = sandbox_spec.image
    (out_dir / "result.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    from bacmap.research.store import ResearchStore

    with ResearchStore(home) as store:
        store.ledger(
            None,
            "research.advstats",
            str(params.get("submitted_by", "research")),
            {
                "task_id": task_id,
                "method": summary["method"],
                "ok": summary["ok"],
                "script_sha256": digest,
                "result": str(out_dir / "result.json"),
            },
        )
    if not summary["ok"]:
        return {
            "status": "FAILED",
            "analysis": "advstats",
            "message": f"模型拟合失败：{summary.get('error', '')}",
            "script_sha256": digest,
            "result": str(out_dir / "result.json"),
        }
    return {
        "status": "SUCCEEDED",
        "analysis": "advstats",
        "method": summary["method"],
        "n": summary.get("n"),
        "estimates": summary.get("estimates", []),
        "diagnostics": summary.get("diagnostics", {}),
        "script_sha256": digest,
        "result": str(out_dir / "result.json"),
    }


@DBOS.step()
def _step_gaxis_action(params: dict[str, Any]) -> dict[str, Any]:
    """Run a long gaxis action only after the plan/task was approved."""
    import asyncio
    import os

    _progress(params, "gaxis_action")
    url = (os.environ.get("BACMAP_GAXIS_URL") or "").strip()
    token = (os.environ.get("BACMAP_GAXIS_TOKEN") or "").strip() or None
    if not url:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "message": "BACMAP_GAXIS_URL is not configured",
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

    action = str(params.get("gaxis_action", "ingest"))
    timeout = float(params.get("timeout_s") or 900)

    async def call() -> dict[str, Any]:
        async with GaxisClient(url, token=token, timeout_s=timeout) as client:
            if action == "reproduce":
                result = await client.reproduce_chart_code(
                    ReproduceChartCodeRequest(
                        manifest_id=str(params.get("manifest_id", "")),
                        code_path=str(params.get("code_path", "")),
                        data_path=str(params.get("data_path", "")) or None,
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
                    source=str(params.get("source", "")),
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

    try:
        return asyncio.run(call())
    except Exception as exc:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "action": action,
            "message": f"{type(exc).__name__}: {exc}",
        }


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
    if params.get("analysis") == "gaxis":
        out = _step_gaxis_action(params)
    elif params.get("analysis") == "dag":
        out = _step_run_dag(params)
    elif params.get("analysis") == "advstats":
        out = _step_research_advstats(params)
    else:
        out = _step_research_session(params)
    _step_mark_terminal(params, out)
    return out


@DBOS.step()
def _step_write_draft(params: dict[str, Any]) -> dict[str, Any]:
    """成稿（provided-draft 模式；LLM 生成走 gateway，本步可注入）。

    引用白名单只来自本地文献知识库中已人审的条目（store.knowledge），
    不接受调用方传入的 known_citations：该参数此前可由计划/任务提交者
    伪造任意 PMID/DOI 从而绕过引用门（ADR-07/V11⑥）。
    """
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
    draft_result = _step_write_draft(params)
    gate = _step_citation_gate(draft_result["draft"], draft_result["known_citations"])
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

    _progress(params, "curate_build")
    home = Path(params["home"])
    manifest = baseline.build_candidate(home, params.get("scope"))
    gate = gates.evaluate_baseline_release(manifest)
    gate_d = gate.model_dump(mode="json")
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
    out = _step_curate_build(params)
    if isinstance(out.get("gate"), dict):
        _step_gate_audit(params["home"], params["task_id"], out["gate"])
    _step_mark_terminal(params, out)
    return out


# DbosTaskEngine 延迟 re-export（task_engine 反向引用本模块的 workflow，
# 顶部互相导入会循环；底部导入时双方均已定义完毕）。
from bacmap.tasks.engine.task_engine import DbosTaskEngine  # noqa: E402,F401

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
        "message": f"updated lab result {row.id}",
    }


def _delete_lab_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.lab_results import LabResultService

    with LabResultService(home / "data" / "bacmap.sqlite") as store:
        deleted = store.delete(record.result_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": record.result_id,
        "deleted": deleted,
        "message": f"deleted lab result {record.result_id}",
    }


def _write_lab_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.lab_results import LabResultService

    payload = record.model_dump(exclude={"kind", "owner_user_id"})
    strain_id = payload.pop("strain_id")
    category = payload.pop("category")
    test_name = payload.pop("test_name")
    result_value = payload.pop("result")
    row = LabResultService(home / "data" / "bacmap.sqlite").add(
        strain_id, category, test_name, result_value, **payload
    )
    from bacmap.store.ownership import claim_owner

    claim_owner(home, "lab", row.id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": row.id,
        "message": f"recorded lab result for {strain_id}",
    }


@DBOS.step()
def _step_record(params: dict[str, Any]) -> dict[str, Any]:  # noqa: C901 — 判别联合分支集中
    """把一条记录写入对应 store；知识库导入只入暂存，审核另起一条记录任务。"""
    from bacmap.tasks.records import (
        BatchRecord,
        IsolateCreate,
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
        SpecimenMetadataDelete,
        SpecimenMetadataRecord,
        parse_record,
    )

    _progress(params, "record")
    home = Path(params["home"])
    record = parse_record(params)
    actor = str(params.get("submitted_by") or "record")

    if isinstance(record, MetadataRecord):
        return _write_metadata_record(home, record)

    if isinstance(record, SpecimenMetadataRecord):
        return _write_specimen_metadata(home, record)

    if isinstance(record, LibraryMetadataRecord):
        return _write_library_metadata(home, record)

    if isinstance(record, LabResultRecord):
        return _write_lab_record(home, record)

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

    if isinstance(record, BatchRecord):
        counts = {"metadata": 0, "specimen_metadata": 0, "library_metadata": 0, "lab_results": 0}
        for row in record.rows:
            if isinstance(row, MetadataRecord):
                _write_metadata_record(home, row)
                counts["metadata"] += 1
            elif isinstance(row, SpecimenMetadataRecord):
                _write_specimen_metadata(home, row)
                counts["specimen_metadata"] += 1
            elif isinstance(row, LibraryMetadataRecord):
                _write_library_metadata(home, row)
                counts["library_metadata"] += 1
            elif isinstance(row, LabResultRecord):
                _write_lab_record(home, row)
                counts["lab_results"] += 1
        return {
            "status": "SUCCEEDED",
            "kind": record.kind,
            **counts,
            "message": (
                f"imported {counts['metadata']} isolate metadata, "
                f"{counts['specimen_metadata']} specimen metadata, "
                f"{counts['library_metadata']} library metadata and "
                f"{counts['lab_results']} lab result row(s)"
            ),
        }

    if isinstance(record, KnowledgeImport):
        from bacmap.store.knowledge import KnowledgeStore

        payload = record.model_dump(exclude={"kind"})
        payload["kind"] = payload.pop("entry_kind", "literature")
        entry_id = KnowledgeStore(home / "data" / "knowledge.sqlite").import_candidate(
            payload, imported_by=actor, task_id=str(params.get("task_id") or "")
        )
        return {
            "status": "SUCCEEDED",
            "kind": record.kind,
            "entry_id": entry_id,
            "staged": True,
            "message": f"staged knowledge entry {entry_id} (awaiting approval)",
        }

    if isinstance(record, SpecimenAssign):
        from bacmap.workflow.samples_registry import assign_specimens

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
        return {
            "status": "SUCCEEDED",
            "kind": record.kind,
            "specimen_id": record.specimen_id,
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
    try:
        out = _step_record(params)
    except Exception as exc:  # 记录失败原因进任务消息，而不是只剩裸 workflow ERROR
        logger.exception("record step failed")
        failed = {"status": "FAILED", "message": f"{type(exc).__name__}: {exc}"}
        _step_mark_terminal(params, failed)
        return failed
    if out.get("status") != "SUCCEEDED":
        failed = {**out, "status": "FAILED"}
        _step_mark_terminal(params, failed)
        return failed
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
    )
    return {
        "base_run_id": result["base"]["run_id"],
        "base_task_id": result["base"]["task_id"],
        "run_dir": str(result["run_dir"]),
    }


@DBOS.step()
def _step_run_reanalyze(params: dict[str, Any], prepared: dict[str, Any]) -> dict[str, Any]:
    from bacmap.workflow.runner import WorkflowRunner, deploy

    started_at = datetime.now(UTC)
    home = Path(params["home"])
    run_dir = Path(prepared["run_dir"])
    steps = list(params["steps"])
    annotation = "annotation" in steps
    request = run_dir / ".bacmap_request.json"
    try:
        request.write_text(
            json.dumps(
                {"samples": list(params["samples"]), "annotation": annotation},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        logger.warning("cannot write reanalyze request manifest", exc_info=True)

    try:
        with _memory_arbiter().heavy_step():
            deployed = deploy()
            runner = WorkflowRunner(deployed_dir=deployed, timeout=params.get("timeout", 12 * 3600))
            from bacmap.tasks.reanalyze import reanalysis_targets

            targets = reanalysis_targets(run_dir, list(params["samples"]), steps)
            overrides = {"workdir": f"results/runs/{params['task_id']}"}
            cores = _snakemake_cores(deployed, params)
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
                    {"BACMAP_ANNOTATION_ENABLED": "1" if annotation else "0"},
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


@DBOS.step()
def _step_preflight_reanalyze(params: dict[str, Any]) -> dict[str, Any] | None:
    """reanalyze 资源预检（DBOS 步骤：重放结果确定性）。"""
    from bacmap.core.pipeline.resources import preflight_resources

    home = Path(str(params["home"]))
    steps = list(params.get("steps") or [])
    try:
        preflight = preflight_resources(
            home,
            list(params.get("samples") or []),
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


@DBOS.workflow()
def reanalyze_workflow(params: dict[str, Any]) -> dict[str, Any]:
    """在既有 run 上补跑指定阶段，生成新 run；base 保持不可变。"""
    home = Path(params["home"])
    samples = list(params["samples"])
    steps = list(params["steps"])

    preflight = _step_preflight_reanalyze(params)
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

    params = {
        **params,
        "base_run_id": prepared["base_run_id"],
        "base_task_id": prepared["base_task_id"],
    }
    rc = _step_run_reanalyze(params, prepared)
    params = {
        **params,
        "_run_times": {"started_at": rc.get("started_at"), "ended_at": rc.get("ended_at")},
    }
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
        summary = _load_summary(home, sample, Path(run_dir))
        object_id: str | None = None
        if summary:
            object_id = _step_ingest_gom(str(home), sample, run["run_id"], summary)
        gate_out = _step_gate(str(home), sample, "", run_dir)
        if object_id is not None:
            _step_record_gate(str(home), object_id, gate_out)
        out["gates"][sample] = gate_out
        out.setdefault("reports", {})[sample] = _step_report(sample, run_dir)
    from bacmap.store import runs as runs_store

    runs_store.mark_ingested(run["run_id"], home / "runs.sqlite")
    if any(gate["verdict"] != "pass" for gate in out["gates"].values()):
        out["status"] = "AWAITING_APPROVAL"
    _step_mark_terminal(params, out)
    return out
