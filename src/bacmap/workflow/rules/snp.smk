import sys

# SNP calling + joint variant calling + phylogenetic tree
# Per-species-group: Salmonella / E.coli+Shigella / V.parahaemolyticus
# Each group uses its own reference genome and produces independent tree

from bacmap.core.pathogen_registry import (  # noqa: E402
    get_workflow_tables,
    load_registry,
    resolve_species,
)

_PIXI = str(__import__("pathlib").Path(sys.executable).resolve().parent)
_WD = str(WORKDIR)
_REGISTRY = load_registry()

# ──────────────────────────────────────────────────────────────
# Species → reference genome mapping (E.coli + Shigella share K-12
# MG1655 — same species taxonomically; groups come from pathogens.yaml)
# ──────────────────────────────────────────────────────────────
_SPECIES_GROUPS = get_workflow_tables().snp_groups
_SNP_RECOMB_GROUPS = set(get_workflow_tables().recombination_groups)

# Derive per-group sample lists (≥2 samples required for joint calling)。
# samples.tsv 的 species 值可为码/标签/显示名（registry 归一）。
# v1.4.33：SNP 联合分析按 reads 比对参考基因组——assembly 直入样本（无 reads）
# 不参与群组（rule all 形态下避免缺输入断 DAG；引擎按样本目标本就不含群组）。
_GROUP_SAMPLES = {}
for _grp, _info in _SPECIES_GROUPS.items():
    _samps = []
    for _sample in SAMPLES:
        if _sample not in READS_SAMPLES:
            continue
        _code = resolve_species(SAMPLES_DF.loc[_sample, "species"])
        if _code not in _info["species"]:
            continue
        _spec = _REGISTRY.pathogens.get(_code or "")
        if _spec is None or not _spec.wants("snp"):
            # Registry plan.snp=false (e.g. CPE has no SNP reference) must not
            # activate a SNP cohort even when >=2 reads samples are present.
            continue
        _samps.append(_sample)
    if len(_samps) >= 2:
        _GROUP_SAMPLES[_grp] = _samps

_ACTIVE_GROUPS = list(_GROUP_SAMPLES.keys())


def _joint_bams(wc):
    """BAM inputs for an active reads-based SNP group; reject empty groups."""
    _samples = _GROUP_SAMPLES.get(wc.group, [])
    if not _samples:
        raise ValueError(
            f"SNP cohort group {wc.group!r} has no active reads samples "
            "(requires >=2 reads samples with plan.snp enabled; FASTA-only "
            "groups cannot run joint variant calling)"
        )
    return expand(_WD + "/{sample}/snp/snps.bam", sample=_samples)

# Reverse: sample_id → group (for snp_calling reference lookup)
_SAMPLE_GROUP = {}
for _grp, _samps in _GROUP_SAMPLES.items():
    for _s in _samps:
        _SAMPLE_GROUP[_s] = _grp


# ──────────────────────────────────────────────────────────────
# Per-species reference BWA index (serializes indexing across samples)
# ──────────────────────────────────────────────────────────────
rule bwa_index:
    output:
        bwt = "{ref_prefix}.bwt"
    params:
        ref = "{ref_prefix}",
        pixi = _PIXI
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'export PATH={params.pixi:q}:"$PATH" && '
        "test -f {params.ref:q} && "
        "bwa index {params.ref:q}"


# ──────────────────────────────────────────────────────────────
# Per-sample BAM: map QC'd reads to species-specific reference
# ──────────────────────────────────────────────────────────────
rule snp_calling:
    input:
        r1 = effective_r1,
        r2 = effective_r2,
        bwt = lambda wc: _SPECIES_GROUPS[_SAMPLE_GROUP[wc.sample]]["ref"] + ".bwt"
    output:
        bam = str(WORKDIR) + "/{sample}/snp/snps.bam"
    params:
        outdir = str(WORKDIR) + "/{sample}/snp",
        ref = lambda wc: _SPECIES_GROUPS[_SAMPLE_GROUP[wc.sample]]["ref"],
        pixi = _PIXI
    threads: _thread_cap(8)
    resources: mem_mb=_mem_mb("snp_mb")
    shell:
        "mkdir -p {params.outdir:q} && "
        "set -o pipefail && "
        'export PATH={params.pixi:q}:"$PATH" && '
        "bwa mem -t {threads} -Y -M {params.ref:q} {input.r1:q} {input.r2:q} | "
        "samtools sort -@ 2 -o {output.bam:q} && "
        "samtools index {output.bam:q}"


