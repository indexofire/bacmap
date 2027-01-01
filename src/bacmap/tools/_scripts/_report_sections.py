"""Per-sample HTML report section renderers (cgMLST, NLI, panels, QUAST, PAI, annotation, diagnostics)."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bacmap.config import REF_DIR
from bacmap.core.analysis.assembly_qc import quast_metrics
from bacmap.core.analysis.cgmlst_projection import (
    ProjectionResult,
    Verdict,
    load_thresholds_from_config,
    project_sample,
)
from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.utils import parse_cgmlst_profile
from bacmap.tools._scripts._report_primitives import (
    _PANEL_LABELS,
    _TYPING_LABELS,
    _arc_path,
    _bar_chart,
    _class_counts,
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
    _row,
    _safe_float_metric,
    _safe_int,
    _stat_strip,
)


def _load_reference_profiles(
    scheme: str, *, ref_dir: Path = REF_DIR
) -> list[CgmlstProfile]:
    from bacmap.core.analysis.cgmlst_reference import (
        load_reference_profiles as _load_ref,
    )

    profiles = _load_ref(scheme, ref_dir=ref_dir)
    return profiles or []


def _load_top_n_from_config(config_path: Path) -> int:
    try:
        import yaml
    except ImportError:
        return 10
    try:
        loaded = yaml.safe_load(config_path.read_text()) or {}
    except (OSError, ValueError):
        return 10
    cfg: dict[str, object] = loaded if isinstance(loaded, dict) else {}
    projection = cfg.get("cgmlst", {})
    if not isinstance(projection, dict):
        return 10
    nested = projection.get("projection", {})
    if not isinstance(nested, dict):
        return 10
    value = nested.get("top_n")
    return int(value) if isinstance(value, int) and value > 0 else 10


def _compute_projection(
    profile: CgmlstProfile,
    species: str,
    *,
    serotype: str = "",
    reference: list[CgmlstProfile] | None = None,
    config_path: Path,
    load_ref_fn: Callable[[str], list[CgmlstProfile]] = _load_reference_profiles,
    load_thresholds_fn: Callable[..., Any] = load_thresholds_from_config,
    project_sample_fn: Callable[..., ProjectionResult] = project_sample,
) -> ProjectionResult | None:
    if not species or profile.n_total == 0 or not profile.scheme:
        return None
    ref_profiles = (
        reference if reference is not None else load_ref_fn(profile.scheme)
    )
    if not ref_profiles:
        return None
    try:
        thresholds = load_thresholds_fn(config_path, species)
        top_n = _load_top_n_from_config(config_path)
    except (ValueError, RuntimeError, OSError):
        return None
    try:
        return project_sample_fn(
            profile,
            ref_profiles,
            thresholds,
            species=species,
            serotype=serotype,
            top_n=top_n,
        )
    except ValueError:
        return None


def _verdict_badge_html(verdict: Verdict) -> str:
    label = _esc(str(verdict).upper())
    verdict_cls = _esc(verdict)
    return f'<div class="cgmlst-verdict-badge cgmlst-verdict-{verdict_cls}">{label}</div>'


def _cgmlst_nearest_table(projection: ProjectionResult) -> str:
    if not projection.nearest:
        return ""
    rows = "".join(
        f'<tr><td>{i + 1}</td><td>{_esc(m.sample_id)}</td><td class="dist">{_esc(m.distance)}</td></tr>'
        for i, m in enumerate(projection.nearest)
    )
    return f"""
    <h3>Top {len(projection.nearest)} nearest references</h3>
    <table class="cgmlst-nearest">
    <tr><th>#</th><th>Reference</th><th>Allele distance</th></tr>
    {rows}</table>"""


def _cgmlst_caveats_html(caveats: list[str]) -> str:
    if not caveats:
        return ""
    items = "".join(f"<li>{_esc(c)}</li>" for c in caveats)
    return f'<div class="cgmlst-caveats"><strong>Caveats:</strong><ul>{items}</ul></div>'


def _render_cgmlst_section(
    sample_id: str,
    summary: dict,
    *,
    results_dir: Path,
    config_path: Path,
    load_ref_fn: Callable[[str], list[CgmlstProfile]] = _load_reference_profiles,
    load_thresholds_fn: Callable[..., Any] = load_thresholds_from_config,
    project_sample_fn: Callable[..., ProjectionResult] = project_sample,
) -> str:
    cgmlst_path = results_dir / sample_id / "typing" / "cgmlst.json"
    if not cgmlst_path.is_file():
        cgmlst_path = results_dir / sample_id / "typing" / "cgmlst.tsv"
    if not cgmlst_path.is_file():
        return ""

    try:
        profile = parse_cgmlst_profile(cgmlst_path.read_text())
    except (ValueError, OSError):
        return ""

    if not profile.scheme or profile.n_total == 0:
        return ""

    species = _extract_species(summary)
    serotype = _extract_serotype(summary)
    reference = load_ref_fn(profile.scheme) if species else []
    projection = (
        _compute_projection(
            profile,
            species,
            serotype=serotype,
            reference=reference,
            config_path=config_path,
            load_ref_fn=load_ref_fn,
            load_thresholds_fn=load_thresholds_fn,
            project_sample_fn=project_sample_fn,
        )
        if species and reference
        else None
    )

    missing = profile.n_total - profile.n_called
    missing_rate = (missing / profile.n_total * 100) if profile.n_total else 0.0
    called_pct = (profile.n_called / profile.n_total * 100) if profile.n_total else 0.0

    badge_html = ""
    nearest_html = ""
    caveats: list[str] = []
    projection_rows = ""

    if projection is not None:
        badge_html = _verdict_badge_html(projection.verdict)
        caveats = list(projection.caveats)
        nearest_html = _cgmlst_nearest_table(projection)
        if projection.nearest:
            top = projection.nearest[0]
            projection_rows = (
                f"{_row('Nearest reference', f'{top.sample_id} (distance {top.distance})')}"
                f"{_row('Comparable loci (nearest)', str(projection.n_comparable_loci))}"
            )
        else:
            projection_rows = _row("Nearest reference", "—")
    else:
        badge_html = _verdict_badge_html(Verdict.UNDETERMINED)
        if species and not reference:
            caveats.append(
                f"no reference library at data/reference/cgmlst/{profile.scheme}/; "
                "projection skipped"
            )
        elif species:
            caveats.append(
                f"no cgMLST thresholds configured for species {species!r}; projection skipped"
            )
        else:
            caveats.append("species undetermined; projection skipped")

    loci_rows = (
        f"{_row('Scheme', profile.scheme)}"
        f"{_row('Total loci', str(profile.n_total))}"
        f"{_row('Called', f'{profile.n_called} ({called_pct:.1f}%)')}"
        f"{_row('Missing rate', f'{missing_rate:.2f}%')}"
    )
    if profile.novel_loci:
        loci_rows += _row("Novel loci", str(len(profile.novel_loci)))
    if profile.ambiguous_loci:
        loci_rows += _row("Ambiguous loci", str(len(profile.ambiguous_loci)))
    if profile.missing_loci:
        loci_rows += _row("Missing loci", str(len(profile.missing_loci)))

    return f"""
    <h2>🧭 cgMLST 溯源 (Trace-back)</h2>
    {badge_html}
    <table>
    {loci_rows}
    {projection_rows}
    </table>
    {nearest_html}
    {_cgmlst_caveats_html(caveats)}"""


def _render_nli_section(sample_id: str, *, nli_db_path: Path) -> str:
    """AI 解读 + NLI 自检（有持久化解读文本或人审标记时展示）。"""
    from bacmap.core.verify.nli_reflector import latest_review_flag

    flag = latest_review_flag(nli_db_path, sample_id)
    if not flag:
        return ""

    text = str(flag.get("interpretation_text") or "").strip()
    needs_review = bool(flag.get("needs_human_review"))
    if not text and not needs_review:
        return ""

    paragraphs = "".join(
        f"<p>{html.escape(chunk.strip())}</p>"
        for chunk in text.split("\n\n")
        if chunk.strip()
    )
    claims = flag.get("contradicted_claims", [])
    claim_rows = "".join(
        f"<tr><td>{html.escape(str(c.get('claim_type', '')))}</td>"
        f"<td>{html.escape(str(c.get('value', '')))}"
        f"{'（否定式）' if c.get('negated') else ''}</td>"
        f"<td>{html.escape(str(c.get('evidence', '')))}</td></tr>"
        for c in claims
    )
    verdict = "需要人工审核" if needs_review else "已通过 NLI 自检"
    verdict_cls = "badge--fail" if needs_review else "badge--ok"
    raw_rate = flag.get("contradiction_rate")
    try:
        rate_val = (
            float(raw_rate)
            if raw_rate is not None and not isinstance(raw_rate, bool)
            else None
        )
    except (TypeError, ValueError):
        rate_val = None
    rate_str = (
        f"{rate_val:.2f}"
        if (rate_val is not None and math.isfinite(rate_val))
        else "—"
    )
    return f"""
