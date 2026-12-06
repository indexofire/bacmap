# gspec 分型编排（ADR-20：外部工具；bacmap 只编排 + 适配）。
# 库清单 = registry 默认 `gspec_screens` + 用户 tool_selection.yaml 的 gspec 段；
# 运行期再由 gside verdict 选物种码过滤（低置信度/Unknown 不路由）。
# gene 库走 screen + typing；cluster 库走 screen --format json（typing 已集成）。
# 无 scheme 的库如实记 no_scheme（不猜测）。
# v1.4.41：vpara_virulence 也由本规则执行（毒力标记归一见 core gspec_typing）；
# eco_dec 仍由 dec_pathotype 规则专门处理。

import sys

from bacmap.core.pathogen_registry import resolve_species  # noqa: E402


def _sample_databases(sample):
    """samples.tsv 物种 → 用户覆盖后的库列表（gside 运行时会再按 verdict 过滤）。"""
    code = resolve_species(SAMPLES_DF.loc[sample, "species"])
    return ",".join(TOOL_SELECTION.effective_gspec_databases(code, sample=sample))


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
        selection = str(TOOL_SELECTION_PATH),
        sample = "{sample}",
    threads: _thread_cap(4)
    shell:
        "mkdir -p {params.workdir} && "
        "{params.python} {params.py_script} --contigs {input.contigs} "
        "--species {input.species} --sample {params.sample} "
        "--selection '{params.selection}' "
        "--out {output.result} --workdir {params.workdir} "
        "--databases '{params.databases}' --threads {threads}"