# ──────────────────────────────────────────────────────────────
# Per-group joint variant calling (bcftools mpileup + call)
# ──────────────────────────────────────────────────────────────
rule joint_variant_calling:
    input:
        bams = _joint_bams
    output:
        vcfgz = _WD + "/snp/{group}/joint.vcf.gz"
    params:
        ref = lambda wc: _SPECIES_GROUPS[wc.group]["ref"],
        samples = lambda wc: list(_GROUP_SAMPLES.get(wc.group, [])),
        group = lambda wc: wc.group
    threads: _thread_cap(8)
    resources: mem_mb=_mem_mb("snp_mb")
    run:
        from bacmap.workflow.snp_pipeline import run_joint_variant_calling

        run_joint_variant_calling(
            ref=str(params.ref),
            samples=list(params.samples),
            bams=[str(bam) for bam in input.bams],
            out_dir=_WD + "/snp/" + str(params.group),
            vcfgz=str(output.vcfgz),
            pixi_bin=_PIXI,
        )


# ──────────────────────────────────────────────────────────────
# Per-group SNP matrix → FASTA alignment
# ──────────────────────────────────────────────────────────────
rule snp_matrix:
    input:
        vcfgz = str(WORKDIR) + "/snp/{group}/joint.vcf.gz"
    output:
        fasta = str(WORKDIR) + "/snp/{group}/core_snps.fasta"
    params:
        script = str(PROJECT_ROOT / "workflows/bacmap/scripts/generate_snp_matrix.py"),
        python = sys.executable
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.fasta:q})" && '
        "{params.python:q} {params.script:q} {input.vcfgz:q} {output.fasta:q}"