<h2>AI 解读与 NLI 自检</h2>
<p><span class="badge {verdict_cls}">{verdict}</span></p>
<div class="ai-text">{paragraphs}</div>
<table>
<tr><th>指标</th><th>值</th></tr>
{_row("矛盾率", f"{rate_str}（阈值 {flag.get('threshold', '—')}）")}
{_row("可验证 claims", flag.get("verifiable_count", "—"))}
{_row("佐证 claims", flag.get("corroborated_count", "—"))}
{_row("审计时间", flag.get("timestamp", "—"))}
</table>
{f'<p class="muted">以下 AI 解读中的 claims 与管线事实矛盾，请人工核对：</p><table><tr><th>Claim 类型</th><th>内容</th><th>事实依据</th></tr>{claim_rows}</table>' if claims else ''}
"""


def _panel_failure_error(steps: dict, kind: str) -> str:
    """Extract recorded failure detail for a gspec panel from summary steps."""
    panels = steps.get("panels")
    if isinstance(panels, dict):
        panel_status = panels.get("panel_status")
        if isinstance(panel_status, dict):
            st = panel_status.get(kind)
            if isinstance(st, dict) and str(st.get("status") or "").lower() == "failed":
                return str(st.get("error") or "筛查执行失败")
        databases = panels.get("databases")
        if isinstance(databases, dict):
            entry = databases.get(kind)
            if isinstance(entry, dict) and str(entry.get("status") or "").lower() == "failed":
                return str(entry.get("error") or "筛查执行失败")
    amr = steps.get("amr")
    if isinstance(amr, dict):
        amr_ps = amr.get("panel_status")
        if isinstance(amr_ps, dict):
            st = amr_ps.get(kind)
            if isinstance(st, dict) and str(st.get("status") or "").lower() == "failed":
                return str(st.get("error") or "筛查执行失败")
    return ""


def _load_panel_hits(sample_dir: Path, steps: dict, kind: str) -> tuple[list[dict], str]:
    """Load gspec screen hits without crashing report generation on corrupt/error panels."""
    from bacmap.core.utils import GspecReportError, load_screen_hits

    recorded_err = _panel_failure_error(steps, kind)
    try:
        hits = load_screen_hits(sample_dir, kind)
    except (GspecReportError, OSError, UnicodeError) as exc:
        return [], recorded_err or str(exc)
    return hits, recorded_err


def _panel_error_banner(error: str) -> str:
    if not error:
        return ""
    return f'<p class="fail">⚠ 筛查失败：{_esc(error)}（不可视为未检出，请复核日志）</p>'


def _render_amr_section(genes: list[dict], *, error: str = "") -> str:
    banner = _panel_error_banner(error)
    if error and not genes:
        return f"\n<h2>耐药基因（CARD）</h2>\n{banner}\n"
    classes = _class_counts(genes)
    top = sorted(
        genes, key=lambda g: _num(g.get("%IDENTITY", 0)), reverse=True
    )[:10]
    top_rows = [(str(g.get("GENE", "?")), _num(g.get("%IDENTITY", 0))) for g in top]
    return f"""
