# ruff: noqa: E501
"""Typed pydantic input models for the 26 registered tools (ADR-04).

Every model is strict about unknown fields (``extra="forbid"``); JSON Schema for
MCP and the built-in chat tool surface is generated from these classes.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_HISTOGRAM_BINS = 1000


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class BioSeqStatsInput(ToolInput):
    file: str = Field(description="Absolute or relative path to the sequence file.")
    format: Literal["fasta", "fastq", "genbank", "auto"] | None = Field(
        default=None, description="File format. 'auto' detects from extension (default)."
    )
    histogram_bins: int | None = Field(
        default=None,
        ge=1,
        le=MAX_HISTOGRAM_BINS,
        description="Number of bins for length/quality histograms (1..1000).",
    )


class BioSeqOpsInput(ToolInput):
    operation: Literal[
        "reverse_complement",
        "translate",
        "gc_content",
        "gc_skew",
        "motif_search",
        "find_orfs",
        "restriction_sites",
        "kmer_count",
    ] = Field(description="Operation to perform.")
    sequence: str | None = Field(default=None, description="Raw sequence (DNA or RNA).")
    file: str | None = Field(
        default=None, description="Read sequences from this file instead of 'sequence'."
    )
    record_id: str | None = Field(
        default=None, description="Record ID to select when reading from 'file'."
    )
    motif: str | None = Field(default=None, description="IUPAC motif pattern for 'motif_search'.")
    frame: int | None = Field(
        default=None, ge=0, le=2, description="Reading frame for 'translate'."
    )
    window: int | None = Field(
        default=None, ge=1, description="Window size in bp for 'gc_skew'."
    )
    min_orf_len: int | None = Field(
        default=None, ge=1, description="Minimum ORF length in codons for 'find_orfs'."
    )
    k: int | None = Field(default=None, ge=1, description="k for 'kmer_count'.")
    top: int | None = Field(
        default=None, ge=1, description="Return top-N results for 'kmer_count'."
    )
    output_file: str | None = Field(
        default=None, description="Optional file path for full k-mer output."
    )


class BioFastqQcInput(ToolInput):
    files: list[str] = Field(description="One or more FASTQ file paths.")
    sample_reads: int | None = Field(
        default=None, ge=0, description="Subsample to at most N reads per file (0 = all)."
    )
    adapter_file: str | None = Field(
        default=None, description="Optional FASTA of adapter sequences."
    )
    report_file: str | None = Field(
        default=None, description="Optional markdown report output path."
    )


class BioSeqConvertInput(ToolInput):
    input_file: str = Field(description="Input sequence file.")
    output_file: str = Field(description="Output file path.")
    output_format: Literal[
        "fasta",
        "fastq",
        "genbank",
        "embl",
        "nexus",
        "phylip",
        "stockholm",
        "clustal",
    ] = Field(description="Target format.")


class BioBlastInput(ToolInput):
    mode: Literal["remote", "local"] = Field(
        description="'local' runs blast+ CLI; 'remote' is disabled (ADR-16)."
    )
    query: str = Field(description="Raw sequence, or path to a FASTA file if query_is_file=true.")
    query_is_file: bool | None = Field(default=None)
    program: Literal["blastn", "blastp", "blastx", "tblastn", "tblastx"] | None = Field(
        default=None
    )
    database: str | None = Field(
        default=None, description="Subject FASTA file path for local mode."
    )
    expect: float | None = Field(default=None, ge=0)
    max_hits: int | None = Field(default=None, ge=1)
    output_file: str | None = Field(default=None, description="Optional tabular BLAST output path.")


class BioAlignInput(ToolInput):
    aligner: Literal["bwa-mem", "minimap2", "star"] = Field(description="Which aligner to use.")
    reference: str = Field(description="Reference genome FASTA path.")
    reads: list[str] = Field(description="Read files: 1 for single-end, 2 for paired-end.")
    output_bam: str = Field(description="Output BAM path.")
    preset: str | None = Field(default=None, description="minimap2 preset.")
    read_type: Literal["short", "long"] | None = Field(default=None)
    extra_args: str | None = Field(
        default=None, description="Extra CLI args passed to the aligner."
    )


class BioSamtoolsInput(ToolInput):
    operation: Literal[
        "sort",
        "index",
        "view",
        "depth",
        "flagstat",
        "mpileup",
        "faidx",
        "idxstats",
        "fasta_index",
    ] = Field(description="samtools subcommand to run.")
    input: str = Field(description="Primary input file (BAM/SAM/FASTA).")
    output: str | None = Field(default=None, description="Output file path.")
    reference: str | None = Field(
        default=None, description="Reference FASTA path (required for 'mpileup')."
    )
    region: str | None = Field(default=None, description="Genomic region for view.")
    flags: str | None = Field(default=None, description="samtools view flags.")
    extra_args: str | None = Field(default=None, description="Extra args passed to samtools.")


class BioVariantInput(ToolInput):
    operation: Literal["mpileup_call", "filter", "query", "annotate", "consensus"] = Field(
        description="Variant operation to perform."
    )
    input: str = Field(description="Input file (BAM or VCF).")
    output: str | None = Field(default=None, description="Output file path.")
    reference: str | None = Field(default=None, description="Reference FASTA.")
    query: str | None = Field(default=None, description="bcftools query format.")
    filter_expr: str | None = Field(default=None, description="bcftools filter expression.")
    extra_args: str | None = Field(default=None, description="Extra args passed to bcftools.")


class BioAnalyzePathogenInput(ToolInput):
    sample_id: str = Field(description="Sample ID from samples.tsv.")
    cores: int | None = Field(default=None, ge=1, description="CPU cores (default 8).")


class BioGetResultInput(ToolInput):
    sample_id: str = Field(description="Sample ID.")


class BioVerifyResultInput(ToolInput):
    sample_id: str = Field(description="Sample ID.")
    interpretation_text: str | None = Field(
        default=None, description="Optional interpretation text for NLI reflection."
    )


class BioGenerateReportInput(ToolInput):
    sample_id: str = Field(description="Sample ID.")


class BioListSamplesInput(ToolInput):
    pass


class BioGeneScanInput(ToolInput):
    contigs_path: str = Field(description="Path to assembled contigs FASTA.")
    database: str = Field(description="Database name or comma-separated list (card, vfdb, ...).")
    min_identity: float | None = Field(default=None, ge=0, le=100)
    min_coverage: float | None = Field(default=None, ge=0, le=100)


class BioSnpTreeInput(ToolInput):
    pass


class BioCgmlstInput(ToolInput):
    sample_id: str = Field(description="Sample ID whose cgMLST profile is traced.")


class BioSearchSamplesInput(ToolInput):
    query: str | None = Field(default=None, description="Free-text FTS query.")
    serotype: str | None = Field(default=None, description="Exact serotype filter.")
    mlst_st: str | None = Field(default=None, description="MLST ST filter.")
    amr_gene: str | None = Field(default=None, description="AMR gene filter.")
    organism: str | None = Field(default=None, description="Organism substring filter.")
    limit: int = Field(default=50, ge=0, description="Max results (default 50).")


class BioDescribeSchemaInput(ToolInput):
    pass


class BioReviewFlagsInput(ToolInput):
    limit: int | None = Field(default=None, ge=0, description="Max events to return.")


class BioInspectDatasetInput(ToolInput):
    dataset_id: str | None = Field(default=None)
    verify: bool = False


class BioListReferenceGenomesInput(ToolInput):
    group: str | None = Field(default=None, description="Optional cohort group filter.")


class BioDiagnoseInput(ToolInput):
    log_path: str | None = Field(
        default=None, description="Snakemake log path inside the workflow log directory."
    )
    stderr_text: str | None = Field(default=None, description="Raw stderr text to diagnose.")


class BioQueryMetadataInput(ToolInput):
    strain_id: str | None = Field(default=None)
    province: str | None = Field(default=None)
    outbreak_id: str | None = Field(default=None)
    sample_source: str | None = Field(default=None)
    isolation_date_from: str | None = Field(default=None)
    isolation_date_to: str | None = Field(default=None)


class BioQueryLabResultsInput(ToolInput):
    sample_id: str | None = Field(default=None)
    category: str | None = Field(default=None)
    test_name: str | None = Field(default=None)
    result: str | None = Field(default=None)
    interpretation: str | None = Field(default=None)


class BioCompareRunsInput(ToolInput):
    sample_id: str = Field(description="Sample/strain id whose two runs are compared.")
    run_a: str = Field(description="First run_id (analysis_runs).")
    run_b: str = Field(description="Second run_id (analysis_runs).")


class BioToolSelectionOptionsInput(ToolInput):
    tool: Literal["gspec", "gmlst", "all"] = "all"
    species: str = ""
    include_remote_schemes: bool = True


TOOL_DESCRIPTIONS: dict[str, str] = {
    "bio_seq_stats": "Compute statistics for a sequence file (FASTA, FASTQ, or GenBank). Returns "
    "counts (records, total bases), length distribution (min/max/mean/N50), and GC "
    "content. For FASTQ, also per-base quality scores and Q-score distribution. Use "
    "this as the first step of any sequencing analysis to understand the input data.",
    "bio_seq_ops": "Perform sequence operations: reverse-complement, translate, GC-skew, motif "
    "search, ORF finding, restriction-site detection, k-mer counting. Operates on a "
    "sequence string or a record ID from a loaded file. Use this for ad-hoc sequence "
    "analysis without invoking alignment tools.",
    "bio_fastq_qc": "Quality control for FASTQ files: per-base quality statistics, adapter "
    "contamination checks, duplication-rate estimate, and length distribution. "
    "Outputs a compact JSON report. For full graphical reports use FastQC via the "
    "shell, but this tool gives quick triage without external tools.",
    "bio_seq_convert": "Convert a sequence file between formats: FASTA, FASTQ, GenBank, EMBL, NEXUS, "
    "PhylIP, Stockholm, Clustal. Useful before running a tool that requires a "
    "specific input format.",
    "bio_blast": "Run a local BLAST search against a user-provided subject FASTA file "
    "(makeblastdb+blastn/blastp; requires the blast+ CLI). Remote mode is disabled: "
    "sequence data (D3) must not leave the local network (ADR-16). Use this for sequence "
    "identification and homology discovery.",
    "bio_align": "Align sequencing reads to a reference genome. Wraps BWA-MEM (short-read DNA), "
    "minimap2 (long-read, RNA-seq), or STAR (RNA-seq splice-aware). Requires the "
    "relevant tool installed. Indexes the reference on first use. Produces a sorted, "
    "indexed BAM by default. Use bio_samtools for downstream SAM/BAM manipulation.",
    "bio_samtools": "Wrap common samtools operations: sort, index, view (filter/region), depth, "
    "flagstat, mpileup, faidx, idxstats. Requires samtools installed. Use this for "
    "any SAM/BAM file manipulation.",
    "bio_variant": "Call or manipulate variants. Operations: 'mpileup_call' (bcftools mpileup+call "
    "from a BAM), 'filter' (bcftools filter on quality/depth), 'query' (bcftools query "
    "to extract fields), 'annotate' (add VCF annotations), 'consensus' (bcftools "
    "consensus to apply variants to a reference). Requires bcftools and/or samtools.",
    "bio_analyze_pathogen": "Run the full pathogen analysis pipeline (QC, assembly, species "
    "identification via invA/uidA/ipaH three-gene routing, MLST, serotyping, "
    "AMR, virulence, plasmid, DEC pathotype, report). Works for Salmonella, "
    "DEC (E. coli), Shigella, EIEC — species routing is automatic. Returns a "
    "summary of results. For pipeline guidance and troubleshooting, load "
    "skill: bacmap_role_analyst.",
    "bio_get_result": "Retrieve analysis summary for a completed sample. Returns species type "
    "(Salmonella/E.coli/Shigella), MLST ST, serotype, ipaH status, DEC pathotype, "
    "AMR/virulence/plasmid gene counts. For result interpretation, load skill: "
    "bacmap_role_analyst.",
    "bio_verify_result": "Run deterministic verification on results. Checks species, MLST, serotype, "
    "AMR. Flags critical resistance (CTX-M/NDM/KPC/mcr-1) for human review. "
    "Optionally pass interpretation_text (your own draft interpretation of the "
    "sample) to also run the Layer 3 NLI Reflector: claims in the text are "
    "checked against the sample's facts, and a high contradiction rate flags "
    "NEEDS_HUMAN_REVIEW. For understanding verification rules, load skill: "
    "bacmap_role_analyst.",
    "bio_generate_report": "Generate HTML report with all results, verifier output, and evidence "
    "chain. Returns file path.",
    "bio_list_samples": "List all samples and their analysis status.",
    "bio_gene_scan": "Scan assembled contigs against a gene database "
    "(card/vfdb/ecoh/plasmidfinder/resfinder) to detect AMR, virulence, serotype, or "
    "plasmid genes. Returns JSON with gene list, identity, coverage. Supports "
    "multi-database scanning in one call. For AMR gene clinical significance "
    "(ESBL/carbapenemase/AmpC), read the MCP prompt bacmap_role_analyst.",
    "bio_snp_tree": "Retrieve the cohort-level SNP phylogenetic tree and pairwise distance matrix. "
    "Returns Newick tree string, sample list, SNP site count, missing rate, and all "
    "pairwise SNP distances. Use this when the user asks about genetic relatedness, "
    "outbreak clusters, phylogenetic relationships, or SNP distances between samples. "
    "For SNP distance interpretation thresholds (0-5=outbreak, 6-15=possibly "
    "related), load skill: bacmap_role_analyst.",
    "bio_cgmlst": "Trace a single sample's cgMLST allele profile against the local reference library "
    "(EnteroBase HierCC convention, Hamming allele distance, missing-on-either "
    "excluded). Returns the top-N nearest references, the per-species verdict "
    "(outbreak/related/unrelated/undetermined), the thresholds applied, and any caveats "
    "(e.g. S. sonnei HC5/HC10 unreliable, V. parahaemolyticus UNVERIFIED). Use this for "
    "high-resolution source attribution / 溯源 when the user asks whether two isolates "
    "are part of the same outbreak cluster, or to find the nearest reference strain for "
    "a sample. Requires cgMLST typing to have been run and ingested "
    "(bio_analyze_pathogen covers this); call bio_analyze_pathogen first if no profile "
    "exists. For cgMLST threshold interpretation, read the MCP prompt "
    "bacmap_role_analyst.",
    "bio_search_samples": "Search across all ingested sample results to find strains by serotype, "
    "MLST ST, AMR gene, organism, or free-text keyword. Supports multi-field "
    "AND queries (e.g., serotype=Typhimurium AND amr_gene=blaCTX-M-15). Use for "
    "traceability: 'find all strains with same serotype' or 'which strains "
    "carry gene X'.",
    "bio_describe_schema": "Describe the local result database schema: tables and columns of "
    "gom.sqlite plus the results directory layout. Use before writing "
    "read-only SQL for data exploration or a mine script. Returns schema only, "
    "never row data.",
    "bio_review_flags": "List Layer 3 NLI Reflector audit events (nli_reflected) from the GOM: which "
    "samples were flagged by the AI interpretation self-check, with contradiction "
    "rate, threshold, and the contradicted claims. This is the human-review "
    "read-back surface — use it when the user asks which samples need review, "
    "what the AI got wrong, or to trace a flagged sample's audit trail.",
    "bio_inspect_dataset": "List or inspect datasets registered for sandbox access (local paths given "
    "by the user, registered by a mine task's input_paths). Without "
    "dataset_id, lists all registered datasets (id, kind, size, status, source "
    "path). With dataset_id, returns the file manifest, SHA256 manifest hash "
    "and sandbox mount; set verify=true to recompute SHA256 and detect "
    "changes. Pass a dataset_id to a mine task's input_paths to read that data "
    "inside the sandbox.",
    "bio_list_reference_genomes": "List the reference genomes in the accession manifest "
    "(workflow/config/reference_accessions.yaml) and their provisioning "
    "status: for each group (salmonella/ecoli/vpara) the NCBI "
    "accessions, the expected output file, whether it has been fetched, "
    "and whether it is registered in refs/manifest.json. Also returns "
    "the exact fetch command to run on a networked workstation. Use "
    "this before a SNP/cgMLST cohort run, or when a user asks how to "
    "add or refresh a reference genome.",
    "bio_diagnose": "Diagnose pipeline failures by parsing Snakemake logs. Returns error type, root "
    "cause, affected rule, and suggested recovery commands. Use this when analysis "
    "fails or the user reports pipeline errors. Handles OOM, lock conflicts, missing "
    "tools, missing databases, missing input files, disk full, and Snakemake version "
    "issues. Log input is restricted to the server-controlled workflow log directory.",
    "bio_query_metadata": "Query strain background metadata (patient info, isolation details, "
    "outbreak linkage) from the strain_metadata table. Supports filtering by "
    "province, outbreak_id, sample_source, and date range. Use this when the "
    "user asks about sample background, epidemiological info, or outbreak "
    "investigations.",
    "bio_query_lab_results": "Query wet lab experiment results (AST drug susceptibility, classical "
    "serology, biochemical tests, PCR) for a sample. Supports filtering by "
    "sample, category, test_name, result, and interpretation. Use this when "
    "the user asks about phenotypic results, antibiotic resistance testing, "
    "or serological findings.",
    "bio_compare_runs": "Compare two analysis runs of the same sample (ADR-18). Diffs the run records "
    "field by field (parameters, reference databases, tool versions, input files, "
    "workflow commit) and the per-run result summaries, then attributes "
    "differences to a category. If provenance is identical but results differ, "
    "returns verdict NOT_REPRODUCIBLE.",
    "bio_tool_selection_options": "List per-tool reference data for each species: gspec databases and "
    "gmlst typing modes/schemes, with the user's tool_selection overlay "
    "applied. Rows carry kind/typing/installed/license for gspec and "
    "scheme_type/downloaded/provider for gmlst, plus default/selected "
    "flags. Use this before proposing a tool_selection.yaml; never "
    "invent database or scheme names. Read-only.",
}
