import sys

import sys

# Step 1: fastp 质控 (project.md §7.1 step 1)

FASTP_Q = config["tools"]["fastp"]["qualified_quality_phred"]
FASTP_LEN = config["tools"]["fastp"]["length_required"]
FASTP_ADAPTER_FLAG = (
    "--detect_adapter_for_pe"
    if bool(config["tools"]["fastp"].get("detect_adapter_for_pe", True))
    else ""
)

# With kraken2 prefilter enabled AND its custom library installed (gating in
# Snakefile), fastp consumes the unclassified (scrubbed) reads; otherwise raw.
def _r1_in(wc):
    if _KRAKEN2_ACTIVE:
        return str(WORKDIR) + "/" + wc.sample + "/kraken2/" + wc.sample + "_unc_1.fq"
    return r1_path(wc)


def _r2_in(wc):
    if _KRAKEN2_ACTIVE:
        return str(WORKDIR) + "/" + wc.sample + "/kraken2/" + wc.sample + "_unc_2.fq"
    return r2_path(wc)


rule qc_fastp:
    input:
        r1 = _r1_in,
        r2 = _r2_in
    output:
        # v1.4.39：不再标 temp()——并发/失败重试交叉时 Snakemake 会清掉临时产物，
        # 导致 shovill "Can't read R1"（用户实测踩坑）；磁盘换可靠性。
        r1_clean = str(WORKDIR) + "/{sample}/qc/{sample}_clean_R1.fastq.gz",
        r2_clean = str(WORKDIR) + "/{sample}/qc/{sample}_clean_R2.fastq.gz",
        json = str(WORKDIR) + "/{sample}/qc/{sample}_fastp.json",
        html = str(WORKDIR) + "/{sample}/qc/{sample}_fastp.html"
    threads: _thread_cap(config["threads"])
    resources: mem_mb=_mem_mb("default_mb")
    params:
        qual = FASTP_Q,
        minlen = FASTP_LEN,
        adapter_flag = FASTP_ADAPTER_FLAG,
    shell:
        "mkdir -p $(dirname {output.json:q}) && "
        "fastp -i {input.r1:q} -I {input.r2:q} "
        "-o {output.r1_clean:q} -O {output.r2_clean:q} "
        "--qualified_quality_phred {params.qual:q} "
        "--length_required {params.minlen:q} "
        "{params.adapter_flag} "
        "--json {output.json:q} --html {output.html:q} "
        "--thread {threads}"


rule kraken2_prefilter:
    input:
        r1 = r1_path,
        r2 = r2_path
    output:
        r1_unc = str(WORKDIR) + "/{sample}/kraken2/{sample}_unc_1.fq",
        r2_unc = str(WORKDIR) + "/{sample}/kraken2/{sample}_unc_2.fq",
        report = str(WORKDIR) + "/{sample}/kraken2/kraken2_report.txt",
        bracken = str(WORKDIR) + "/{sample}/kraken2/bracken.tsv",
        result = str(WORKDIR) + "/{sample}/kraken2/kraken2_prefilter.json"
    params:
        pixi = str(__import__("pathlib").Path(sys.executable).resolve().parent),
        db = str(PROJECT_ROOT / "data/db/kraken2_custom"),
        report_py = str(PROJECT_ROOT / "workflows/bacmap/scripts/kraken2_report.py"),
        python = sys.executable,
        species = lambda wc: str(SAMPLES_DF.loc[wc.sample, "species"]),
        outdir = str(WORKDIR) + "/{sample}/kraken2"
    threads: _thread_cap(4)
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        "export PATH={params.pixi:q}:$PATH && mkdir -p {params.outdir:q} && "
        "kraken2 --paired --db {params.db:q} --threads {threads} "
        "--report {output.report:q} --output {params.outdir:q}/kraken2_out.txt "
        "--unclassified-out {params.outdir:q}/{wildcards.sample:q}_unc_#.fq "
        "{input.r1:q} {input.r2:q} && "
        "bracken -d {params.db:q} -i {output.report:q} -o {output.bracken:q} "
        "-k 35 -l S -t {threads} && "
        "{params.python:q} {params.report_py:q} --report {output.report:q} "
        "--bracken {output.bracken:q} --declared-species {params.species:q} "
        "--output {output.result:q}"