<h2>耐药基因（CARD）</h2>
{banner}
<div class="chart-grid">
  <div class="chart-card"><h3>耐药类别分布</h3>{_bar_chart(classes)}</div>
  <div class="chart-card"><h3>高置信基因（%Identity）</h3>{_bar_chart(top_rows, "%")}</div>
</div>
{_gene_table(genes, "CARD AMR Genes", value_key="%COVERAGE", value_label="%Coverage")}
"""


def _render_vf_section(genes: list[dict], *, error: str = "") -> str:
    banner = _panel_error_banner(error)
    if error and not genes:
        return f"\n<h2>毒力基因（VFDB）</h2>\n{banner}\n"
    top = sorted(
        genes, key=lambda g: _num(g.get("%IDENTITY", 0)), reverse=True
    )[:10]
    top_rows = [(str(g.get("GENE", "?")), _num(g.get("%IDENTITY", 0))) for g in top]
    return f"""
<h2>毒力基因（VFDB）</h2>
{banner}
<div class="chart-grid">
  <div class="chart-card"><h3>高置信毒力基因（%Identity）</h3>{_bar_chart(top_rows, "%")}</div>
</div>
{_gene_table(genes, "VFDB Virulence Genes", value_key="%COVERAGE", value_label="%Coverage")}
"""


def _render_plasmid_section(genes: list[dict], *, error: str = "") -> str:
    banner = _panel_error_banner(error)
    if error and not genes:
        return f"\n<h2>质粒复制子（PlasmidFinder）</h2>\n{banner}\n"
    return f"""
<h2>质粒复制子（PlasmidFinder）</h2>
{banner}
{_gene_table(genes, "PlasmidFinder", value_key="%COVERAGE", value_label="%Coverage")}
"""


def _render_typing_panels_section(steps: dict) -> str:
    """物种特异分型/毒素库（gspec typing.json）→ 报告表格。"""
    typing = steps.get("gspec_typing")
    if not isinstance(typing, dict):
        return ""
    databases = typing.get("databases")
    if not isinstance(databases, dict):
        return ""
    rows: list[str] = []
    for name, raw in databases.items():
        if not isinstance(raw, dict):
            continue
        label = _TYPING_LABELS.get(str(name), str(name))
        schemes = raw.get("schemes")
        phenotypes = (
            [str(value) for value in schemes.values() if value]
            if isinstance(schemes, dict)
            else []
        )
        genes = raw.get("genes")
        genes = [str(gene) for gene in genes] if isinstance(genes, list) else []
        raw_loci = raw.get("loci")
        loci_list = (
            [item for item in raw_loci if isinstance(item, dict)]
            if isinstance(raw_loci, list)
            else []
        )
        loci_names: list[str] = []
        for item in loci_list:
            token = str(item.get("type") or item.get("locus") or "").strip()
            if token and token not in loci_names:
                loci_names.append(token)
        phenotype = str(raw.get("phenotype") or (phenotypes[0] if phenotypes else ""))
        if not phenotype and loci_names:
            phenotype = ", ".join(loci_names[:6]) + ("…" if len(loci_names) > 6 else "")
        if not phenotype and genes:
            phenotype = ", ".join(genes[:8]) + ("…" if len(genes) > 8 else "")
        if not phenotype:
            phenotype = str(raw.get("status") or "—")
        raw_loci_count = _safe_int(raw.get("loci_count"), -1)
        loci_count = raw_loci_count if raw_loci_count > 0 else len(loci_list)
        count_cell = (
            f"{loci_count} 位点"
            if raw.get("kind") == "cluster" and not genes
            else str(len(genes))
        )
        rows.append(
            f'<tr><td>{html.escape(label)} <span class="muted mono">{html.escape(str(name))}</span></td>'
            f"<td>{html.escape(phenotype)}</td>"
            f'<td class="mono">{html.escape(count_cell)}</td></tr>'
        )
    if not rows:
        return ""
    return f"""
