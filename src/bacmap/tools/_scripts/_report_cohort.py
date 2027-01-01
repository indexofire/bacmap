"""SNP and cgMLST cohort report HTML generators and group iteration helpers."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from bacmap.tools._scripts._report_primitives import (
    _atomic_write_text,
    _esc,
    _safe_float_metric,
    _safe_int,
    _validate_path_segment,
)


def _distance_color(d: int, max_d: int) -> str:
    if max_d <= 0:
        return "#ffffff"
    ratio = max(0.0, min(1.0, d / max_d))
    r = int(255 * ratio)
    g = int(255 * (1 - ratio))
    return f"rgb({r},{g},80)"


def _lookup_pair_distance(distances: dict[str, int], s1: str, s2: str) -> int | None:
    if not isinstance(distances, dict):
        return None
    raw = distances.get(f"{s1}|{s2}")
    if raw is None:
        raw = distances.get(f"{s2}|{s1}")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, float) and not math.isfinite(raw):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def _distance_heatmap_html(samples: list[str], distances: dict[str, int]) -> str:
    """Render an upper/lower-triangular distance heatmap table."""
    dist_map = distances if isinstance(distances, dict) else {}
    numeric_vals: list[int] = []
    for raw_v in dist_map.values():
        if raw_v is None or isinstance(raw_v, bool):
            continue
        if isinstance(raw_v, float) and not math.isfinite(raw_v):
            continue
        try:
            numeric_vals.append(int(raw_v))
        except (TypeError, ValueError, OverflowError):
            continue
    max_d = max((v for v in numeric_vals if v > 0), default=0) if numeric_vals else 1
    header = "".join(f"<th>{_esc(s)}</th>" for s in samples)
    row_parts: list[str] = []
    for i, s1 in enumerate(samples):
        cell_parts: list[str] = [f"<td class='label'>{_esc(s1)}</td>"]
        for j, s2 in enumerate(samples):
            if i == j:
                cell_parts.append("<td style='text-align:center;color:#aaa;'>—</td>")
            else:
                d = _lookup_pair_distance(dist_map, s1, s2)
                if d is None:
                    cell_parts.append("<td style='text-align:center;color:#aaa;'>—</td>")
                else:
                    color = _distance_color(d, max_d)
                    opacity = "opacity:0.5;" if i > j else ""
                    cell_parts.append(
                        f"<td style='background:{color};text-align:right;{opacity}'>{_esc(d)}</td>"
                    )
        row_parts.append(f"<tr>{''.join(cell_parts)}</tr>\n")
    return f"<tr><th>样本</th>{header}</tr>\n{''.join(row_parts)}"


def _js_str(value: str) -> str:
    """Serialize a Python string as a safe JS string literal (escapes ``<``, ``>``, ``&``)."""
    return (
        json.dumps(str(value))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _phylotree_block_html(container_id: str, fallback_id: str, newick: str) -> str:
    """Render a phylotree.js + D3 v7 widget from a Newick string."""
    return f"""
<div id="{_esc(container_id)}"></div>
<div class="fallback-tree" id="{_esc(fallback_id)}">{_esc(newick)}</div>
<script>
if (typeof d3 !== 'undefined' && typeof phylotree !== 'undefined') {{
    var tree = d3.layout.phylotree()
        .svg(d3.select({_js_str('#' + container_id)}).append("svg:svg"))
        .options({{'selectable': false, 'collapsible': false}});
    tree({_js_str(newick)});
    tree.layout();
    document.getElementById({_js_str(fallback_id)}).style.display = 'none';
}}
</script>"""


def generate_cohort_html(snp_summary: dict, output_path: Path) -> None:
    newick = snp_summary.get("tree_newick") or ""
    n_sites = _safe_int(snp_summary.get("n_snp_sites"), 0)
    raw_n_samples = snp_summary.get("n_samples")
    n_samples: object = (
        0
        if raw_n_samples is None
        or isinstance(raw_n_samples, bool)
        or (isinstance(raw_n_samples, float) and not math.isfinite(raw_n_samples))
        else raw_n_samples
    )
    missing = _safe_float_metric(snp_summary.get("missing_rate"), 0.0)
    raw_samples = snp_summary.get("samples")
    samples = raw_samples if isinstance(raw_samples, list) else []
    raw_distances = snp_summary.get("pairwise_distances")
    distances = raw_distances if isinstance(raw_distances, dict) else {}

    heatmap_rows = _distance_heatmap_html(samples, distances)
    tree_block = _phylotree_block_html("tree-container", "fallback", newick)

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>SNP 系统发育分析报告</title>
<style>
body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif; max-width: 1100px; margin: 2em auto; padding: 0 1em; color: #333; }}
h1 {{ color: #1a5276; border-bottom: 3px solid #2980b9; padding-bottom: 0.3em; }}
h2 {{ color: #2874a6; margin-top: 1.5em; }}
table {{ border-collapse: collapse; width: 100%; margin: 0.5em 0; font-size: 0.85em; }}
th, td {{ border: 1px solid #ddd; padding: 4px 8px; text-align: left; }}
th {{ background: #ebf5fb; }}
td.label {{ font-weight: bold; background: #f8f9fa; }}
.stats-box {{ display: flex; gap: 20px; margin: 1em 0; }}
.stat-card {{ background: #ebf5fb; padding: 12px 24px; border-radius: 8px; text-align: center; }}
.stat-card .value {{ font-size: 1.8em; font-weight: bold; color: #2980b9; }}
.stat-card .label {{ font-size: 0.85em; color: #666; }}
#tree-container {{ background: #fff; border: 1px solid #ddd; border-radius: 5px; padding: 10px; min-height: 400px; }}
.fallback-tree {{ font-family: monospace; white-space: pre; font-size: 0.8em; background: #f8f9fa; padding: 1em; overflow-x: auto; }}
</style></head>
<body>
<h1>🌲 SNP 系统发育分析报告</h1>
<p>生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M")}</p>

<div class="stats-box">
<div class="stat-card"><div class="value">{_esc(n_samples)}</div><div class="label">样本数</div></div>
<div class="stat-card"><div class="value">{n_sites:,}</div><div class="label">SNP 位点数</div></div>
<div class="stat-card"><div class="value">{missing * 100:.1f}%</div><div class="label">缺失率</div></div>
<div class="stat-card"><div class="value">{len(distances)}</div><div class="label">比较对数</div></div>
</div>

<h2>🌳 系统发育树 (Maximum Likelihood, GTR+UFBoot1000)</h2>
{tree_block}

<h2>📊 SNP 距离矩阵</h2>
<table>
{heatmap_rows}
</table>

</body></html>"""

    _atomic_write_text(output_path, html_doc)


