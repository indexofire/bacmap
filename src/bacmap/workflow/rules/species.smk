# 物种鉴定：整体由 gside 承担（ADR-20）。
# `species_identify` 经薄适配器（workflow/scripts/gside_species.py）调用
# `gside species`，由 config `species_mode` 选择鉴定档位
# （simple→marker / panel / skani_gtdb→panel / mash_refseq / sourmash / all / standard→all）。
# gside `all` 模式内部已完成多法仲裁并自动纳入 GTDB-Tk 档（就绪后），
# 故此处不再保留 species_ani / species_sourmash 等分档占位规则。

import os
import shlex
import sys
from pathlib import Path

def _resolve_ncbi_metadata() -> str:
    configured = (
        os.environ.get("BACMAP_GTDBTK_NCBI_METADATA")
        or str(config.get("species_ncbi_metadata") or "")
    ).strip()
    refs = Path(os.environ.get("BACMAP_REFS_DIR", str(PROJECT_ROOT / "refs")))
    candidates = [configured] if configured else []
    candidates += [
        str(refs / "gside" / "bac120_metadata.tsv.gz"),
        str(PROJECT_ROOT / "bac120_metadata.tsv.gz"),
    ]
    for value in candidates:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        if path.is_file():
            return str(path)
    return ""


_NCBI_METADATA = _resolve_ncbi_metadata()
_NCBI_ARG = (
    "--gtdbtk-ncbi-metadata " + shlex.quote(_NCBI_METADATA)
    if _NCBI_METADATA
    else ""
)

rule species_identify:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"
    output:
        result = str(WORKDIR) + "/{sample}/species/species_id.json"
    params:
        py_script = str(PROJECT_ROOT / "workflows/bacmap/scripts/gside_species.py"),
        python = sys.executable,
        mode = config["species_mode"],
        escalation = "--escalation" if config.get("species_escalation", False) else "",
        mode_max = config.get("species_mode_max", "all"),
        db = (
            "--db " + shlex.quote(str(config["species_db"]))
            if config.get("species_db")
            else ""
        ),
        ncbi = _NCBI_ARG
    threads: _thread_cap(4)
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        "mkdir -p $(dirname {output.result:q}) && "
        "{params.python:q} {params.py_script:q} "
        "--contigs {input.contigs:q} --out {output.result:q} --mode {params.mode:q} "
        "--mode-max {params.mode_max:q} {params.escalation} {params.db} {params.ncbi}"
