# CheckM2 轻量质控门 + gside 物种鉴定门 → SKA2 增量 SNV 构图（ADR-20 薄适配）。
#
# - `checkm2_qc` 仅需 CheckM2（~8 GB 内存）；若本次同时开启了 `taxonomy_validation`，
#   自动复用 `taxonomy/validation.json` 内的 CheckM2 指标而不重复运行。
# - `snv_ska_build` 强制校验 CheckM2 质控门（默认完整度 ≥ 90%、污染度 ≤ 10%）与
#   gside 物种鉴定门，双门全通过才对 `contigs.fasta` 运行 `ska build`；
#   未通过门控或本机尚未安装 `checkm2`/`ska` 时写出结构化状态 JSON 并优雅跳过。

import os
import shlex
import sys

from bacmap.core.analysis.genome_qc import GenomeQcConfig  # noqa: E402
from bacmap.core.analysis.snv_gate import SnvGateConfig  # noqa: E402

_GQC_CFG = GenomeQcConfig.from_workflow_config(config)
_SNV_CFG = SnvGateConfig.from_workflow_config(config)
_SNV_ACTIVE_MODS = globals().get("ACTIVE_MODULES")
if _SNV_ACTIVE_MODS is None:
    CHECKM2_QC_ACTIVE = bool(_GQC_CFG.enabled) or bool(_SNV_CFG.enabled)
    SNV_SKA_ACTIVE = bool(_SNV_CFG.enabled)
else:
    CHECKM2_QC_ACTIVE = ("checkm2_qc" in _SNV_ACTIVE_MODS) or ("snv_ska" in _SNV_ACTIVE_MODS)
    SNV_SKA_ACTIVE = "snv_ska" in _SNV_ACTIVE_MODS


def _snv_thread_cap() -> int:
    return _thread_cap(max(1, int(_SNV_CFG.threads)))


def _checkm2_inputs(wc):
    inputs = {
        "contigs": f"{WORKDIR}/{wc.sample}/assembly/{wc.sample}.fasta",
    }
    _tax_env_on = str(os.environ.get("BACMAP_TAXONOMY_VALIDATION") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    if globals().get("TAXONOMY_VALIDATION_ACTIVE", False) and (
        _module_active("taxonomy_validate") or _tax_env_on
    ):
        inputs["validation"] = f"{WORKDIR}/{wc.sample}/taxonomy/validation.json"
    return inputs


rule checkm2_qc:
    input:
        unpack(_checkm2_inputs),
    output:
        result = str(WORKDIR) + "/{sample}/qc/checkm2.json",
    params:
        py_script = str(PROJECT_ROOT / "workflows/bacmap/scripts/run_checkm2_qc.py"),
        python = sys.executable,
        validation_arg = lambda wc, input: (
            f"--validation-json {shlex.quote(str(input.validation))}"
            if hasattr(input, "validation") and input.validation
            else ""
        ),
        green_min_comp = float(_GQC_CFG.green_min_completeness),
        green_max_cont = float(_GQC_CFG.green_max_contamination),
        yellow_min_comp = float(_GQC_CFG.yellow_min_completeness),
        yellow_max_cont = float(_GQC_CFG.yellow_max_contamination),
        timeout = 1800,
    threads: _snv_thread_cap()
    resources: mem_mb=_mem_mb("checkm2_mb")
    shell:
        'mkdir -p "$(dirname {output.result:q})" && '
        "{params.python:q} {params.py_script:q} "
        "--contigs {input.contigs:q} --out {output.result:q} "
        "{params.validation_arg} "
        "--green-min-completeness {params.green_min_comp} "
        "--green-max-contamination {params.green_max_cont} "
        "--yellow-min-completeness {params.yellow_min_comp} "
        "--yellow-max-contamination {params.yellow_max_cont} "
        "--threads {threads} --timeout {params.timeout}"


rule snv_ska_build:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta",
        species = str(WORKDIR) + "/{sample}/species/species_id.json",
        checkm2 = str(WORKDIR) + "/{sample}/qc/checkm2.json",
    output:
        status = str(WORKDIR) + "/{sample}/snv/ska_status.json",
    params:
        py_script = str(PROJECT_ROOT / "workflows/bacmap/scripts/run_ska2_build.py"),
        python = sys.executable,
        skf = str(WORKDIR) + "/{sample}/snv/{sample}.skf",
        enabled = "true" if SNV_SKA_ACTIVE else "false",
        kmer_size = int(_SNV_CFG.kmer_size),
        min_completeness = float(_SNV_CFG.checkm2_min_completeness),
        max_contamination = float(_SNV_CFG.checkm2_max_contamination),
        timeout = 600,
    threads: _snv_thread_cap()
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.status:q})" && '
        "{params.python:q} {params.py_script:q} "
        "--sample {wildcards.sample:q} "
        "--contigs {input.contigs:q} "
        "--species-json {input.species:q} "
        "--checkm2-json {input.checkm2:q} "
        "--out-status {output.status:q} "
        "--out-skf {params.skf:q} "
        "--enabled {params.enabled:q} "
        "--kmer-size {params.kmer_size} "
        "--min-completeness {params.min_completeness} "
        "--max-contamination {params.max_contamination} "
        "--threads {threads} --timeout {params.timeout}"
