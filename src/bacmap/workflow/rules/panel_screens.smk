# 通用筛查面板（v1.10.72）：毒力 / 耐药 / 质粒库由 tool_selection.panels 选择。
#
# ADR-20：仍由 gspec screen 执行；bacmap 只负责按选择生成目标与归一结果。
# 与物种特异库（gspec_typing.smk）分开：这里写 gspec/panels/<db>.json，
# 避免同一次运行对同一库执行两遍。

from bacmap.core.analysis.database_panels import PANEL_DATABASES  # noqa: E402

_PANEL_DB_PATTERN = "|".join(PANEL_DATABASES)

rule gspec_screen_panel:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta",
    output:
        result = str(WORKDIR) + "/{sample}/gspec/panels/{db}.json",
    wildcard_constraints:
        db=_PANEL_DB_PATTERN,
    params:
        minid = ABRICATE_MINID,
        mincov = ABRICATE_MINCOV,
    threads: _thread_cap(2)
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.result:q})" && '
        "gspec screen {input.contigs:q} --db {wildcards.db:q} "
        "--minid {params.minid:q} --mincov {params.mincov:q} "
        "-f json -o {output.result:q}"
