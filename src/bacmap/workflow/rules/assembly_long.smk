# Step 2L: 长读/混合组装（PLAN #4，0.1.5）
#
# 三种路径，按 samples.tsv 列自动路由：
#   - longread 列有值、无 R1/R2 → flye（长读单独组装）
#   - R1/R2 + longread 都有值  → unicycler（混合组装：短读骨架 + 长读补洞）
#   - 用户显式指定 trycycler    → trycycler（多组装器一致性合并，高级路径）
#
# samples.tsv 新增列：
#   longread  = 长读 FASTQ 路径（.fastq.gz / .fastq / .fq.gz）
#   platform  = 可选（ont | pacbio_hifi），缺省由 core/fastq_probe 自动探测
#
# v1.4.42 与 shovill 路径的衔接：flye/unicycler 产物落位
# assembly/flye/contigs.fa 或 assembly/unicycler/contigs.fa，
# 经 contigs_finalize 统一为 assembly/{sample}.fasta（下游无差别消费，文件名=菌株名）。

import shlex

_FLYE_CFG = (config.get("tools") or {}).get("flye") or {}
# 默认省略 --min-overlap，由 Flye 按读长分布自动选择 [auto]（推荐）；
# 仅在用户显式设置正整数 min_overlap（或兼容旧 config.local.yaml 中的 minlen）时传入。
_FLYE_MIN_OVERLAP_RAW = _FLYE_CFG.get("min_overlap")
if _FLYE_MIN_OVERLAP_RAW is None and _FLYE_CFG.get("minlen") not in (None, "", 0):
    _FLYE_MIN_OVERLAP_RAW = _FLYE_CFG.get("minlen")
FLYE_MIN_OVERLAP_ARG = (
    f"--min-overlap {int(_FLYE_MIN_OVERLAP_RAW)}"
    if _FLYE_MIN_OVERLAP_RAW not in (None, "", 0) and int(_FLYE_MIN_OVERLAP_RAW) > 0
    else ""
)
# genome_size 可选：flye 2.9+ 自动估计；仅在用户显式配置时传入
FLYE_GENOMESIZE = str(_FLYE_CFG.get("genome_size", "") or "").strip()
FLYE_GENOME_SIZE_ARG = (
    f"--genome-size {shlex.quote(FLYE_GENOMESIZE)}" if FLYE_GENOMESIZE else ""
)
_FLYE_ITER_RAW = _FLYE_CFG.get("iterations")
FLYE_ITERATIONS_ARG = (
    f"--iterations {int(_FLYE_ITER_RAW)}"
    if _FLYE_ITER_RAW not in (None, "")
    else ""
)
FLYE_META_ARG = "--meta" if bool(_FLYE_CFG.get("meta", False)) else ""
_FLYE_EXTRA_PARTS = [
    arg
    for arg in (
        FLYE_MIN_OVERLAP_ARG,
        FLYE_GENOME_SIZE_ARG,
        FLYE_ITERATIONS_ARG,
        FLYE_META_ARG,
    )
    if arg
]
FLYE_EXTRA_ARGS = (" " + " ".join(_FLYE_EXTRA_PARTS)) if _FLYE_EXTRA_PARTS else ""
_UNICYCLER_CFG = (config.get("tools") or {}).get("unicycler") or {}
UNICYCLER_MODE = str(_UNICYCLER_CFG.get("mode", "normal") or "normal").strip()
_TRYCYCLER_CFG = (config.get("tools") or {}).get("trycycler") or {}
TRYCYCLER_MIN_IDENTITY = _TRYCYCLER_CFG.get("min_identity", 98.0)

# 样本分类（在 Snakefile 顶部由 SAMPLES_DF 定义）
# LONGREAD_SAMPLES: 有 longread 列且非空
# HYBRID_SAMPLES: 同时有 R1/R2 和 longread


def _longread_path(wc):
    return str(PROJECT_ROOT / SAMPLES_DF.loc[wc.sample, "longread"])


def _detect_platform(sample):
    """探测或读取样本的测序平台（ont | pacbio_hifi）。"""
    declared = _col(sample, "platform").strip().lower()
    if declared in ("ont", "nanopore"):
        return "ont"
    if declared in ("pacbio", "pacbio_hifi", "hifi"):
        return "pacbio_hifi"
    # 自动探测（读长启发式）
    from bacmap.core.fastq_probe import classify, probe_file

    lr = SAMPLES_DF.loc[sample, "longread"]
    path = Path(PROJECT_ROOT / lr) if not Path(lr).is_absolute() else Path(lr)
    try:
        result = classify(probe_file(path, sample_reads=500))
        if result == "nanopore":
            return "ont"
        if result == "pacbio_hifi":
            return "pacbio_hifi"
    except (OSError, ValueError):
        pass
    return "ont"  # 缺省按 ONT 处理（更常见的长读场景）


rule assembly_flye:
    """长读单独组装（ONT R10.4+ SUP → --nano-hq；纠错 → --nano-corr；旧 R9.4 → --nano-raw；
    PacBio HiFi → --pacbio-hifi；--min-overlap 缺省由 Flye 自动选择 [auto]）。"""
    input:
        reads = lambda wc: _longread_path(wc)
    output:
        contigs = str(WORKDIR) + "/{sample}/assembly/flye/contigs.fa"
    threads: _thread_cap(config["threads"])
    resources: mem_mb=_mem_mb("flye_mb")
    params:
        outdir = str(WORKDIR) + "/{sample}/assembly/flye",
        platform_flag = lambda wc: _flye_platform_flag(wc.sample),
        # 可选附加参数（--min-overlap / --genome-size / --iterations / --meta）
        extra_args = FLYE_EXTRA_ARGS,
    shell:
        "rm -rf {params.outdir:q} && mkdir -p {params.outdir:q} && "
        "flye {params.platform_flag} {input.reads:q} "
        "--out-dir {params.outdir:q} --threads {threads}{params.extra_args} && "
        "cp {params.outdir:q}/assembly.fasta {output.contigs:q}"