<h2>分型与毒素</h2>
<table>
<tr><th>数据库</th><th>结论</th><th>命中基因数</th></tr>
{''.join(rows)}
</table>
"""


def _render_extra_panels_section(steps: dict) -> str:
    """通用面板中除 CARD/VFDB/PlasmidFinder 外的库：计数 + 命中基因。"""
    panels = steps.get("panels")
    if not isinstance(panels, dict):
        return ""
    databases = panels.get("databases")
    if not isinstance(databases, dict):
        return ""
    rows: list[str] = []
    for name, label in _PANEL_LABELS.items():
        entry = databases.get(name)
        if not isinstance(entry, dict):
            continue
        panel_err = _panel_failure_error(steps, name)
        if panel_err:
            rows.append(
                f'<tr><td>{html.escape(label)}</td><td class="fail">失败</td>'
                f'<td class="fail">{html.escape(panel_err)}</td></tr>'
            )
            continue
        hits = entry.get("hits")
        hits = hits if isinstance(hits, list) else []
        genes = sorted(
            {
                str(hit.get("GENE", ""))
                for hit in hits
                if isinstance(hit, dict) and hit.get("GENE")
            }
        )
        gene_text = ", ".join(genes[:12]) + ("…" if len(genes) > 12 else "")
        rows.append(
            f'<tr><td>{html.escape(label)}</td><td class="mono">{len(hits)}</td>'
            f'<td class="mono">{html.escape(gene_text or "—")}</td></tr>'
        )
    if not rows:
        return ""
    return f"""
