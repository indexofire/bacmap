# 组装质量/分类验证（可选，gside validate：CheckM2 + GTDB-Tk）。
# 默认不进入 DAG；由 analyze 的 taxonomy_validation=true（或 config
# taxonomy_validation: true）触发，结果写入 summary.steps.taxonomy_validation。

import sys


def _taxonomy_thread_cap() -> int:
    try:
        configured = int(config.get("taxonomy_threads", 4))
    except (TypeError, ValueError):
        configured = 4
    return _thread_cap(max(1, configured))


rule taxonomy_validate:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta",
    output:
        result = str(WORKDIR) + "/{sample}/taxonomy/validation.json",
    params:
        py_script = str(PROJECT_ROOT / "workflows/bacmap/scripts/run_taxonomy_validation.py"),
        python = sys.executable,
        timeout = 7200,
    threads: _taxonomy_thread_cap()
    resources: mem_mb=max(_mem_mb("checkm2_mb"), _mem_mb("gtdbtk_mb"))
    shell:
        'mkdir -p "$(dirname {output.result:q})" && '
        "{params.python:q} {params.py_script:q} "
        "--contigs {input.contigs:q} --out {output.result:q} "
        "--threads {threads} --timeout {params.timeout}"
