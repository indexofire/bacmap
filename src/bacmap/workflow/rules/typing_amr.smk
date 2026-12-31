import os
import shlex
import sys
from pathlib import Path

# Step 5-9: MLST + AMR + 毒力 + 质粒 + 血清型 (project.md §7.1 steps 5-9)

from bacmap.core.pathogen_registry import get_workflow_tables, resolve_species  # noqa: E402

_TABLES = get_workflow_tables()

_ABRICATE_CFG = (config.get("tools") or {}).get("abricate") or {}
ABRICATE_MINID = _ABRICATE_CFG.get("minid", 80)
ABRICATE_MINCOV = _ABRICATE_CFG.get("mincov", 60)
_GMLST_SCRIPT = str(PROJECT_ROOT / "workflows/bacmap/scripts/run_gmlst_typing.py")

_AMRFINDER_ORGANISMS = _TABLES.amrfinder_organisms


def _sample_code(sample):
    """samples.tsv species 值（码/标签/显示名）→ 三字母码。"""
    return resolve_species(SAMPLES_DF.loc[sample, "species"])


def _mlst_scheme(sample):
    """用户覆盖后的 gmlst mlst 方案；未选 mlst → 空串（写 none/N/A，不猜方案）。"""
    code = _sample_code(sample)
    plan = TOOL_SELECTION.effective_gmlst(code, sample=sample)
    if "mlst" not in plan.modes:
        return ""
    return plan.schemes.get("mlst", "")


def _tgmlst_enabled(sample):
    plan = TOOL_SELECTION.effective_gmlst(_sample_code(sample), sample=sample)
    return "1" if "tgmlst" in plan.modes else "0"


def _amr_org_flag(sample):
    code = _sample_code(sample)
    if code not in _AMRFINDER_ORGANISMS:
        return ""
    return f"--organism {shlex.quote(str(_AMRFINDER_ORGANISMS[code]))}"


# AMRFinderPlus database: base directory may contain version subdirs created by
# `amrfinder_update`; pick the latest. Override with BACMAP_AMRFINDER_DB.
from bacmap.core.pipeline.resources import resolve_amrfinder_db

_AMRFINDER_DB_ENV = str(os.environ.get("BACMAP_AMRFINDER_DB") or "").strip()
_AMRFINDER_DB_RAW = (
    Path(_AMRFINDER_DB_ENV).expanduser()
    if _AMRFINDER_DB_ENV
    else (PROJECT_ROOT / "data/db/amrfinderplus")
)
_AMRFINDER_DB_BASE = (
    _AMRFINDER_DB_RAW
    if _AMRFINDER_DB_RAW.is_absolute()
    else (PROJECT_ROOT / _AMRFINDER_DB_RAW)
)
AMRFINDER_DB = str(resolve_amrfinder_db(_AMRFINDER_DB_BASE) or _AMRFINDER_DB_BASE)
_AMRFINDER_CFG = (config.get("tools") or {}).get("amrfinderplus") or {}
AMRFINDER_MINCOV = _AMRFINDER_CFG.get("min_coverage", 0.5)


rule typing_mlst:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta",
        species = str(WORKDIR) + "/{sample}/species/species_id.json",
    output:
        result = str(WORKDIR) + "/{sample}/typing/mlst.json"
    params:
        py_script = _GMLST_SCRIPT,
        python = sys.executable,
        scheme = lambda wc: _mlst_scheme(wc.sample),
        scheme_arg = lambda wc: (
            f"--scheme {shlex.quote(s)}" if (s := _mlst_scheme(wc.sample)) else ""
        ),
    threads: _thread_cap(4)
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.result:q})" && '
        "{params.python:q} {params.py_script:q} --mode mlst "
        "--output {output.result:q} --sample {wildcards.sample:q} "
        "{params.scheme_arg} --contigs {input.contigs:q}"

rule typing_tgmlst:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta",
        species = str(WORKDIR) + "/{sample}/species/species_id.json",
    output:
        result = str(WORKDIR) + "/{sample}/typing/tgmlst.json"
    params:
        py_script = _GMLST_SCRIPT,
        python = sys.executable,
        enabled = lambda wc: _tgmlst_enabled(wc.sample)
    threads: _thread_cap(4)
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.result:q})" && '
        "{params.python:q} {params.py_script:q} --mode tgmlst "
        "--output {output.result:q} --sample {wildcards.sample:q} "
        "--enabled {params.enabled:q} --threads {threads} "
        "--contigs {input.contigs:q}"

# 毒力/耐药/质粒筛查已迁移到 rules/panel_screens.smk（v1.10.72）：
# 库清单由 tool_selection.panels 决定，不再固定 vfdb/card/plasmidfinder。
# AMRFinderPlus 保留独立规则：它提供点突变判定，不属于 gspec 存在性筛查。

rule amr_amrfinderplus:
    """NCBI AMRFinderPlus: AMR genes + point mutations (curated per-family cutoffs).

    gspec also ships the AMRFinderPlus Reference Gene Catalog as `ncbi`, but that
    is presence-only (no point mutations) and uses more permissive 80/80 defaults;
    the dedicated binary is kept for mutation-aware AMR calls.
    """
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"
    output:
        result = str(WORKDIR) + "/{sample}/amr/amrfinderplus.tsv"
    params:
        db = AMRFINDER_DB,
        mincov = AMRFINDER_MINCOV,
        org_flag = lambda wc: _amr_org_flag(wc.sample),
    threads: _thread_cap(4)
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        "set -euo pipefail; "
        "if [ ! -e {params.db:q} ]; then "
        "printf 'AMRFinderPlus database not found: %s\\n' {params.db:q} >&2; "
        "printf 'Run amrfinder_update --database %s or set BACMAP_AMRFINDER_DB\\n' {params.db:q} >&2; "
        "exit 2; fi; "
        'mkdir -p "$(dirname {output.result:q})" && '
        "amrfinder -n {input.contigs:q} -d {params.db:q} {params.org_flag} "
        "--coverage_min {params.mincov:q} --threads {threads} "
        "-o {output.result:q}"