<h2>扩展筛查面板</h2>
<table>
<tr><th>数据库</th><th>命中数</th><th>基因</th></tr>
{''.join(rows)}
</table>
"""


def _render_quast_section(text: str, contig_stats: dict | None = None) -> str:
    """QUAST 组装质控的可视化渲染（纯 CSS 条形图 + 指标卡 + seqkit 分布）。"""
    metrics = quast_metrics(text)
    if not metrics and not (isinstance(contig_stats, dict) and contig_stats):
        return ""
    total = _num(metrics.get("Total length"))
    contigs = _num(metrics.get("# contigs"))
    largest = _num(metrics.get("Largest contig"))
    n50, n90 = _num(metrics.get("N50")), _num(metrics.get("N90"))
    l50, l90 = metrics.get("L50", "—"), metrics.get("L90", "—")
    count_rows = _quast_threshold_rows(metrics, "# contigs")
    len_rows = {
        threshold: _num(value)
        for threshold, _label, value in _quast_threshold_rows(metrics, "Total length")
    }

    hint_1kb = next(
        (
            f"≥{label[1:].split()[0].replace(',', '')}: {value:g}"
            for t, label, value in count_rows
            if t == 1000
        ),
        "",
    )
    items: list[tuple[str, str, str]] = [
        ("总长度", _fmt_bp(metrics.get("Total length")), "组装碱基总量"),
        ("Contigs", f"{contigs:g}", (f"{hint_1kb} " if hint_1kb else "") + "条序列"),
        (
            "最大 contig",
            _fmt_bp(largest),
            f"占总长 {largest / total * 100:.1f}%" if total > 0 else "—",
        ),
        ("N50", _fmt_bp(n50), f"{l50} 条 contig 覆盖 50%"),
        ("N90", _fmt_bp(n90), f"{l90} 条 contig 覆盖 90%"),
        ("auN", _fmt_bp(metrics.get("auN")), "面积加权连续性"),
        ("GC", f"{metrics.get('GC (%)', '—')}%", "鸟嘌呤 + 胞嘧啶占比"),
        ("N's / 100 kbp", metrics.get("# N's per 100 kbp", "—"), "未知碱基密度"),
    ]

    continuity_rows = [
        (
            label,
            value,
            f"{_fmt_bp(value)} · {value / total * 100:.1f}%"
            if total > 0
            else _fmt_bp(value),
        )
        for label, key in (
            ("最大 contig", "Largest contig"),
            ("auN", "auN"),
            ("N50", "N50"),
            ("N90", "N90"),
        )
        for value in [_num(metrics.get(key))]
        if value > 0
    ]
    continuity = _quast_bars(continuity_rows, largest)

    max_count = max((value for _t, _l, value in count_rows), default=0)
    profile_rows = []
    for threshold, label, count in count_rows:
        shown = f"{count:g} 条"
        length_at = len_rows.get(threshold)
        if total > 0 and length_at:
            shown += f" · {length_at / total * 100:.1f}% 长度"
        profile_rows.append((label, count, shown))
    profile = _quast_bars(profile_rows, max_count)

    stats = contig_stats if isinstance(contig_stats, dict) else {}
    extra = ""
    length_bins = stats.get("length_bins")
    if isinstance(length_bins, list):
        rows = [
            (
                str(bucket.get("label", "")),
                float(cnt),
                f"{cnt} 条 · {_fmt_bp(bucket.get('bp'))}",
            )
            for bucket in length_bins
            if isinstance(bucket, dict)
            and (cnt := _safe_int(bucket.get("count"), 0)) > 0
        ]
        if rows:
            extra += (
                '<div class="chart-card"><h3>Contig 长度分布</h3>'
                '<p class="muted" style="margin:0 0 10px;font-size:11px;">'
                "按 contig 长度分箱（seqkit 含 &lt;500 bp，故与 QUAST 的 ≥500 bp 计数略有差异）；数量集中在短箱说明组装碎片化。</p>"
                + _quast_bars(rows, max(row[1] for row in rows))
                + "</div>"
            )
    gc_bins = stats.get("gc_bins")
    if isinstance(gc_bins, list):
        rows = [
            (
                str(bucket.get("label", "")),
                float(cnt),
                f"{cnt} 条 · {_fmt_bp(bucket.get('bp'))}",
            )
            for bucket in gc_bins
            if isinstance(bucket, dict)
            and (cnt := _safe_int(bucket.get("count"), 0)) > 0
        ]
        if rows:
            extra += (
                '<div class="chart-card"><h3>GC 分布（按 contig）</h3>'
                '<p class="muted" style="margin:0 0 10px;font-size:11px;">'
                "单 contig GC 偏离整体（污染/拼装异常）会在尾部分箱显现。</p>"
                + _quast_bars(rows, max(row[1] for row in rows))
                + "</div>"
            )
    nx = stats.get("nx")
    if isinstance(nx, list) and nx:
        extra += (
            '<div class="chart-card"><h3>Nx 曲线（累计长度）</h3>'
            '<p class="muted" style="margin:0 0 10px;font-size:11px;">'
            "横轴为累计长度百分比，纵轴为该比例下的 contig 长度；曲线越陡、N50 越高越好。</p>"
            + _nx_svg(nx)
            + "</div>"
        )
    top = stats.get("top_contigs")
    if isinstance(top, list) and top:
        top_rows = "".join(
            "<tr><td><code>"
            + html.escape(str(item.get("name", "")))
            + "</code></td><td>"
            + html.escape(_fmt_bp(item.get("length")))
            + "</td><td>"
            + (f"{_esc(item.get('gc'))}%" if item.get("gc") is not None else "—")
            + "</td></tr>"
            for item in top
            if isinstance(item, dict)
        )
        extra += (
            "<h3>最长 contig</h3>"
            "<table><tr><th>Contig</th><th>长度</th><th>GC</th></tr>"
            + top_rows
            + "</table>"
        )

    return (
        "<h2>组装质控</h2>"
        + _stat_strip(items)
        + '<div class="chart-grid">'
        + '<div class="chart-card"><h3>组装连续性（相对总长度）</h3>'
        + '<p class="muted" style="margin:0 0 10px;font-size:11px;">条越长连续性越好；N50/N90 越接近最大 contig，组装越接近完成图。</p>'
        + continuity
        + "</div>"
        + '<div class="chart-card"><h3>片段化剖面（按长度阈值）</h3>'
        + '<p class="muted" style="margin:0 0 10px;font-size:11px;">各长度阈值下的 contig 数与长度占比；阈值升高时数量骤降说明序列集中在少数长 contig。</p>'
        + profile
        + "</div>"
        + "</div>"
        + '<div class="chart-grid">'
        + extra
        + "</div>"
        + '<details class="gene-details"><summary>原始 QUAST 汇总数据</summary>'
        + f'<pre class="quast">{html.escape(text)}</pre></details>'
    )


def _render_assembly_qc_section(
    summary: dict, sample_id: str = "", *, results_dir: Path
) -> str:
    """组装质控（QUAST 汇总 + seqkit 逐 contig）。独立板块，不与注释合并。"""
    steps = summary.get("steps", {})
    quast = steps.get("assembly_quast", "")
    contig_stats = steps.get("assembly_contig_stats", {})
    from bacmap.core.analysis.assembly_qc import is_usable as _assembly_stats_usable
    from bacmap.core.analysis.assembly_qc import load as load_assembly_qc

    if not _assembly_stats_usable(contig_stats) and sample_id:
        contig_stats = load_assembly_qc(results_dir / sample_id)
    if not quast and not contig_stats:
        return ""
    return _render_quast_section(str(quast), contig_stats)


def _render_pai_section(sample_id: str, summary: dict, *, results_dir: Path) -> str:
    """VPAI 结构环（纯内联 SVG）：locus 弧 + 基因存在性刻度 + 位点表。"""
    path = results_dir / sample_id / "gspec" / "vpa_pai_screen.json"
    loci: list[dict] = []
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(document, dict):
            files = document.get("files")
            entry = files[0] if isinstance(files, list) and files else {}
            if isinstance(entry, dict) and isinstance(entry.get("loci"), list):
                loci = [locus for locus in entry["loci"] if isinstance(locus, dict)]
    except (OSError, ValueError):
        loci = []
    if not loci:
        return ""

    size = 520
    cx = cy = size / 2
    r_outer = 198
    r_gene = 150
    gap = min(3.0, 180.0 / len(loci))
    weights = [max(1, len(locus.get("genes") or [])) for locus in loci]
    total_weight = max(1, sum(weights))
    available = 360.0 - gap * len(loci)
    angle = -90.0
    arcs: list[str] = []
    ticks: list[str] = []
    labels: list[str] = []
    table_rows: list[str] = []
    total_genes = 0
    for locus, weight in zip(loci, weights, strict=True):
        span = available * weight / total_weight
        a0, a1 = angle, angle + span
        angle = a1 + gap
        mid = (a0 + a1) / 2
        coverage = _safe_float_metric(locus.get("coverage_pct"), 0.0)
        identity = _safe_float_metric(locus.get("identity_pct"), 0.0)
        color = (
            "var(--ok)"
            if coverage >= 95
            else "var(--warn)"
            if coverage >= 80
            else "var(--fail)"
        )
        name = str(locus.get("label") or locus.get("locus") or "PAI")
        arcs.append(
            f'<path d="{_arc_path(cx, cy, r_outer, a0, a1)}" fill="none"'
            f' stroke="{color}" stroke-width="12" stroke-linecap="butt">'
            f"<title>{html.escape(name)} · coverage {coverage:.1f}%</title></path>"
        )
        genes = [g for g in (locus.get("genes") or []) if isinstance(g, dict)]
        total_genes += len(genes)
        for index, gene in enumerate(genes):
            ga = a0 + ((index + 0.5) / max(1, len(genes))) * span
            x1, y1 = _polar(cx, cy, r_gene, ga)
            x2, y2 = _polar(cx, cy, r_gene - 17, ga)
            verdict = str(gene.get("verdict") or "absent")
            tick_color = {
                "present": "var(--ok)",
                "partial": "var(--warn)",
            }.get(verdict, "var(--fail)")
            ticks.append(
                f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}"'
                f' stroke="{tick_color}" stroke-width="2.2" stroke-linecap="round">'
                f"<title>{html.escape(str(gene.get('gene_id', '')))} · {html.escape(verdict)}</title></line>"
            )
        lx, ly = _polar(cx, cy, r_outer + 26, mid)
        labels.append(
            f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="middle"'
            ' font-size="11" fill="var(--text-2)">'
            f"{html.escape(name)}</text>"
        )
        present = sum(1 for gene in genes if gene.get("verdict") == "present")
        partial = sum(1 for gene in genes if gene.get("verdict") == "partial")
        missing = max(0, len(genes) - present - partial)
        table_rows.append(
            "<tr>"
            f"<td><strong>{html.escape(name)}</strong></td>"
            f'<td class="mono">{coverage:.1f}%</td>'
            f'<td class="mono">{identity:.1f}%</td>'
            f'<td class="mono">{len(genes)}</td>'
            f'<td class="mono">{present}</td>'
            f'<td class="mono">{partial}</td>'
            f'<td class="mono">{missing}</td>'
            "</tr>"
        )

    svg = (
        f'<svg class="pai-circos" viewBox="0 0 {size} {size}" role="img"'
        f' aria-label="VPAI 位点结构环（{len(loci)} 个位点，{total_genes} 个基因）"'
        ' style="width:100%;max-width:560px;height:auto;display:block;margin:0 auto">'
        f'{"".join(arcs)}{"".join(ticks)}{"".join(labels)}'
        f'<text x="{cx}" y="{cy - 4}" text-anchor="middle" font-size="20"'
        ' font-weight="600" fill="var(--text-1)">VPAI</text>'
        f'<text x="{cx}" y="{cy + 18}" text-anchor="middle" font-size="11"'
        f' fill="var(--text-3)">{len(loci)} 个位点 · {total_genes} 个基因</text>'
        "</svg>"
    )
    return (
        "<h2>PAI 结构（VPAI）</h2>"
        '<p class="muted" style="margin:0 0 10px;font-size:11px;">'
        "外环为 PAI 位点（颜色=覆盖率），内圈刻度为基因存在性；弧长按基因数，"
        "不代表染色体坐标。</p>"
        + svg
        + '<div class="pai-legend">'
        '<span><i style="background:var(--ok)"></i>present</span>'
        '<span><i style="background:var(--warn)"></i>partial</span>'
        '<span><i style="background:var(--fail)"></i>absent</span>'
        "</div>"
        + "<h3>PAI 位点</h3>"
        + "<table><tr><th>Locus</th><th>Coverage</th><th>Identity</th>"
        "<th>Genes</th><th>Present</th><th>Partial</th><th>Missing</th></tr>"
        + "".join(table_rows)
        + "</table>"
    )


def _render_annotation_section(summary: dict) -> str:
    """基因组注释（Bakta / eggNOG-mapper）。独立板块。"""
    steps = summary.get("steps", {})
    ann = steps.get("annotation", {})
    if not (isinstance(ann, dict) and ann):
        return ""

    status = ann.get("status", "ok")
    rate_raw = _safe_float_metric(ann.get("annotation_rate"), 0.0)
    rate_pct = rate_raw * 100 if rate_raw <= 1 else rate_raw
    parts: list[str] = ["<h2>基因组注释</h2>"]
    parts.append(
        "<table>"
        + _row("注释状态", status)
        + _row("CDS 总数", ann.get("total_CDS", "—"))
        + _row("已注释 CDS", ann.get("annotated_CDS", "—"))
        + _row("注释率", f"{rate_pct:.1f}%")
        + "</table>"
    )
    bakta = ann.get("bakta", {})
    if isinstance(bakta, dict) and bakta:
        rows = "".join(
            f"<tr><td>{html.escape(str(k))}</td><td>{html.escape(str(v))}</td></tr>"
            for k, v in bakta.items()
        )
        parts.append(
            f"<h3>Bakta 特征计数</h3><table><tr><th>类型</th><th>数量</th></tr>{rows}</table>"
        )
        parts.append(
            '<div class="chart-card"><h3>Bakta 特征分布</h3>'
            + _bar_chart([(str(k), _num(v)) for k, v in bakta.items()])
            + "</div>"
        )
    egg = ann.get("eggnog", {})
    if isinstance(egg, dict) and egg:
        cog = egg.get("cog_category_counts", {})
        cog_text = (
            ", ".join(f"{k}:{v}" for k, v in cog.items()) if isinstance(cog, dict) else "—"
        )
        cog_bars = (
            _bar_chart([(str(k), _num(v)) for k, v in cog.items()])
            if isinstance(cog, dict)
            else ""
        )
        parts.append(
            "<table>"
            + _row("eggNOG 查询", egg.get("queries", "—"))
            + _row("eggNOG 已注释", egg.get("annotated", "—"))
            + _row("COG 分类", cog_text or "—")
            + _row("GO terms", egg.get("go_term_count", "—"))
            + _row("KEGG KO", egg.get("kegg_ko_count", "—"))
            + _row("KEGG Pathway", egg.get("kegg_pathway_count", "—"))
            + _row("CAZy", egg.get("cazy_count", "—"))
            + _row("Pfam", egg.get("pfam_count", "—"))
            + "</table>"
        )
        if cog_bars:
            parts.append('<div class="chart-card"><h3>COG 功能分类</h3>' + cog_bars + "</div>")
    top = ann.get("top_genes", [])
    if isinstance(top, list) and top:
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(g.get('gene', '')))}</td>"
            f"<td>{html.escape(str(g.get('product', '')))}</td>"
            f"<td>{html.escape(str(g.get('source', '')))}</td>"
            "</tr>"
            for g in top
            if isinstance(g, dict)
        )
        parts.append(
            "<h3>重点基因（前 20）</h3>"
            "<table><tr><th>基因</th><th>产物</th><th>来源</th></tr>"
            f"{rows}</table>"
        )
    return "\n".join(parts)


def _render_species_diagnostics(steps: dict) -> tuple[str, str, str, str]:
    """Render gside multi-tier diagnostics -> (badge_html, banner_html, basic_rows, evidence_block)."""
    from bacmap.core.analysis.species_modes import extract_species_diagnostics

    sp_step = steps.get("species")
    sp_diag = extract_species_diagnostics(sp_step if isinstance(sp_step, dict) else None)
    badge_html = ""
    banner_html = ""
    basic_rows = ""
    if sp_diag.mode:
        mode_label = (
            f"{sp_diag.mode}（已自动升档）" if sp_diag.escalated else sp_diag.mode
        )
        basic_rows += _row("gside 鉴定模式", mode_label)
    if sp_diag.basis or sp_diag.agreement:
        arb_bits: list[str] = []
        if sp_diag.basis:
            arb_bits.append("采用 " + "+".join(sp_diag.basis))
        if sp_diag.agreement:
            arb_bits.append(f"一致度 {sp_diag.agreement}")
        if sp_diag.scope:
            arb_bits.append(f"范围 {sp_diag.scope}")
        basic_rows += _row("多法仲裁", " · ".join(arb_bits))
    if sp_diag.species_dbs:
        basic_rows += _row("指定 gside 库", ", ".join(sp_diag.species_dbs))
    if sp_diag.conflict_level == "hard_conflict":
        badge_html = ' <span class="badge badge--fail">多法物种冲突</span>'
        banner_html = (
            '<section class="card" style="border-left:3px solid var(--fail);">'
            "<strong>多档位物种鉴定存在跨种硬冲突：已阻断 SKA2 SNV 溯源比对与基线发布，请人工复核。</strong>"
            f'<div class="meta">{_esc(sp_diag.conflict_summary or "")}</div>'
            "</section>"
        )
    elif sp_diag.conflict_level == "complex":
        badge_html = ' <span class="badge badge--warn">近缘复合群歧义</span>'
        banner_html = (
            '<section class="card" style="border-left:3px solid var(--warn);">'
            "<strong>近缘复合群物种提示：多法在复合群内存在歧义，已放行供下游分型基因进一步确证。</strong>"
            f'<div class="meta">{_esc(sp_diag.conflict_summary or sp_diag.ambiguity_reason or "")}</div>'
            "</section>"
        )

    evidence_block = ""
    if (
        len(sp_diag.tier_results) >= 2
        or sp_diag.conflict_level != "none"
        or len(sp_diag.attempts) >= 2
        or bool(sp_diag.species_dbs)
    ):
        tier_rows_html = ""
        for tr in sp_diag.tier_results:
            st_cls = (
                "ok"
                if tr.status == "ok"
                else ("fail" if tr.status == "error" else "muted")
            )
            st_lbl = (
                "已识别"
                if tr.status == "ok"
                else ("错误" if tr.status == "error" else "未定种")
            )
            detail_txt = tr.error or tr.metric or "—"
            tier_rows_html += (
                "<tr>"
                f'<td class="mono">{_esc(tr.tier)}</td>'
                f'<td class="{st_cls}">{_esc(st_lbl)}</td>'
                f'<td>{_esc(tr.species or "Unknown")}</td>'
                f'<td class="mono">{_esc(tr.confidence or "—")}</td>'
                f'<td class="mono">{_esc(tr.database or "—")}</td>'
                f"<td>{_esc(detail_txt)}</td>"
                "</tr>"
            )
        tier_table_html = (
            "<h3>多档位对照结果</h3>"
            "<table>"
            "<tr><th>档位</th><th>状态</th><th>物种判定</th><th>置信度</th><th>数据库</th><th>关键指标 / 诊断</th></tr>"
            f"{tier_rows_html}"
            "</table>"
            if tier_rows_html
            else ""
        )
        alt_html = ""
        if sp_diag.alternatives:
            alt_items = "".join(
                "<li>"
                f'<strong>{_esc(str(alt.get("species") or ""))}</strong>'
                + (
                    f' <span class="mono">({", ".join(_esc(str(m)) for m in alt.get("methods", []))})</span>'
                    if isinstance(alt.get("methods"), list) and alt.get("methods")
                    else ""
                )
                + "</li>"
                for alt in sp_diag.alternatives
            )
            alt_html = f"<h3>复合群候选解释</h3><ul>{alt_items}</ul>"
        att_html = ""
        if len(sp_diag.attempts) >= 2:
            att_rows = "".join(
                "<tr>"
                f'<td class="mono">{_esc(str(att.get("mode") or ""))}</td>'
                f'<td>{_esc(str(att.get("species") or "Unknown"))}</td>'
                f'<td class="mono">{_esc(str(att.get("confidence") or "—"))}</td>'
                f'<td>{_esc(str(att.get("error") or "—"))}</td>'
                "</tr>"
                for att in sp_diag.attempts
            )
            att_html = (
                "<h3>自动升档轨迹</h3>"
                "<table>"
                "<tr><th>尝试模式</th><th>判定结果</th><th>置信度</th><th>备注 / 错误</th></tr>"
                f"{att_rows}"
                "</table>"
            )
        meta_bits: list[str] = []
        if sp_diag.mode:
            meta_bits.append(f'模式 <span class="mono">{_esc(sp_diag.mode)}</span>')
        if sp_diag.basis:
            meta_bits.append(f'采用 <span class="mono">{_esc("+".join(sp_diag.basis))}</span>')
        if sp_diag.supporting:
            meta_bits.append(
                f'支持档位 <span class="mono">{_esc(", ".join(sp_diag.supporting))}</span>'
            )
        if sp_diag.agreement:
            meta_bits.append(f'一致度 <span class="mono">{_esc(sp_diag.agreement)}</span>')
        if sp_diag.species_dbs:
            meta_bits.append(
                f'指定库 <span class="mono">{_esc(", ".join(sp_diag.species_dbs))}</span>'
            )
        evidence_block = (
            '<section class="card" id="species-evidence">'
            "<h2>物种鉴定依据（gside）</h2>"
            + (f'<div class="meta">{" · ".join(meta_bits)}</div>' if meta_bits else "")
            + tier_table_html
            + alt_html
            + att_html
            + "</section>"
        )
    return badge_html, banner_html, basic_rows, evidence_block


def _render_genome_qc_blocks(summary: dict) -> tuple[str, str, str]:
    """Render CheckM2 3-tier QC blocks -> (badge_html, banner_html, basic_rows)."""
    from bacmap.core.analysis.genome_qc import extract_genome_qc_from_summary

    gqc = extract_genome_qc_from_summary(summary)
    if gqc is None or gqc.status not in {"green", "yellow", "red"}:
        return "", "", ""
    qc_cls = {
        "green": "badge--ok",
        "yellow": "badge--warn",
        "red": "badge--fail",
    }[gqc.status]
    qc_text = {
        "green": "CheckM2 通过（绿）",
        "yellow": "CheckM2 风险（黄）",
        "red": "CheckM2 未通过（红·已阻断后续分析）",
    }[gqc.status]
    badge_html = f' <span class="badge {qc_cls}">{_esc(qc_text)}</span>'
    comp_s = f"{gqc.completeness:.2f}%" if gqc.completeness is not None else "N/A"
    cont_s = f"{gqc.contamination:.2f}%" if gqc.contamination is not None else "N/A"
    basic_rows = (
        _row("CheckM2 质控状态", qc_text)
        + _row("CheckM2 完整度", comp_s)
        + _row("CheckM2 污染度", cont_s)
    )
    banner_html = ""
    if gqc.status in {"red", "yellow"}:
        reasons_li = "".join(f"<li>{_esc(r)}</li>" for r in gqc.reasons)
        banner_title = (
            "CheckM2 基因组质控未通过（红色）：该基因组存在严重残缺或外源污染，已阻止纳入后续分析。"
            if gqc.status == "red"
            else "CheckM2 基因组质控提示存在风险（黄色）：建议人工复核组装完整性与污染水平。"
        )
        banner_border = "var(--fail)" if gqc.status == "red" else "var(--warn)"
        banner_html = (
            f'<section class="card" style="border-left:3px solid {banner_border};">'
            f"<strong>{_esc(banner_title)}</strong>"
            f'<div class="meta">完整度 <span class="mono">{_esc(comp_s)}</span> · '
            f'污染度 <span class="mono">{_esc(cont_s)}</span></div>'
            + (f"<ul>{reasons_li}</ul>" if reasons_li else "")
            + "</section>"
        )
    return badge_html, banner_html, basic_rows
