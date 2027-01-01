"""生成 HTML 分析报告（project.md §7.3 report step）。

用法:
    python scripts/generate_report.py --sample SAM-TYP-001
    python scripts/generate_report.py --all
    python scripts/generate_report.py --cohort                       # SNP cohort
    python scripts/generate_report.py --cohort --group salmonella    # cgMLST cohort
    python scripts/generate_report.py --cohort --group all           # 全部 cgMLST cohort

Thin report-assembly & CLI entrypoint coordinating four acyclic sibling modules:

* ``_report_primitives``: pure HTML/SVG/metric/extraction/atomic-write helpers.
* ``_report_sections``: per-sample section renderers (cgMLST, NLI, AMR/VF/plasmid/
  typing/extra panels, QUAST/seqkit assembly QC, VPAI structural ring, Bakta/
  eggNOG annotation, gside multi-tier diagnostics, and CheckM2 QC blocks).
* ``_report_cohort``: SNP and cgMLST cohort tree + heatmap reports & group runner.
* ``_report_pdf``: headless Chromium + WeasyPrint PDF export with pgrp cleanup.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from bacmap.config import GOM_DB as _NLI_DB_PATH
from bacmap.config import REF_DIR, RESULTS_DIR, WORKFLOWS_DIR
from bacmap.core.analysis.cgmlst_projection import (
    ProjectionResult,
    load_thresholds_from_config,
    project_sample,
)
from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.utils import parse_mlst
from bacmap.core.verify.deterministic_verifier import (
    DeterministicVerifier,
    VerificationResult,
)
from bacmap.tools._scripts import (
    _report_cohort,
    _report_pdf,
    _report_sections,
)
from bacmap.tools._scripts._report_cohort import (
    _distance_color,
    _distance_heatmap_html,
    _js_str,
    _lookup_pair_distance,
    _phylotree_block_html,
    _thresholds_html,
    generate_cgmlst_cohort_html,
    generate_cohort_html,
)
from bacmap.tools._scripts._report_pdf import (
    _DEFAULT_SUBPROCESS_RUN,
    _pdf_pgrp_alive,
    _terminate_pdf_pgrp,
    html_to_pdf,
)
from bacmap.tools._scripts._report_primitives import (
    _PANEL_LABELS,
    _QUAST_THRESHOLD_RE,
    _SEROTYPE_PLACEHOLDERS,
    _TYPING_LABELS,
    _antigen_locus,
    _arc_path,
    _atomic_write_text,
    _bar_chart,
    _class_counts,
    _clean_serotype,
    _esc,
    _extract_serotype,
    _extract_species,
    _fmt_bp,
    _gene_table,
    _num,
    _nx_svg,
    _polar,
    _quast_bars,
    _quast_threshold_rows,
    _render_report_nav,
    _row,
    _safe_float_metric,
    _safe_int,
    _stat_strip,
    _validate_path_segment,
    _vpa_formula_from_screen,
)
from bacmap.tools._scripts._report_sections import (
    _cgmlst_caveats_html,
    _cgmlst_nearest_table,
    _load_panel_hits,
    _load_top_n_from_config,
    _panel_error_banner,
    _panel_failure_error,
    _render_amr_section,
    _render_annotation_section,
    _render_extra_panels_section,
    _render_genome_qc_blocks,
    _render_plasmid_section,
    _render_quast_section,
    _render_species_diagnostics,
    _render_typing_panels_section,
    _render_vf_section,
    _verdict_badge_html,
)

RESULTS_DIR = RESULTS_DIR
# Module-level so tests can monkey-patch without touching disk.
CONFIG_PATH = WORKFLOWS_DIR / "bacmap" / "config" / "config.yaml"

_REPORT_STYLE = """\
  :root {
    --bg: #121110;
    --panel: #171614;
    --surface: #1c1b18;
    --text-1: #f2ede3;
    --text-2: #cfc8ba;
    --text-3: #a59e90;
    --text-4: #8c8577;
    --accent: #f0704f;
    --link: #f58a6c;
    --border: rgba(242, 237, 227, 0.1);
    --border-subtle: rgba(242, 237, 227, 0.06);
    --code-bg: #141311;
    --ok: #8ce0ae;
    --fail: #f8a29c;
    --warn: #f5cf8b;
    --font-display: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia,
      "Songti SC", "Noto Serif CJK SC", "Source Han Serif SC", serif;
    --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
      "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", Roboto, sans-serif;
    --font-mono: ui-monospace, "SF Mono", "Cascadia Code", Menlo, Consolas,
      "Noto Sans Mono CJK SC", monospace;
  }
  :root[data-report-theme="light"],
  :root[data-report-theme="gray"],
  :root[data-report-theme="mist"] {
    --bg: #f6f3ec;
    --panel: #fbf9f4;
    --surface: #fffdf8;
    --text-1: #16150f;
    --text-2: #3b3a33;
    --text-3: #5f5d54;
    --text-4: #6f6c62;
    --accent: #b4371f;
    --link: #a3311b;
    --border: #e2dccf;
    --border-subtle: #ece6da;
    --code-bg: #f1ece2;
    --ok: #1f5c39;
    --fail: #8c1b12;
    --warn: #7d500d;
  }
  * { box-sizing: border-box; }
  html { color-scheme: dark; }
  html[data-report-theme="light"] { color-scheme: light; }
  html[data-report-theme="gray"] { color-scheme: light; }
  html[data-report-theme="mist"] { color-scheme: light; }
  body {
    margin: 0;
    min-height: 100dvh;
    background: var(--bg);
    color: var(--text-2);
    font-family: var(--font-sans);
    font-size: 14px;
    line-height: 1.7;
    -webkit-font-smoothing: antialiased;
  }
  a { color: var(--link); text-decoration: none; }
  a:hover { text-decoration: underline; text-underline-offset: 3px; }
  code, pre {
    font-family: var(--font-mono);
    font-size: 12px;
    background: var(--code-bg);
    border: 1px solid var(--border-subtle);
    border-radius: 6px;
  }
  code { padding: 1px 5px; }
  pre { padding: 12px; overflow-x: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
  .page { width: 100%; max-width: none; margin: 0; padding: 0 0 48px; }
  .report-layout { display: grid; grid-template-columns: 220px minmax(0, 1fr); gap: 24px; max-width: 1440px; margin: 0 auto; padding: 24px; }
  .report-nav { position: sticky; top: 24px; align-self: start; max-height: calc(100vh - 48px); overflow: auto; padding: 14px; border: 1px solid var(--border); border-radius: 10px; background: var(--panel); }
  .report-nav__brand { color: var(--text-1); font-size: 15px; font-weight: 600; letter-spacing: -0.01em; }
  .report-nav__brand span { color: var(--text-3); font-size: 10px; font-weight: 500; letter-spacing: 0.1em; text-transform: uppercase; }
  .report-nav__sample { margin: 4px 0 12px; color: var(--text-3); font-size: 11px; overflow-wrap: anywhere; }
  .report-nav__links a { display: block; padding: 5px 8px; border-left: 2px solid transparent; color: var(--text-3); font-size: 12px; }
  .report-nav__links a:hover { background: var(--code-bg); color: var(--text-1); text-decoration: none; }
  .report-nav__back { display: block; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--border-subtle); color: var(--link); font-size: 12px; }
  .report-toc { display: none; }
  section[id] { scroll-margin-top: 18px; }
  .pagehead__actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  .pagehead__actions a { display: inline-flex; align-items: center; height: 28px; padding: 0 10px; border: 1px solid var(--border); border-radius: 6px; color: var(--text-2); font-size: 11.5px; }
  .pagehead__actions a:hover { border-color: var(--text-3); color: var(--text-1); text-decoration: none; }
  .pai-legend { display: flex; flex-wrap: wrap; gap: 14px; margin: 10px 0 4px; color: var(--text-3); font-size: 11px; }
  .pai-legend i { display: inline-block; width: 9px; height: 9px; margin-right: 5px; border-radius: 2px; vertical-align: middle; }
  .pagehead { margin-bottom: 24px; padding-bottom: 20px; border-bottom: 1px solid var(--border); }
  .eyebrow { color: var(--link); font-size: 11px; font-weight: 600; letter-spacing: 0.12em; text-transform: uppercase; }
  h1 { margin: 8px 0 6px; color: var(--text-1); font-family: var(--font-display); font-size: 32px; font-weight: 500; letter-spacing: -0.015em; line-height: 1.15; }
  .meta { color: var(--text-3); font-size: 12.5px; }
  .meta .mono { color: var(--text-2); }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    height: 24px; padding: 0 10px; margin-top: 12px;
    border: 1px solid transparent; border-radius: 999px;
    font-size: 11.5px; font-weight: 600;
  }
  .badge::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
  .badge--ok { color: var(--ok); background: rgba(47, 190, 119, 0.12); border-color: rgba(47, 190, 119, 0.3); }
  .badge--warn { color: var(--warn); background: rgba(232, 182, 74, 0.14); border-color: rgba(232, 182, 74, 0.35); }
  .badge--fail { color: var(--fail); background: rgba(229, 72, 77, 0.12); border-color: rgba(229, 72, 77, 0.3); }
  .card {
    margin-bottom: 18px; padding: 22px 24px;
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
  }
  .card h2 {
    margin: 0 0 14px; padding-bottom: 10px;
    color: var(--text-1); font-family: var(--font-display); font-size: 19px; font-weight: 500;
    border-bottom: 1px solid var(--border-subtle);
  }
  .card h3 { margin: 18px 0 8px; color: var(--text-1); font-size: 13.5px; font-weight: 600; }
  .card h3:first-child { margin-top: 0; }
  table { width: 100%; border-collapse: collapse; margin: 4px 0 6px; }
  th {
    padding: 8px 10px; border-bottom: 1px solid var(--border-subtle);
    color: var(--text-3); font-size: 11px; font-weight: 600;
    letter-spacing: 0.05em; text-align: left; text-transform: uppercase;
  }
  td { padding: 9px 10px; border-bottom: 1px solid var(--border-subtle); color: var(--text-2); font-size: 13px; vertical-align: top; }
  tr:last-child td { border-bottom: 0; }
  td.label { width: 220px; color: var(--text-3); font-weight: 500; }
  .ok { color: var(--ok); }
  .fail { color: var(--fail); }
  .warn { color: var(--warn); font-weight: 600; }
  .muted { color: var(--text-3); }
  .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
  .evidence { background: var(--panel); border-color: var(--border-subtle); }
  .evidence p { margin: 5px 0; color: var(--text-3); font-size: 12px; overflow-wrap: anywhere; }
  .evidence strong { color: var(--text-2); }
  .quast { max-height: 320px; }
  .cgmlst-verdict-badge {
    display: inline-block; margin: 6px 0; padding: 5px 12px;
    border-radius: 999px; font-size: 12px; font-weight: 600;
  }
  .cgmlst-verdict-outbreak { background: rgba(229, 72, 77, 0.12); color: var(--fail); }
  .cgmlst-verdict-related { background: rgba(232, 182, 74, 0.12); color: var(--warn); }
  .cgmlst-verdict-unrelated { background: rgba(47, 190, 119, 0.12); color: var(--ok); }
  .cgmlst-verdict-undetermined { background: rgba(138, 143, 152, 0.12); color: var(--text-3); }
  .cgmlst-nearest td.dist { text-align: right; font-family: var(--font-mono); }
  .cgmlst-caveats {
    margin: 8px 0; padding: 10px 12px;
    background: rgba(232, 182, 74, 0.08); border-left: 3px solid var(--warn);
    border-radius: 0 6px 6px 0; color: var(--warn); font-size: 12px;
  }
  .cgmlst-caveats ul { margin: 4px 0 0; }
  .stat-strip {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
    margin-bottom: 18px; overflow: hidden;
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
  }
  .stat-strip__item { padding: 14px 16px; border-right: 1px solid var(--border-subtle); }
  .stat-strip__item:last-child { border-right: 0; }
  .stat-strip__label { display: block; color: var(--text-3); font: 10px/1.4 var(--font-mono); letter-spacing: .08em; text-transform: uppercase; }
  .stat-strip__value { display: block; margin-top: 4px; color: var(--text-1); font: 500 28px/1 var(--font-display); letter-spacing: -.02em; font-variant-numeric: tabular-nums; }
  .stat-strip__hint { display: block; margin-top: 5px; color: var(--text-3); font-size: 11px; }
  .chart-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; margin: 10px 0 16px; }
  .chart-card { padding: 14px 16px; border: 1px solid var(--border-subtle); border-radius: 8px; background: var(--surface); }
  .chart-card h3 { margin: 0 0 10px; }
  .bars { display: grid; gap: 7px; }
  .bar-row { display: grid; grid-template-columns: minmax(86px, 150px) minmax(0, 1fr) 52px; align-items: center; gap: 9px; font-size: 11px; }
  .quast-bars .bar-row { grid-template-columns: 104px minmax(0, 1fr) 118px; }
  .quast-bar-value { white-space: nowrap; }
  .bar-label { overflow: hidden; color: var(--text-2); text-overflow: ellipsis; white-space: nowrap; }
  .bar-track { height: 7px; overflow: hidden; border-radius: 999px; background: var(--code-bg); }
  .bar-fill { display: block; height: 100%; border-radius: inherit; background: var(--accent); }
  .bar-value { color: var(--text-3); text-align: right; }
  .gene-details { margin: 10px 0 4px; padding-top: 8px; border-top: 1px solid var(--border-subtle); }
  .gene-details summary { cursor: pointer; color: var(--link); font-size: 12px; }
  .ai-text p { margin: 8px 0; white-space: pre-line; }
  @media (max-width: 720px) {
    .page { padding: 24px 14px 40px; }
    h1 { font-size: 24px; }
    .card { padding: 16px; }
    td.label { width: 130px; }
    .stat-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .stat-strip__item:nth-child(2) { border-right: 0; }
    .chart-grid { grid-template-columns: 1fr; }
  }
  @media (max-width: 1000px) {
    .report-layout { display: block; padding: 12px; }
    .report-nav { display: none; }
    .report-toc { display: block; position: sticky; top: 0; z-index: 5; margin-bottom: 12px; padding: 8px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--panel); }
    .report-toc summary { cursor: pointer; color: var(--text-2); font-size: 12px; }
    .report-toc .report-nav__links { margin-top: 6px; }
  }
  @media print {
    body { background: #fff; color: #222; }
    .report-layout { display: block; padding: 0; }
    .report-nav, .report-toc { display: none; }
    .card { background: #fff; border-color: #ddd; box-shadow: none; break-inside: avoid; }
    .card h2, h1, h3 { color: #111; }
    th { color: #555; }
    td { color: #222; }
    .badge { color: #111; border-color: #999; background: #f3f3f3; }
  }"""


def _load_reference_profiles(scheme: str) -> list[CgmlstProfile]:
    return _report_sections._load_reference_profiles(scheme, ref_dir=REF_DIR)


def _compute_projection(
    profile: CgmlstProfile,
    species: str,
    *,
    serotype: str = "",
    reference: list[CgmlstProfile] | None = None,
) -> ProjectionResult | None:
    return _report_sections._compute_projection(
        profile,
        species,
        serotype=serotype,
        reference=reference,
        config_path=CONFIG_PATH,
        load_ref_fn=_load_reference_profiles,
        load_thresholds_fn=load_thresholds_from_config,
        project_sample_fn=project_sample,
    )


def _render_cgmlst_section(sample_id: str, summary: dict) -> str:
    return _report_sections._render_cgmlst_section(
        sample_id,
        summary,
        results_dir=RESULTS_DIR,
        config_path=CONFIG_PATH,
        load_ref_fn=_load_reference_profiles,
        load_thresholds_fn=load_thresholds_from_config,
        project_sample_fn=project_sample,
    )


def _render_nli_section(sample_id: str) -> str:
    return _report_sections._render_nli_section(sample_id, nli_db_path=_NLI_DB_PATH)


def _render_assembly_qc_section(summary: dict, sample_id: str = "") -> str:
    return _report_sections._render_assembly_qc_section(
        summary, sample_id, results_dir=RESULTS_DIR
    )


def _render_pai_section(sample_id: str, summary: dict) -> str:
    return _report_sections._render_pai_section(
        sample_id, summary, results_dir=RESULTS_DIR
    )


def _render_one_cgmlst_cohort(group: str, emit_pdf: bool = False) -> int:
    return _report_cohort._render_one_cgmlst_cohort(
        group, emit_pdf=emit_pdf, results_dir=RESULTS_DIR, emit_pdf_fn=_emit_pdf
    )


def _render_cgmlst_cohort_groups(group: str, emit_pdf: bool = False) -> int:
    return _report_cohort._render_cgmlst_cohort_groups(
        group, emit_pdf=emit_pdf, results_dir=RESULTS_DIR, emit_pdf_fn=_emit_pdf
    )


def generate_html(
    sample_id: str,
    summary: dict,
    verification: VerificationResult,
    output_path: Path,
) -> None:
    steps = summary.get("steps", {})
    verdict = _extract_species(summary) or "N/A"
    species_display = verdict.replace("_", " ") if verdict else "N/A"
    species_confirmed = (
        bool(verdict) and verdict != "N/A" and not verdict.startswith("not_")
    )

    mlst_info = parse_mlst(steps.get("mlst", ""))
    st = mlst_info.get("st", "N/A")
    alleles = mlst_info.get("alleles", {})

    sero = steps.get("serotype", {})
    if isinstance(sero, dict):
        serovar = str(sero.get("value") or sero.get("sistr") or "N/A")
    else:
        serovar = "N/A"
    serogroup = sero.get("serogroup", "") if isinstance(sero, dict) else ""
    o_antigen = sero.get("o_antigen", "") if isinstance(sero, dict) else ""
    h1 = sero.get("h1", "") if isinstance(sero, dict) else ""
    h2 = sero.get("h2", "") if isinstance(sero, dict) else ""

    sample_dir = RESULTS_DIR / sample_id

    def _meaningful(value: str) -> bool:
        return str(value or "").strip() not in {"", "N/A", "n/a", "-", "None", "none"}

    def _phase(value: str) -> str:
        text = str(value or "").strip()
        return "" if text in {"", "N/A", "n/a", "None", "none"} else text

    antigen_label = "抗原式"
    antigen_value = str(sero.get("antigen_formula") or "") if isinstance(sero, dict) else ""
    antigen_kind = str(sero.get("antigen_kind") or "") if isinstance(sero, dict) else ""
    if _meaningful(antigen_value):
        antigen_label = {
            "O:K": "抗原式（O:K）",
            "O:H1:H2": "抗原式（O:H1:H2）",
            "O:H": "抗原式（O:H）",
        }.get(antigen_kind, "抗原式")
    else:
        antigen_value = ""
        vpa_sero = steps.get("vpa_serotype")
        if isinstance(vpa_sero, dict) and _meaningful(
            str(vpa_sero.get("predicted_serotype") or "")
        ):
            antigen_label = "抗原式（O:K）"
            antigen_value = _vpa_formula_from_screen(sample_dir) or str(
                vpa_sero["predicted_serotype"]
            )
            if not _meaningful(serovar):
                serovar = str(vpa_sero["predicted_serotype"])
        elif "Salmonella" in verdict:
            o_part = (
                str(o_antigen or "").strip() if _meaningful(str(o_antigen or "")) else ""
            )
            h1_part = _phase(str(h1 or ""))
            h2_part = _phase(str(h2 or ""))
            if o_part and h1_part and h2_part:
                antigen_label = "抗原式（O:H1:H2）"
                antigen_value = f"{o_part}:{h1_part}:{h2_part}"
        else:
            dec = steps.get("dec") if isinstance(steps.get("dec"), dict) else {}
            ecoh_raw = dec.get("ecoh_serotype") if isinstance(dec, dict) else None
            ecoh = ecoh_raw if isinstance(ecoh_raw, dict) else {}
            o_type = str(ecoh.get("o_type") or "")
            h_type = str(ecoh.get("h_type") or "")
            if _meaningful(o_type) and _meaningful(h_type):
                antigen_label = "抗原式（O:H）"
                antigen_value = f"{o_type}:{h_type}"
    antigen_row = _row(antigen_label, antigen_value) if antigen_value else ""
    serogroup_row = _row("血清群", serogroup) if _meaningful(str(serogroup or "")) else ""

    card_genes, card_err = _load_panel_hits(sample_dir, steps, "card")
    vfdb_genes, vfdb_err = _load_panel_hits(sample_dir, steps, "vfdb")
    plasmid_genes, plasmid_err = _load_panel_hits(sample_dir, steps, "plasmidfinder")

    asm_stats = steps.get("assembly", "")
    asm_parts = asm_stats.strip().split("\n")[-1].split("\t") if asm_stats else []
    num_contigs = asm_parts[3] if len(asm_parts) > 3 else "?"
    total_len = asm_parts[4] if len(asm_parts) > 4 else "?"

    v_review = '<span class="warn">需要人工审核</span>' if verification.needs_human_review else ""
    check_rows = "".join(
        f'<tr><td>{_esc(c.name)}</td><td class="{"ok" if c.passed else "fail"}">'
        f"{'PASS' if c.passed else 'FAIL'} · {_esc(c.message)}</td></tr>"
        for c in verification.checks
    )

    mlst_alleles = {k: v for k, v in alleles.items() if k not in ("file", "scheme")}
    allele_str = (
        " ".join(f"{k}={v}" for k, v in mlst_alleles.items()) if mlst_alleles else "N/A"
    )

    cgmlst_section = _render_cgmlst_section(sample_id, summary)
    assembly_section = _render_assembly_qc_section(summary, sample_id)
    annotation_section = _render_annotation_section(summary)
    amr_section = _render_amr_section(card_genes, error=card_err)
    vf_section = _render_vf_section(vfdb_genes, error=vfdb_err)
    plasmid_section = _render_plasmid_section(plasmid_genes, error=plasmid_err)
    extra_panels_section = _render_extra_panels_section(steps)
    typing_panels_section = _render_typing_panels_section(steps)
    pai_section = _render_pai_section(sample_id, summary)
    ann_meta = steps.get("annotation") if isinstance(steps.get("annotation"), dict) else {}
    ann_status = str(ann_meta.get("status") or "未运行") if ann_meta else "未运行"
    summary_strip = _stat_strip(
        [
            ("AMR", "失败" if card_err and not card_genes else str(len(card_genes)), "CARD 耐药基因"),
            ("VFDB", "失败" if vfdb_err and not vfdb_genes else str(len(vfdb_genes)), "毒力基因"),
            (
                "PLASMID",
                "失败" if plasmid_err and not plasmid_genes else str(len(plasmid_genes)),
                "复制子",
            ),
            ("ANNOTATION", ann_status, "Bakta / eggNOG"),
        ]
    )

    assembly_block = (
        f'<section class="card" id="assembly">{assembly_section}</section>'
        if assembly_section
        else ""
    )
    annotation_block = (
        f'<section class="card" id="annotation">{annotation_section}</section>'
        if annotation_section
        else ""
    )
    nli_section = _render_nli_section(sample_id)
    nli_block = (
        f'<section class="card" id="interpretation">{nli_section}</section>'
        if nli_section
        else ""
    )
    cgmlst_block = (
        f'<section class="card" id="cgmlst">{cgmlst_section}</section>'
        if cgmlst_section
        else ""
    )
    pai_block = (
        f'<section class="card" id="pai">{pai_section}</section>' if pai_section else ""
    )
    extra_panels_block = (
        f'<section class="card" id="panels">{extra_panels_section}</section>'
        if extra_panels_section
        else ""
    )
    typing_panels_block = (
        f'<section class="card" id="typing-panels">{typing_panels_section}</section>'
        if typing_panels_section
        else ""
    )
    sp_badge_html, sp_banner_html, sp_basic_rows, species_evidence_block = (
        _render_species_diagnostics(steps)
    )
    qc_badge_html, qc_banner_html, qc_basic_rows = _render_genome_qc_blocks(summary)

    toc_items: list[tuple[str, str]] = [("basic", "基本信息")]
    if species_evidence_block:
        toc_items.append(("species-evidence", "物种鉴定依据"))
    toc_items.append(("verifier", "Verifier 校验"))
    if assembly_section:
        toc_items.append(("assembly", "组装质控"))
    if annotation_section:
        toc_items.append(("annotation", "基因组注释"))
    if amr_section:
        toc_items.append(("amr", "耐药基因"))
    if vf_section:
        toc_items.append(("virulence", "毒力基因"))
    if plasmid_section:
        toc_items.append(("plasmid", "质粒"))
    if typing_panels_section:
        toc_items.append(("typing-panels", "分型与毒素"))
    if extra_panels_section:
        toc_items.append(("panels", "扩展筛查面板"))
    if pai_section:
        toc_items.append(("pai", "PAI 结构"))
    if cgmlst_section:
        toc_items.append(("cgmlst", "cgMLST"))
    if nli_section:
        toc_items.append(("interpretation", "AI 解读"))
    toc_items.append(("evidence", "证据链"))
    report_nav = _render_report_nav(sample_id, toc_items)
    toc_links = "".join(
        f'<a href="#{_esc(anchor)}">{_esc(label)}</a>' for anchor, label in toc_items
    )
    status_label = (
        "ALL PASSED"
        if verification.passed
        else f"{verification.failed_count} FAILED"
    )
    status_class = "badge--ok" if verification.passed else "badge--fail"

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="bacmap-report" content="15">
<title>{_esc(sample_id)} · 分析报告 · bacmap</title>
<style>
{_REPORT_STYLE}
</style>
</head>
<body>
<div class="report-layout">
{report_nav}
<main class="page" id="top">
  <details class="report-toc">
    <summary>目录 / TOC</summary>
    <nav class="report-nav__links">{toc_links}</nav>
  </details>
  <header class="pagehead">
    <div class="eyebrow">bacmap · 全基因组分析报告</div>
    <h1>{_esc(sample_id)}</h1>
    <div class="meta">
      生成时间 <span class="mono">{datetime.now().strftime("%Y-%m-%d %H:%M")}</span>
      · 物种 <span class="mono">{_esc(species_display)}</span>
      · MLST <span class="mono">{_esc(st)}</span>
    </div>
    <span class="badge {status_class}">Verifier: {_esc(status_label)}</span>{qc_badge_html}{sp_badge_html}
    {v_review}
    <div class="pagehead__actions">
      <a href="?download=1">下载 HTML</a>
      <a href="/console/samples/{_esc(sample_id)}">返回控制台</a>
    </div>
  </header>

  {qc_banner_html}
  {sp_banner_html}
  {summary_strip}

  <section class="card" id="basic">
    <h2>基本信息</h2>
    <table>
      {_row("样本编号", sample_id)}
      {qc_basic_rows}
      {_row("物种判定", species_display, species_confirmed)}
      {sp_basic_rows}
      {_row("MLST ST", st)}
      {_row("MLST Alleles", allele_str)}
      {_row("血清型", serovar)}
      {serogroup_row}
      {antigen_row}
      {_row("Contigs 数", num_contigs)}
      {_row("组装总长度", f"{total_len} bp")}
    </table>
  </section>

  {species_evidence_block}

  <section class="card" id="verifier">
    <h2>Deterministic Verifier 校验</h2>
    <table>
      <tr><th>检查项</th><th>结果</th></tr>
      {check_rows}
    </table>
  </section>

  {assembly_block}
  {annotation_block}
  {nli_block}

  <section class="card" id="amr">
    {amr_section}
  </section>

  <section class="card" id="virulence">
    {vf_section}
  </section>

  <section class="card" id="plasmid">
    {plasmid_section}
  </section>

  {typing_panels_block}
  {extra_panels_block}
  {pai_block}
  {cgmlst_block}

  <section class="card evidence" id="evidence">
    <h2>三元证据链</h2>
    <p><strong>strain_id:</strong> <span class="mono">{_esc(sample_id)}</span></p>
    <p><strong>pipeline_version:</strong> <span class="mono">{_esc(summary.get("pipeline_version", "salmonella-workflow-v0.1"))}</span></p>
    <p><strong>tool_versions:</strong> fastp, Shovill 1.4.2, blastn 2.17.0+, gspec, gmlst, Bakta 1.12, eggNOG-mapper, QUAST, AMRFinderPlus 4.2.7</p>
    <p><strong>database_versions:</strong> CARD, VFDB, PlasmidFinder, PubMLST salmonella_2</p>
  </section>
</main>
</div>
</body></html>"""

    _atomic_write_text(output_path, html_doc)


def main() -> int:
    return main_args(sys.argv[1:])


def main_args(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="生成 HTML 分析报告")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--sample", type=str)
    group.add_argument("--all", action="store_true")
    group.add_argument("--cohort", action="store_true")
    parser.add_argument(
        "--pdf",
        action="store_true",
        help="同时生成 PDF（headless chromium 打印，weasyprint 兜底）",
    )
    parser.add_argument(
        "--results-dir",
        type=str,
        default=None,
        help="本次运行的物理结果目录（run 级隔离；默认 BACMAP_HOME/results）",
    )
    parser.add_argument(
        "--group",
        type=str,
        default=None,
        help=(
            "cgMLST cohort group name (e.g. salmonella). Renders the cgMLST "
            "cohort report from results/cgmlst/<group>/cgmlst_summary.json. "
            "Use '--group all' to iterate every group. Requires --cohort."
        ),
    )
    args = parser.parse_args(argv)

    global RESULTS_DIR
    previous_results_dir = RESULTS_DIR
    if args.results_dir:
        RESULTS_DIR = Path(args.results_dir).resolve()
    try:
        if args.group is not None and not args.cohort:
            parser.error("--group requires --cohort")

        if args.cohort:
            if args.group is not None:
                return _render_cgmlst_cohort_groups(args.group, emit_pdf=args.pdf)

            snp_dir = RESULTS_DIR / "snp"
            snp_candidates: list[Path] = []
            if snp_dir.is_dir():
                snp_candidates.extend(
                    sorted(
                        d / "snp_summary.json"
                        for d in snp_dir.iterdir()
                        if d.is_dir() and (d / "snp_summary.json").exists()
                    )
                )
            legacy_snp = snp_dir / "snp_summary.json"
            if legacy_snp.exists():
                snp_candidates.append(legacy_snp)
            if not snp_candidates:
                print(f"  ✗ {legacy_snp} not found. Run snp_summary rule first.")
                return 1
            for snp_path in snp_candidates:
                snp_summary = json.loads(snp_path.read_text())
                output = snp_path.parent / "cohort_report.html"
                generate_cohort_html(snp_summary, output)
                print(f"  ✅ Cohort report: {output}")
                if args.pdf:
                    _emit_pdf(output)
            return 0

        v = DeterministicVerifier()

        if args.all:
            import csv

            with (WORKFLOWS_DIR / "bacmap/config/samples.tsv").open() as f:
                samples = [r["sample"] for r in csv.DictReader(f, delimiter="\t")]
        else:
            samples = [args.sample]

        results_root = RESULTS_DIR.resolve()
        missing_count = 0
        for sid in samples:
            safe_sid = _validate_path_segment(str(sid or ""), "sample")
            sp = (RESULTS_DIR / safe_sid / "report" / f"{safe_sid}_summary.json").resolve()
            if not sp.is_relative_to(results_root):
                raise ValueError(f"sample escapes results directory: {sid!r}")
            if not sp.exists():
                print(f"  ✗ {safe_sid}: summary.json not found", file=sys.stderr)
                missing_count += 1
                continue
            with sp.open() as f:
                summary = json.load(f)
            verification = v.verify_all(summary)
            output = RESULTS_DIR / safe_sid / "report" / f"{safe_sid}_report.html"
            generate_html(safe_sid, summary, verification, output)
            icon = "✅" if verification.passed else "⚠️"
            print(
                f"  {icon} {safe_sid}: {output.name}"
                f" ({'passed' if verification.passed else 'NEEDS REVIEW'})"
            )
            if args.pdf:
                _emit_pdf(output)

        if args.sample and missing_count > 0:
            return 1
        return 0
    finally:
        RESULTS_DIR = previous_results_dir


def _emit_pdf(html_output: Path) -> None:
    pdf_path = html_output.with_suffix(".pdf")
    if html_to_pdf(html_output, pdf_path):
        print(f"  📄 PDF: {pdf_path}")
    else:
        print("  ⚠ PDF: 无可用转换器（chromium/weasyprint），跳过")


__all__ = [
    "CONFIG_PATH",
    "REF_DIR",
    "RESULTS_DIR",
    "WORKFLOWS_DIR",
    "_DEFAULT_SUBPROCESS_RUN",
    "_NLI_DB_PATH",
    "_PANEL_LABELS",
    "_QUAST_THRESHOLD_RE",
    "_SEROTYPE_PLACEHOLDERS",
    "_TYPING_LABELS",
    "DeterministicVerifier",
    "VerificationResult",
    "_antigen_locus",
    "_arc_path",
    "_atomic_write_text",
    "_bar_chart",
    "_cgmlst_caveats_html",
    "_cgmlst_nearest_table",
    "_class_counts",
    "_clean_serotype",
    "_compute_projection",
    "_distance_color",
    "_distance_heatmap_html",
    "_emit_pdf",
    "_esc",
    "_extract_serotype",
    "_extract_species",
    "_fmt_bp",
    "_gene_table",
    "_js_str",
    "_load_panel_hits",
    "_load_reference_profiles",
    "_load_top_n_from_config",
    "_lookup_pair_distance",
    "_num",
    "_nx_svg",
    "_panel_error_banner",
    "_panel_failure_error",
    "_pdf_pgrp_alive",
    "_phylotree_block_html",
    "_polar",
    "_quast_bars",
    "_quast_threshold_rows",
    "_render_amr_section",
    "_render_annotation_section",
    "_render_assembly_qc_section",
    "_render_cgmlst_cohort_groups",
    "_render_cgmlst_section",
    "_render_extra_panels_section",
    "_render_genome_qc_blocks",
    "_render_nli_section",
    "_render_one_cgmlst_cohort",
    "_render_pai_section",
    "_render_plasmid_section",
    "_render_quast_section",
    "_render_report_nav",
    "_render_species_diagnostics",
    "_render_typing_panels_section",
    "_render_vf_section",
    "_report_pdf",
    "_row",
    "_safe_float_metric",
    "_safe_int",
    "_stat_strip",
    "_terminate_pdf_pgrp",
    "_thresholds_html",
    "_validate_path_segment",
    "_verdict_badge_html",
    "_vpa_formula_from_screen",
    "generate_cgmlst_cohort_html",
    "generate_cohort_html",
    "generate_html",
    "html_to_pdf",
    "load_thresholds_from_config",
    "main",
    "main_args",
    "project_sample",
    "shutil",
    "subprocess",
]


if __name__ == "__main__":
    sys.exit(main())
