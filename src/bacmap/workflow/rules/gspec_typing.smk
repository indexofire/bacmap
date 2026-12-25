# gspec 分型编排（ADR-20：外部工具；bacmap 只编排 + 适配）。
# 库清单 = registry 默认 `gspec_screens` + 用户 tool_selection.yaml 的 gspec 段；
# 运行期再由 gside verdict 选物种码过滤（低置信度/Unknown 不路由）。
# gene 库走 screen + typing；cluster 库走 screen --format json（typing 已集成）。
# 无 scheme 的库如实记 no_scheme（不猜测）。
# v1.4.41：vpara_virulence 也由本规则执行（毒力标记归一见 core gspec_typing）；
# eco_dec 仍由 dec_pathotype 规则专门处理。

import shlex
import sys

from bacmap.core.analysis.database_panels import PANEL_DATABASES  # noqa: E402
from bacmap.core.pathogen_registry import resolve_species  # noqa: E402


def _sample_code(sample):
    return resolve_species(SAMPLES_DF.loc[sample, "species"]) or ""


def _sample_databases(sample):
    """samples.tsv 物种 → 用户覆盖后的**物种特异库**列表。

    通用毒力/耐药/质粒面板由 panel_screens.smk 单独执行（v1.10.72）；
    这里排除面板库，避免同一库跑两遍。物种决定与 DAG 路由/预检一致。
    """
    code = _sample_code(sample)
    databases = TOOL_SELECTION.effective_gspec_databases(code, sample=sample)
    typing = [db for db in databases if db not in PANEL_DATABASES]
    return ",".join(typing)


rule gspec_typing:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta",
        species = str(WORKDIR) + "/{sample}/species/species_id.json",
    output:
        result = str(WORKDIR) + "/{sample}/gspec/typing.json"
    params:
        py_script = str(PROJECT_ROOT / "workflows/bacmap/scripts/run_gspec_typing.py"),
        python = sys.executable,
        workdir = str(WORKDIR) + "/{sample}/gspec",
        databases = lambda wc: _sample_databases(wc.sample),
        databases_arg = lambda wc: (
            f"--databases {shlex.quote(d)}" if (d := _sample_databases(wc.sample)) else ""
        ),
        selection = str(TOOL_SELECTION_PATH),
        sample = lambda wc: str(wc.sample),
        declared_species = lambda wc: _sample_code(wc.sample),
        declared_species_arg = lambda wc: (
            f"--declared-species {shlex.quote(c)}" if (c := _sample_code(wc.sample)) else ""
        ),
    threads: _thread_cap(4)
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        "mkdir -p {params.workdir:q} && "
        "{params.python:q} {params.py_script:q} --contigs {input.contigs:q} "
        "--species {input.species:q} --sample {params.sample:q} "
        "--selection {params.selection:q} "
        "{params.declared_species_arg} "
        "--out {output.result:q} --workdir {params.workdir:q} "
        "{params.databases_arg} --threads {threads}"
