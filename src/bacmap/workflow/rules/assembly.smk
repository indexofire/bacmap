# Step 2: 组装 (project.md §7.1 step 2)
# v1.4.33 双入口：reads 样本 fastp→shovill 组装；assembly 直入样本（已组装
# FASTA）经 contigs_finalize 直接汇入同一 contigs 通道，下游规则无差别消费。

_SHOVILL_CFG = (config.get("tools") or {}).get("shovill") or {}
SHOVILL_MINLEN = _SHOVILL_CFG.get("minlen", 500)
SHOVILL_RAM = _SHOVILL_CFG.get("ram", 8)
SHOVILL_DEPTH = _SHOVILL_CFG.get("depth", 100)


def _effective_shovill_ram() -> int:
    """Align shovill --ram with the host-budget-clipped rule mem_mb."""
    try:
        configured = max(1, int(float(SHOVILL_RAM)))
    except (TypeError, ValueError):
        configured = 8
    budget_gb = max(1, _mem_mb("shovill_mb") // 1024)
    return max(1, min(configured, budget_gb))


def _contigs_src(wc):
    """contigs 的上游：按输入形态路由到对应组装器。

    - assembly 直入样本 → 用户 FASTA
    - 纯长读（longread 列，无 R1/R2）→ flye（ONT/PacBio 平台探测）
    - 混合（R1/R2 + longread）→ unicycler
    - 纯短读（R1/R2，无 longread）→ shovill
    """
    if wc.sample in FASTA_SAMPLES:
        return assembly_path(wc)
    if _col(wc.sample, "platform").strip().lower() == "trycycler":
        return str(WORKDIR) + "/" + wc.sample + "/assembly/trycycler/contigs.fa"
    if wc.sample in LONG_ONLY_SAMPLES:
        return str(WORKDIR) + "/" + wc.sample + "/assembly/flye/contigs.fa"
    if wc.sample in HYBRID_SAMPLES:
        return str(WORKDIR) + "/" + wc.sample + "/assembly/unicycler/contigs.fa"
    return str(WORKDIR) + "/" + wc.sample + "/assembly/shovill/contigs.fa"


rule assembly_shovill:
    input:
        r1 = effective_r1,
        r2 = effective_r2
    output:
        contigs = str(WORKDIR) + "/{sample}/assembly/shovill/contigs.fa"
    threads: _thread_cap(config["threads"])
    resources: mem_mb=_mem_mb("shovill_mb")
    params:
        outdir = str(WORKDIR) + "/{sample}/assembly/shovill",
        minlen = SHOVILL_MINLEN,
        ram = _effective_shovill_ram(),
        depth = SHOVILL_DEPTH
    shell:
        "mkdir -p {params.outdir:q} && "
        "shovill --R1 {input.r1:q} --R2 {input.r2:q} "
        "--outdir {params.outdir:q} --force "
        "--minlen {params.minlen:q} --ram {params.ram:q} --depth {params.depth:q} "
        "--cpus {threads}"


rule contigs_finalize:
    """统一 contigs 通道：shovill 产物或提供的 FASTA 落位 assembly/{sample}.fasta。"""
    input:
        src = _contigs_src
    output:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.contigs:q})" && '
        "rm -f {output.contigs:q} && "
        "cp {input.src:q} {output.contigs:q} && "
        "chmod u+w {output.contigs:q}"


rule assembly_stats:
    input:
        contigs = str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"
    output:
        stats = str(WORKDIR) + "/{sample}/assembly/assembly_stats.tsv"
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        "seqkit stats -a -T {input.contigs:q} > {output.stats:q}"
