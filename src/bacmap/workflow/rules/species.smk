# 物种鉴定：整体由 gside 承担（ADR-20）。
# `species_identify` 经薄适配器（workflow/scripts/gside_species.py）调用
# `gside scan`，由 config `species_mode` 选择鉴定档位
# （marker/ani/mash/sourmash/gtdbtk/all 规范模式名）。
# gside `all` 模式内部已完成多法仲裁并自动纳入 GTDB-Tk 档（就绪后），
# 故此处不再保留 species_ani/species_sourmash 等分档占位规则。
# 可选 `taxonomy_validate` 经 gside validate 跑 CheckM2 + GTDB-Tk。

import os
import shlex
import sys
from pathlib import Path

def _flag_env(name: str, default: object = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}

# 引擎按任务参数注入环境覆盖（布尔值避免 Snakemake --config 全为字符串）；
# 直接 snakemake 运行时可经 config.yaml/config.local.yaml 的布尔字段控制。
SPECIES_ESCALATION_ACTIVE = _flag_env(
    "BACMAP_SPECIES_ESCALATION", config.get("species_escalation", False)
)
TAXONOMY_VALIDATION_ACTIVE = _flag_env(
    "BACMAP_TAXONOMY_VALIDATION", config.get("taxonomy_validation", False)
)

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

# bacmap requires the GTDB→NCBI translation metadata whenever the configured
# species ladder can invoke gtdbtk/all (full NCBI lineage + ncbi_species);
# gside also converts GTDB-native species to the NCBI baseline by default.
_SPECIES_ORDER = ("marker", "ani", "mash", "sourmash", "gtdbtk", "all")


def _species_ladder() -> list[str]:
    start = str(config.get("species_mode", "marker"))
    if not SPECIES_ESCALATION_ACTIVE:
        return [start]
    max_mode = str(config.get("species_mode_max", "all"))
    i, j = _SPECIES_ORDER.index(start), _SPECIES_ORDER.index(max_mode)
    return list(_SPECIES_ORDER[i : max(i, j) + 1])


if any(mode in {"gtdbtk", "all"} for mode in _species_ladder()) and not _NCBI_METADATA:
    raise ValueError(
        "species_ncbi_metadata is required when species_mode or escalation involves"
        " gtdbtk/all; place GTDB metadata at refs/gside/bac120_metadata.tsv.gz or set"
        " BACMAP_GTDBTK_NCBI_METADATA (the workflow must pass --gtdbtk-ncbi-metadata"
        " for full NCBI lineage/translation)"
    )

def _species_thread_cap() -> int:
    try:
        configured = int(config.get("species_threads", 4))
    except (TypeError, ValueError):
        configured = 4
    return _thread_cap(max(1, configured))


rule species_identify:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"
    output:
        result = str(WORKDIR) + "/{sample}/species/species_id.json"
    params:
        py_script = str(PROJECT_ROOT / "workflows/bacmap/scripts/gside_species.py"),
        python = sys.executable,
        mode = config["species_mode"],
        escalation = "--escalation" if SPECIES_ESCALATION_ACTIVE else "",
        mode_max = config.get("species_mode_max", "all"),
        db = (
            "--db " + shlex.quote(str(config["species_db"]))
            if config.get("species_db")
            else ""
        ),
        ncbi = _NCBI_ARG,
        timeout = 3600
    threads: _species_thread_cap()
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.result:q})" && '
        "{params.python:q} {params.py_script:q} "
        "--contigs {input.contigs:q} --out {output.result:q} --mode {params.mode:q} "
        "--mode-max {params.mode_max:q} {params.escalation} {params.db} {params.ncbi} "
        "--threads {threads} --timeout {params.timeout}"