def _flye_platform_flag(sample: str) -> str:
    """按平台/配置返回 flye 读类型标志。

    - ont：默认 ``--nano-hq``（R10.4.1 SUP，Q20+）；旧 R9.4 可配 ``--nano-raw``
    - pacbio_hifi：``--pacbio-hifi``
    """
    platform = _detect_platform(sample)
    if platform == "pacbio_hifi":
        return "--pacbio-hifi"
    # ONT：读配置的 quality mode（默认 hq = R10.4+ SUP）
    flye_cfg = (config.get("tools") or {}).get("flye") or {}
    ont_mode = str(flye_cfg.get("ont_mode", "hq") or "hq").strip()
    return f"--nano-{ont_mode}"


rule assembly_unicycler:
    """混合组装：短读（SPAdes 骨架）+ 长读（补洞/桥接），输出完整基因组。"""
    input:
        r1 = effective_r1,
        r2 = effective_r2,
        long = lambda wc: _longread_path(wc)
    output:
        contigs = str(WORKDIR) + "/{sample}/assembly/unicycler/contigs.fa"
    threads: _thread_cap(config["threads"])
    resources: mem_mb=_mem_mb("unicycler_mb")
    params:
        outdir = str(WORKDIR) + "/{sample}/assembly/unicycler",
        mode = UNICYCLER_MODE,
    shell:
        "rm -rf {params.outdir:q} && mkdir -p {params.outdir:q} && "
        "unicycler -1 {input.r1:q} -2 {input.r2:q} -l {input.long:q} "
        "-o {params.outdir:q} -t {threads} --mode {params.mode:q} && "
        "cp {params.outdir:q}/assembly.fasta {output.contigs:q}"


rule assembly_trycycler:
    """多组装器一致性合并（高级路径）：以 flye + unicycler 组装结果为输入。

    需要混合样本（R1/R2 + longread）或预先存在的多个组装结果。用户在
    samples.tsv 的 platform 列显式写 "trycycler" 触发此路径。

    注意：Trycycler 的 reconcile 步骤在真实数据上可能需要人工干预（删除/
    修复异常 contig）。本规则按官方 Quick-start 顺序自动执行；若 reconcile
    失败，请检查 clusters/cluster_* 并人工处理后重跑。trycycler 未随默认
    pixi 环境安装（其 conda 包要求 Python <3.11），需另行提供可执行文件。
    """
    input:
        contigs_list = lambda wc: _trycycler_inputs(wc),
        reads = lambda wc: _longread_path(wc),
    output:
        contigs = str(WORKDIR) + "/{sample}/assembly/trycycler/contigs.fa"
    threads: _thread_cap(config["threads"])
    resources: mem_mb=_mem_mb("trycycler_mb")
    params:
        outdir = str(WORKDIR) + "/{sample}/assembly/trycycler",
        min_identity = TRYCYCLER_MIN_IDENTITY,
    shell:
        "set -euo pipefail; "
        "shopt -s nullglob; "
        "rm -rf {params.outdir:q}/clusters; "
        "mkdir -p {params.outdir:q}/clusters; "
        "trycycler cluster --assemblies {input.contigs_list:q} --reads {input.reads:q} "
        "--out_dir {params.outdir:q}/clusters --threads {threads}; "
        "clusters=({params.outdir:q}/clusters/cluster_*); "
        "(( ${{#clusters[@]}} > 0 )); "
        "for c in \"${{clusters[@]}}\"; do "
        "trycycler reconcile --reads {input.reads:q} --cluster_dir \"$c\" "
        "--min_identity {params.min_identity:q} --threads {threads}; "
        "trycycler msa --cluster_dir \"$c\" --threads {threads}; "
        "done; "
        "trycycler partition --reads {input.reads:q} "
        "--cluster_dirs \"${{clusters[@]}}\" --threads {threads}; "
        "for c in \"${{clusters[@]}}\"; do "
        "trycycler consensus --cluster_dir \"$c\" --threads {threads}; "
        "done; "
        "consensuses=({params.outdir:q}/clusters/cluster_*/7_final_consensus.fasta); "
        "(( ${{#consensuses[@]}} > 0 )); "
        "cat \"${{consensuses[@]}}\" > {output.contigs:q}"


def _trycycler_inputs(wc):
    """收集 trycycler 的输入组装结果（flye + unicycler，至少两个）。

    Trycycler 需要同一基因组的多个独立组装。bacmap 用长读 flye 与混合
    unicycler 两个结果作为输入；纯长读样本没有第二个组装器，需先人工提供
    多个组装结果（本函数会给出明确错误）。
    """
    if wc.sample not in HYBRID_SAMPLES:
        raise ValueError(
            "trycycler requires multiple assemblies: use a hybrid sample "
            "(R1/R2 + longread) or pre-populate assembly/flye + assembly/unicycler "
            f"for sample {wc.sample!r}"
        )
    return [
        str(WORKDIR / wc.sample / "assembly" / assembler / "contigs.fa")
        for assembler in ("flye", "unicycler")
    ]
