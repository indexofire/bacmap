"""DBOS 分析结果、cgMLST 谱与队列汇总入库 GOM / 索引助手。"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)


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


def _ingest_gom_impl(home_s: str, sample: str, run_id: str, summary: dict[str, Any]) -> str:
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


def _ingest_cgmlst_profiles_impl(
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


def _ingest_cohorts_impl(home_s: str, run_id: str, run_dir_s: str | None = None) -> int:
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