# ──────────────────────────────────────────────────────────────
# Per-group phylogenetic tree (IQ-TREE GTR+UFBoot; 2-taxa fallback)
# ──────────────────────────────────────────────────────────────
rule phylo_tree:
    input:
        fasta = str(WORKDIR) + "/snp/{group}/core_snps.fasta"
    output:
        tree = str(WORKDIR) + "/snp/{group}/core.treefile",
        report = str(WORKDIR) + "/snp/{group}/core.iqtree"
    params:
        group_outdir = str(WORKDIR) + "/snp/{group}",
        pixi = _PIXI,
        prefix = "core_{group}",
        seed = int(config.get("iqtree_seed", 42)),
        python = sys.executable,
    threads: _thread_cap(config["threads"])
    resources: mem_mb=_mem_mb("iqtree_mb")
    shell:
        'export PATH={params.pixi:q}:"$PATH" && '
        "cd {params.group_outdir:q} && "
        'ALN_META=$({params.python:q} -c "'
        "import collections, pathlib, sys; "
        "seqs = []; "
        "[seqs.append([l[1:].strip().split()[0], []]) if l.startswith('>') else (seqs[-1][1].append(l.strip()) if seqs else None) for l in pathlib.Path(sys.argv[1]).read_text().splitlines()]; "
        "joined = [''.join(s[1]).upper() for s in seqs]; "
        "n_taxa = len(seqs); "
        "aln_len = max((len(s) for s in joined), default=0); "
        "n_kept = sum(min(c, 2) for c in collections.Counter(joined).values()); "
        "print(n_taxa, aln_len, n_kept)\" {input.fasta:q}) && "
        'N_TAXA=$(printf "%s" "$ALN_META" | awk \'{{print $1}}\') && '
        'ALN_LEN=$(printf "%s" "$ALN_META" | awk \'{{print $2}}\') && '
        'N_KEPT=$(printf "%s" "$ALN_META" | awk \'{{print $3}}\') && '
        'if [ "$ALN_LEN" -eq 0 ] && [ "$N_TAXA" -ge 2 ]; then '
        "{params.python:q} -c \""
        "import pathlib, sys; "
        "taxa = [l[1:].strip().split()[0] for l in pathlib.Path(sys.argv[1]).read_text().splitlines() if l.startswith('>')]; "
        "pathlib.Path(sys.argv[2]).write_text('(' + ','.join('%s:0.000000' % t for t in taxa) + ');\\n', encoding='utf-8'); "
        "pathlib.Path(sys.argv[3]).write_text('0-SNP identical alignment star tree (%d taxa, 0 variant sites)\\n' % len(taxa), encoding='utf-8')\" "
        "{input.fasta:q} {output.tree:q} {output.report:q}; "
        'elif [ "$N_TAXA" -eq 2 ]; then '
        "{params.python:q} -c \""
        "import pathlib, sys; "
        "seqs = []; "
        "[seqs.append([l[1:].strip().split()[0], []]) if l.startswith('>') else (seqs[-1][1].append(l.strip()) if seqs else None) for l in pathlib.Path(sys.argv[1]).read_text().splitlines()]; "
        "s1, s2 = (seqs[0][0], ''.join(seqs[0][1]).upper()), (seqs[1][0], ''.join(seqs[1][1]).upper()); "
        "skip = ('N', '-', '.'); "
        "pairs = [(a, b) for a, b in zip(s1[1], s2[1]) if a not in skip and b not in skip]; "
        "d = (sum(a != b for a, b in pairs) / len(pairs)) if pairs else 0.0; "
        "pathlib.Path(sys.argv[2]).write_text('(%s:%.6f,%s:%.6f);\\n' % (s1[0], d / 2.0, s2[0], d / 2.0), encoding='utf-8'); "
        "pathlib.Path(sys.argv[3]).write_text('Two-taxa pairwise tree (IQ-TREE requires >=3 taxa); p-distance=%.6f (compared=%d)\\n' % (d, len(pairs)), encoding='utf-8')\" "
        "{input.fasta:q} {output.tree:q} {output.report:q}; "
        "else "
        "BOOT_ARGS=(); "
        'if [ "$N_KEPT" -ge 4 ]; then BOOT_ARGS=(-bb 1000 -alrt 1000); fi; '
        'iqtree -s core_snps.fasta -st DNA -m GTR -seed {params.seed:q} "${{BOOT_ARGS[@]}}" '
        "-nt {threads} -pre {params.prefix:q} -redo && "
        "cp {params.prefix:q}.treefile {output.tree:q} && "
        "cp {params.prefix:q}.iqtree {output.report:q}; "
        "fi"


# ──────────────────────────────────────────────────────────────
# Per-group SNP summary JSON
# ──────────────────────────────────────────────────────────────
rule snp_summary:
    input:
        tree = str(WORKDIR) + "/snp/{group}/core.treefile",
        fasta = str(WORKDIR) + "/snp/{group}/core_snps.fasta",
        recombination = lambda wc: (
            str(WORKDIR) + f"/snp/{wc.group}/recombination.json"
            if wc.group in _SNP_RECOMB_GROUPS and _module_active("recombination")
            else []
        ),
    output:
        summary = str(WORKDIR) + "/snp/{group}/snp_summary.json"
    resources: mem_mb=_mem_mb("default_mb")
    params:
        script = str(PROJECT_ROOT / "workflows/bacmap/scripts/generate_snp_summary.py"),
        python = sys.executable,
        group = "{group}",
        organism = lambda wc: _SPECIES_GROUPS[wc.group]["organism"]
    shell:
        "{params.python:q} {params.script:q} {input.tree:q} {input.fasta:q} "
        "{output.summary:q} --group {params.group:q} "
        "--organism {params.organism:q}"
