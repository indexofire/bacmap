"""Tool handlers — the code that runs when the LLM calls each tool.

Design principles:
  - Python-only tools (seq_stats, seq_ops, fastq_qc, seq_convert) use Biopython
    and return an explicit error if Biopython is not installed.
  - External-CLI tools (blast, align, samtools, variant) detect the binary at
    call time and return a clear error JSON if missing — never raise.
  - The registry exposes typed pydantic input models + ToolResult handlers;
    these module-level functions remain JSON-string compatibility wrappers for
    existing callers and direct unit tests.
"""

from .cli import align, blast, samtools_op, variant
from .pipeline import (
    analyze_pathogen,
    diagnose_failure,
    gene_scan,
    generate_report,
    get_result,
    list_samples,
    verify_result,
)
from .seq import fastq_qc, seq_convert, seq_ops, seq_stats
from .services import (
    cgmlst_traceback,
    describe_schema,
    query_lab_results,
    query_metadata,
    search_samples,
    snp_tree,
)
from .tool_catalog import tool_selection_options

__all__ = [
    "align",
    "analyze_pathogen",
    "blast",
    "cgmlst_traceback",
    "describe_schema",
    "diagnose_failure",
    "fastq_qc",
    "gene_scan",
    "generate_report",
    "get_result",
    "list_samples",
    "query_lab_results",
    "query_metadata",
    "samtools_op",
    "search_samples",
    "seq_convert",
    "seq_ops",
    "seq_stats",
    "snp_tree",
    "tool_selection_options",
    "variant",
    "verify_result",
]
