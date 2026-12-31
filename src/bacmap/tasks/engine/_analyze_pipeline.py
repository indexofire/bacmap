"""DBOS analyze 工作流的管线解析、队列目标构建与 CheckM2 预检助手。"""

from __future__ import annotations

import contextlib
import csv
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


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
    samples = params.get("samples") or []
    if not samples:
        return []
    cfg = _deployed_config(deployed)
    tsv = Path(deployed) / "config" / "samples.tsv"
    species: dict[str, str] = {}
    reads: dict[str, bool] = {}
    if tsv.is_file():
        with tsv.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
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


def _run_checkm2_pre_gate_impl(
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
    checkm2_ready_fn: Callable[[], bool],
    run_targets_fn: Callable[..., Any],
    progress_fn: Callable[..., None],
    task_cancelled_fn: Callable[[str, str], bool],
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
        or not checkm2_ready_fn()
    ):
        return None, all_samples, []

    from bacmap.core.analysis.genome_qc import evaluate_genome_qc

    progress_fn(params, "checkm2_qc")
    qc_targets = [str(run_dir / s / "qc" / "checkm2.json") for s in all_samples]
    qc_res = run_targets_fn(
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
    if (task_id and task_cancelled_fn(task_id, str(home))) or qc_res.returncode != 0:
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
        asm_res = run_targets_fn(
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
        if task_id and task_cancelled_fn(task_id, str(home)):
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
