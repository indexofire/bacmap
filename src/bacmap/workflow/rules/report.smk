# 汇总报告：聚合所有步骤结果为 JSON
#
# v1.4.24：按病原注册表**条件依赖**——只请求该物种适用的步骤产物，不适用者
#   既不进入 DAG、也不触发外部工具（血清型统一走 gspec：sen_sero/shi_sero/ecoh；
#   vpara 只属副溶血弧菌；DEC 致病型只属 ECO/SHI）。


from bacmap.core.analysis.routing import report_inputs as _routing_report_inputs  # noqa: E402
from bacmap.core.pathogen_registry import get_workflow_tables  # noqa: E402

_REPORT_RECOMB_GROUPS = set(get_workflow_tables().recombination_groups)


def _report_inputs(wc):
    """该样本适用的步骤产物（按 registry 路由；不适用者不进入 DAG）。

    assembly 直入样本（无 reads）不依赖 fastp 产物（v1.4.33）。

    The core routing dict is augmented inside the workflow with targets whose
    availability depends on the effective Plan / cohort state:
    - per-sample cgMLST profile when an effective cgmlst/wgmlst scheme exists
      (independent of ``run_cgmlst_cohort``);
    - cohort recombination JSON for active SNP groups whose registry plan has
      ``recombination: true``.
    """
    files = _routing_report_inputs(
        wc.sample,
        SAMPLES_DF.loc[wc.sample, "species"],
        str(WORKDIR),
        has_qc=wc.sample in READS_SAMPLES,
        selection=TOOL_SELECTION,
    )
    if _CGMLST_SAMPLE_SCHEME.get(wc.sample, ""):
        files["cgmlst"] = f"{WORKDIR}/{wc.sample}/typing/cgmlst.json"
    if globals().get("TAXONOMY_VALIDATION_ACTIVE", False):
        files["taxonomy_validation"] = (
            f"{WORKDIR}/{wc.sample}/taxonomy/validation.json"
        )
    if globals().get("SNV_SKA_ACTIVE", False):
        files["checkm2"] = f"{WORKDIR}/{wc.sample}/qc/checkm2.json"
        files["snv"] = f"{WORKDIR}/{wc.sample}/snv/ska_status.json"
    for _group, _members in _GROUP_SAMPLES.items():
        if wc.sample in _members and _group in _REPORT_RECOMB_GROUPS:
            files["recombination"] = f"{WORKDIR}/snp/{_group}/recombination.json"
            break
    return files


def _prelim_inputs(wc):
    """v1.10.23 流式首屏：同 _report_inputs 但**不含注释/cgMLST/重组**——
    分钟级完成，供引擎生成初步 summary/报告（web 先看到分型与 AMR 结果；
    注释/cgMLST/重组在最终 summary 阶段升级）。
    """
    files = _report_inputs(wc)
    return {
        k: v
        for k, v in files.items()
        if k
        not in {
            "annotation",
            "cgmlst",
            "recombination",
            "taxonomy_validation",
            "checkm2",
            "snv",
        }
    }


rule report_summary_prelim:
    """初步汇总（不含注释）：快步骤（物种/MLST/血清型/AMR/质粒）完成即产出。"""
    input:
        unpack(_prelim_inputs),
        database_preflight=str(WORKDIR) + "/.database_preflight.json",
    output:
        summary = str(WORKDIR) + "/{sample}/report/{sample}_summary.prelim.json"
    resources: mem_mb=_mem_mb("default_mb")
    script:
        "../scripts/collect_summary.py"


rule report_summary:
    input:
        unpack(_report_inputs),
        database_preflight=str(WORKDIR) + "/.database_preflight.json",
    output:
        summary = str(WORKDIR) + "/{sample}/report/{sample}_summary.json"
    resources: mem_mb=_mem_mb("default_mb")
    script:
        "../scripts/collect_summary.py"