def _thresholds_html(thresholds: dict[str, object]) -> str:
    """Render the ``thresholds_applied`` audit-trail block (empty if absent)."""
    if not thresholds:
        return ""
    items = "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in thresholds.items())
    return f'<div class="cgmlst-thresholds"><h3>Applied thresholds</h3><dl>{items}</dl></div>'


def generate_cgmlst_cohort_html(cgmlst_summary: dict, output_path: Path) -> None:
    """Render the cgMLST cohort tree + allele-distance heatmap HTML."""
    newick = cgmlst_summary.get("tree_newick") or ""
    scheme = cgmlst_summary.get("scheme") or "N/A"
    n_loci = _safe_int(cgmlst_summary.get("n_loci"), 0)
    raw_n_samples = cgmlst_summary.get("n_samples")
    n_samples: object = (
        0
        if raw_n_samples is None
        or isinstance(raw_n_samples, bool)
        or (isinstance(raw_n_samples, float) and not math.isfinite(raw_n_samples))
        else raw_n_samples
    )
    missing = _safe_float_metric(cgmlst_summary.get("missing_rate"), 0.0)
    raw_samples = cgmlst_summary.get("samples")
    samples = raw_samples if isinstance(raw_samples, list) else []
    raw_distances = cgmlst_summary.get("allele_distances")
    distances = raw_distances if isinstance(raw_distances, dict) else {}
    group = cgmlst_summary.get("group") or "cohort"
    organism = cgmlst_summary.get("organism") or ""
    raw_thresholds = cgmlst_summary.get("thresholds_applied")
    thresholds = raw_thresholds if isinstance(raw_thresholds, dict) else {}

    int_distances: dict[str, int] = {}
    for k, v in distances.items():
        if v is None or isinstance(v, bool):
            continue
        if isinstance(v, float) and not math.isfinite(v):
            continue
        try:
            int_distances[str(k)] = int(v)
        except (TypeError, ValueError, OverflowError):
            continue

    heatmap_rows = _distance_heatmap_html(samples, int_distances)
    tree_block = _phylotree_block_html(
        container_id="cgmlst-tree-container",
        fallback_id="cgmlst-fallback",
        newick=newick,
    )
    thresholds_block = _thresholds_html(thresholds)
    title_organism = f" ({organism})" if organism else ""

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>cgMLST 等位基因距离分析报告 [{_esc(group)}]</title>
<style>
body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif; max-width: 1100px; margin: 2em auto; padding: 0 1em; color: #333; }}
h1 {{ color: #1a5276; border-bottom: 3px solid #2980b9; padding-bottom: 0.3em; }}
h2 {{ color: #2874a6; margin-top: 1.5em; }}
h3 {{ color: #2e86c1; }}
table {{ border-collapse: collapse; width: 100%; margin: 0.5em 0; font-size: 0.85em; }}
th, td {{ border: 1px solid #ddd; padding: 4px 8px; text-align: left; }}
th {{ background: #ebf5fb; }}
td.label {{ font-weight: bold; background: #f8f9fa; }}
.stats-box {{ display: flex; gap: 20px; margin: 1em 0; flex-wrap: wrap; }}
.stat-card {{ background: #ebf5fb; padding: 12px 24px; border-radius: 8px; text-align: center; }}
.stat-card .value {{ font-size: 1.8em; font-weight: bold; color: #2980b9; }}
.stat-card .label {{ font-size: 0.85em; color: #666; }}
#cgmlst-tree-container {{ background: #fff; border: 1px solid #ddd; border-radius: 5px; padding: 10px; min-height: 400px; }}
.fallback-tree {{ font-family: monospace; white-space: pre; font-size: 0.8em; background: #f8f9fa; padding: 1em; overflow-x: auto; }}
.cgmlst-thresholds dl {{ display: grid; grid-template-columns: maxcontent 1fr; gap: 4px 12px; margin: 0.5em 0; }}
.cgmlst-thresholds dt {{ font-weight: bold; color: #555; }}
.cgmlst-thresholds dd {{ margin: 0; }}
</style></head>
<body>
<h1>🧭 cgMLST 等位基因距离分析报告 [{_esc(group)}]{_esc(title_organism)}</h1>
<p>生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M")}</p>

<div class="stats-box">
<div class="stat-card"><div class="value">{_esc(scheme)}</div><div class="label">Scheme</div></div>
<div class="stat-card"><div class="value">{n_loci:,}</div><div class="label">Loci</div></div>
<div class="stat-card"><div class="value">{_esc(n_samples)}</div><div class="label">样本数</div></div>
<div class="stat-card"><div class="value">{missing * 100:.1f}%</div><div class="label">缺失率</div></div>
<div class="stat-card"><div class="value">{len(int_distances)}</div><div class="label">比较对数</div></div>
</div>

<h2>🌳 cgMLST 树 (Hamming allele distance, MST/NJ)</h2>
{tree_block}

<h2>📊 等位基因距离矩阵 (Allele Distance Heatmap)</h2>
<table>
{heatmap_rows}
</table>

{thresholds_block}

</body></html>"""

    _atomic_write_text(output_path, html_doc)


def _render_one_cgmlst_cohort(
    group: str,
    emit_pdf: bool = False,
    *,
    results_dir: Path,
    emit_pdf_fn: Callable[[Path], None] | None = None,
) -> int:
    """Render a single cgMLST cohort report. Returns 0 ok / 1 if summary missing."""
    safe_group = _validate_path_segment(group, "group")
    cgmlst_root = (results_dir / "cgmlst").resolve()
    summary_path = (results_dir / "cgmlst" / safe_group / "cgmlst_summary.json").resolve()
    if not summary_path.is_relative_to(cgmlst_root):
        raise ValueError(f"group escapes cgmlst directory: {group!r}")
    if not summary_path.exists():
        print(
            f"  ✗ {summary_path} not found. Run cgmlst_summary rule first "
            "(workflows/bacmap/rules/cgmlst.smk)."
        )
        return 1
    cgmlst_summary = json.loads(summary_path.read_text())
    output = results_dir / "cgmlst" / safe_group / "cohort_report.html"
    generate_cgmlst_cohort_html(cgmlst_summary, output)
    print(f"  ✅ cgMLST cohort report [{safe_group}]: {output}")
    if emit_pdf and emit_pdf_fn is not None:
        emit_pdf_fn(output)
    return 0


def _render_cgmlst_cohort_groups(
    group: str,
    emit_pdf: bool = False,
    *,
    results_dir: Path,
    emit_pdf_fn: Callable[[Path], None] | None = None,
) -> int:
    """Render one cgMLST cohort group, or all of them when ``group == "all"``."""
    if group == "all":
        cgmlst_dir = results_dir / "cgmlst"
        if not cgmlst_dir.exists():
            print(
                f"  ✗ {cgmlst_dir} not found. Run cgmlst_summary rule first "
                "(workflows/bacmap/rules/cgmlst.smk)."
            )
            return 1
        group_dirs = sorted(
            d
            for d in cgmlst_dir.iterdir()
            if d.is_dir() and (d / "cgmlst_summary.json").exists()
        )
        if not group_dirs:
            print(f"  ✗ No cgMLST cohort summaries found in {cgmlst_dir}")
            return 1
        rendered = 0
        for group_dir in group_dirs:
            if (
                _render_one_cgmlst_cohort(
                    group_dir.name,
                    emit_pdf=emit_pdf,
                    results_dir=results_dir,
                    emit_pdf_fn=emit_pdf_fn,
                )
                == 0
            ):
                rendered += 1
        return 0 if rendered > 0 else 1

    return _render_one_cgmlst_cohort(
        group,
        emit_pdf=emit_pdf,
        results_dir=results_dir,
        emit_pdf_fn=emit_pdf_fn,
    )
