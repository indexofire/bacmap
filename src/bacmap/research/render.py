"""P1 展示层：确定性 SVG + Markdown 报告/论文草案。

所有 builtin renderer 只消费 ``FigureSpec``（数据、统计量、来源 ID 全部来自契约），
绝不回读数据库或接受外部数字；这保证渲染可从 spec 完全复现。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from html import escape
from typing import Any, Literal, TypeGuard

from bacmap.research.figures import FigureSpec, build_association_spec
from bacmap.research.models import AnalysisSession, AssociationResult, StatResult

MISSING_ZH = "无法估计"
MISSING_EN = "not estimable"


@dataclass(frozen=True)
class StatInterpretation:
    """Single structured reading of a StatResult shared by every renderer."""

    estimable: bool
    significant: bool
    direction: Literal["resistance", "susceptibility", "null", "unknown"]


def interpret_stat(stat: StatResult) -> StatInterpretation:
    """Derive estimability, significance and OR direction from one place.

    - missing/non-finite/non-positive OR or missing/non-finite/out-of-range p
      => not estimable (never reported as "not significant");
    - OR > 1 => higher odds of resistance; OR < 1 => lower odds (susceptibility);
    - significance is two-sided p < 0.05 (the report contract).
    """
    odds_ratio = stat.odds_ratio
    p_value = stat.p_value
    if (
        not _is_pos_finite(odds_ratio)
        or not _is_finite_number(p_value)
        or not (0.0 <= float(p_value) <= 1.0)
        or not _is_finite_number(stat.n)
        or stat.n <= 0
    ):
        return StatInterpretation(estimable=False, significant=False, direction="unknown")
    or_val = float(odds_ratio)
    p_val = float(p_value)
    if or_val > 1.0:
        direction: Literal["resistance", "susceptibility", "null", "unknown"] = "resistance"
    elif or_val < 1.0:
        direction = "susceptibility"
    else:
        direction = "null"
    significant = p_val < 0.05 and direction in {"resistance", "susceptibility"}
    return StatInterpretation(
        estimable=True, significant=significant, direction=direction
    )

# 关联条形图的布局契约：renderer（SVG）与 figure_template（沙箱 matplotlib 模板）
# 共用同一组行键、标签和配色，模板在生成时注入这两个常量而不是另抄一份。
ASSOCIATION_ROWS: tuple[tuple[str, str], ...] = (
    ("gene_pos_resistant", "gene+ / resistant"),
    ("gene_pos_susceptible", "gene+ / susceptible"),
    ("gene_neg_resistant", "gene- / resistant"),
    ("gene_neg_susceptible", "gene- / susceptible"),
)
ASSOCIATION_PALETTE: tuple[str, ...] = ("#c44e52", "#dd8452", "#4c72b0", "#55a868")


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_pos_finite(value: Any) -> TypeGuard[int | float]:
    return _is_finite_number(value) and float(value) > 0.0


def format_stat_value(
    value: float | None, *, digits: int = 2, missing: str = "NA"
) -> str:
    """Canonical report/manuscript number formatting (fixed decimals)."""
    if not _is_finite_number(value):
        return missing
    return f"{float(value):.{digits}f}"


def format_p_value(value: float | None, *, missing: str = "NA") -> str:
    if not _is_finite_number(value):
        return missing
    num = float(value)
    if not (0.0 <= num <= 1.0):
        return missing
    return "<0.001" if num < 0.001 else f"{num:.3f}"


def _fmt(value: float | None, digits: int = 2) -> str:
    return format_stat_value(value, digits=digits, missing="NA")


def _fmt_p(value: float | None) -> str:
    return format_p_value(value, missing="NA")


def verdict_zh(stat: StatResult) -> str:
    reading = interpret_stat(stat)
    if not reading.estimable:
        return "数据不足以估计关联（存在零单元格或有效样本不足）"
    if reading.significant and reading.direction == "resistance":
        return "阳性与耐药表型呈统计学显著正关联"
    if reading.significant and reading.direction == "susceptibility":
        return "阳性与耐药表型呈统计学显著负关联"
    return "未发现统计学显著关联"


def verdict_en(stat: StatResult) -> str:
    reading = interpret_stat(stat)
    if not reading.estimable:
        return "the data were insufficient to estimate an association"
    if reading.significant and reading.direction == "resistance":
        return "carriage was significantly associated with resistance"
    if reading.significant and reading.direction == "susceptibility":
        return "carriage was significantly associated with susceptibility"
    return "no statistically significant association was observed"


def build_stat_slots(
    *,
    run_id: str,
    gene: str,
    drug: str,
    stat: StatResult,
    generated_at: str,
    data_class: int = 2,
    missing: str = MISSING_ZH,
) -> dict[str, Any]:
    """Build the single shared numeric slot map used by every report renderer."""
    table = dict(stat.table)
    a = int(table.get("gene_pos_resistant", 0))
    b = int(table.get("gene_pos_susceptible", 0))
    c = int(table.get("gene_neg_resistant", 0))
    d = int(table.get("gene_neg_susceptible", 0))
    reading = interpret_stat(stat)
    return {
        "run_id": run_id,
        "gene": gene,
        "drug": drug,
        "generated_at": generated_at,
        "data_class": data_class,
        "n": stat.n,
        "a": a,
        "b": b,
        "c": c,
        "d": d,
        "gene_pos": a + b,
        "gene_neg": c + d,
        "resistant": a + c,
        "susceptible": b + d,
        "or": format_stat_value(stat.odds_ratio, missing=missing),
        "ci_low": format_stat_value(stat.ci_low, missing=missing),
        "ci_high": format_stat_value(stat.ci_high, missing=missing),
        "p": format_p_value(stat.p_value, missing=missing),
        "verdict": verdict_zh(stat),
        "diagnostics": list(stat.diagnostics),
        "interpretation": {
            "estimable": reading.estimable,
            "significant": reading.significant,
            "direction": reading.direction,
        },
    }


def _fmt_num(value: float | None) -> str:
    """Publication-friendly numbers: never scientific notation, never a bare "0"
    for a small nonzero estimate."""
    if not _is_finite_number(value):
        return "NA"
    num = float(value)
    magnitude = abs(num)
    if magnitude >= 1000:
        return f"{num:,.0f}"
    if magnitude >= 100:
        return f"{num:.0f}"
    if magnitude >= 0.01 or magnitude == 0:
        return f"{num:.2f}".rstrip("0").rstrip(".")
    if magnitude >= 0.0001:
        return f"{num:.4f}".rstrip("0").rstrip(".")
    return "<0.0001" if num > 0 else ">-0.0001"


def _svg_header(width: int, height: int) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
    ]


def _render_association_svg(spec: FigureSpec) -> str:
    """2×2 关联的水平条形图（无外部依赖，可离线打开）。"""
    data = spec.data
    table: dict[str, int] = dict(data.get("table", {}))
    rows = [
        (label, table.get(key, 0), ASSOCIATION_PALETTE[index])
        for index, (key, label) in enumerate(ASSOCIATION_ROWS)
    ]
    total = max(1, sum(v for _, v, _ in rows))
    width, left, bar_h, gap, top = 760, 210, 38, 32, 80
    height = top + len(rows) * (bar_h + gap) + 50
    parts = _svg_header(width, height)
    parts.append(
        f'<text x="24" y="34" font-family="system-ui,sans-serif" font-size="18" '
        f'font-weight="600">{escape(spec.title)}</text>'
    )
    parts.append(
        '<text x="24" y="56" font-family="system-ui,sans-serif" font-size="12" fill="#666">'
        f'run {escape(spec.source.run_id)} · n={data.get("n", 0)} · '
        f'{escape(str(data.get("label", "")))}</text>'
    )
    max_w = width - left - 40
    for i, (label, value, color) in enumerate(rows):
        y = top + i * (bar_h + gap)
        w = max(2, int(max_w * value / total))
        parts.append(
            f'<text x="24" y="{y + 24}" font-family="system-ui,sans-serif" font-size="13">'
            f"{escape(label)}</text>"
        )
        parts.append(
            f'<rect x="{left}" y="{y}" width="{w}" height="{bar_h}" rx="3" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{left + w + 10}" y="{y + 24}" font-family="system-ui,sans-serif" '
            f'font-size="13" fill="#333">{value}</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def render_figure_svg(session: AnalysisSession, stat: StatResult) -> str:
    """兼容入口（session + stat）：构造 P1 spec 后渲染；新代码走 spec 版入口。"""
    return _render_association_svg(build_association_spec(session, stat))


def render_association_svg(spec: FigureSpec) -> str:
    """Builtin renderer for ``association_bar``; consumes the spec only."""
    return _render_association_svg(spec)


_TICKS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0,
          100.0, 200.0, 500.0, 1000.0)


def render_forest_svg(spec: FigureSpec) -> str:
    """Builtin renderer for ``forest``: effect estimates with 95% CI on a log axis."""
    effects: list[dict] = list(spec.data.get("effects") or [])
    width = 760
    label_x, plot_l, plot_r = 200, 230, 540
    stat_x, p_x = 556, 690
    row_h, top = 36, 96
    height = top + max(1, len(effects)) * row_h + 64

    values: list[float] = []
    for effect in effects:
        for key in ("odds_ratio", "ci_low", "ci_high"):
            value = effect.get(key)
            if _is_pos_finite(value):
                values.append(float(value))
    pad = math.log(1.15)
    if values:
        log_xmin = math.log(min(min(values), 1.0)) - pad
        log_xmax = math.log(max(max(values), 1.0)) + pad
    else:  # no positive estimate; keep a readable axis around the no-effect line
        log_xmin, log_xmax = math.log(0.5), math.log(2.0)
    span = log_xmax - log_xmin

    def x_of(value: float) -> float:
        if span <= 0:
            return (plot_l + plot_r) / 2
        return plot_l + (math.log(value) - log_xmin) / span * (plot_r - plot_l)

    ticks = [t for t in _TICKS if log_xmin <= math.log(t) <= log_xmax]
    if len(ticks) < 2:
        xmin_tick = math.exp(log_xmin) if log_xmin > -700 else min(min(values), 1.0)
        xmax_tick = math.exp(log_xmax) if log_xmax < 700 else max(max(values), 1.0)
        ticks = [
            t
            for t in (xmin_tick, 1.0, xmax_tick)
            if _is_pos_finite(t) and log_xmin <= math.log(t) <= log_xmax
        ]

    parts = _svg_header(width, height)
    parts.append(
        f'<text x="24" y="34" font-family="system-ui,sans-serif" font-size="18" '
        f'font-weight="600">{escape(spec.title)}</text>'
    )
    parts.append(
        '<text x="24" y="56" font-family="system-ui,sans-serif" font-size="12" fill="#666">'
        f'run {escape(spec.source.run_id)} · n={spec.data.get("n", 0)} · '
        f'log scale · no-effect line at OR = 1</text>'
    )
    parts.append(
        f'<text x="{label_x}" y="{top - 14}" text-anchor="end" '
        f'font-family="system-ui,sans-serif" font-size="11" fill="#666">Comparison</text>'
    )
    parts.append(
        f'<text x="{stat_x}" y="{top - 14}" font-family="system-ui,sans-serif" '
        f'font-size="11" fill="#666">OR (95% CI)</text>'
    )
    parts.append(
        f'<text x="{p_x}" y="{top - 14}" font-family="system-ui,sans-serif" '
        f'font-size="11" fill="#666">p</text>'
    )

    axis_y = top + max(1, len(effects)) * row_h + 8
    for i, effect in enumerate(effects):
        y = top + i * row_h + row_h / 2
        label = str(effect.get("label", f"effect {i + 1}"))
        odds_ratio = effect.get("odds_ratio")
        ci_low = effect.get("ci_low")
        ci_high = effect.get("ci_high")
        p_value = effect.get("p_value")
        parts.append(
            f'<text x="{label_x}" y="{y + 4}" text-anchor="end" '
            f'font-family="system-ui,sans-serif" font-size="12">{escape(label)}</text>'
        )
        if _is_pos_finite(ci_low) and _is_pos_finite(ci_high) and float(ci_low) <= float(ci_high):
            x1, x2 = x_of(float(ci_low)), x_of(float(ci_high))
            parts.append(
                f'<line x1="{x1:.1f}" y1="{y:.1f}" x2="{x2:.1f}" y2="{y:.1f}" '
                f'stroke="#333333" stroke-width="1.5"/>'
            )
            for x in (x1, x2):
                parts.append(
                    f'<line x1="{x:.1f}" y1="{y - 5:.1f}" x2="{x:.1f}" y2="{y + 5:.1f}" '
                    f'stroke="#333333" stroke-width="1.5"/>'
                )
        if _is_pos_finite(odds_ratio):
            cx = x_of(float(odds_ratio))
            parts.append(
                f'<rect x="{cx - 5:.1f}" y="{y - 5:.1f}" width="10" height="10" '
                f'fill="#4c72b0"/>'
            )
        parts.append(
            f'<text x="{stat_x}" y="{y + 4}" font-family="system-ui,sans-serif" '
            f'font-size="12">{escape(_fmt_num(odds_ratio))} '
            f'({escape(_fmt_num(ci_low))}–{escape(_fmt_num(ci_high))})</text>'
        )
        parts.append(
            f'<text x="{p_x}" y="{y + 4}" font-family="system-ui,sans-serif" '
            f'font-size="12">{escape(_fmt_p(p_value))}</text>'
        )

    if log_xmin <= 0.0 <= log_xmax:
        x1 = x_of(1.0)
        parts.append(
            f'<line x1="{x1:.1f}" y1="{top - 4}" x2="{x1:.1f}" y2="{axis_y:.1f}" '
            f'stroke="#999999" stroke-width="1" stroke-dasharray="4 3"/>'
        )
    parts.append(
        f'<line x1="{plot_l}" y1="{axis_y}" x2="{plot_r}" y2="{axis_y}" '
        f'stroke="#666666" stroke-width="1"/>'
    )
    for tick in ticks:
        x1 = x_of(float(tick))
        parts.append(
            f'<line x1="{x1:.1f}" y1="{axis_y}" x2="{x1:.1f}" y2="{axis_y + 5}" '
            f'stroke="#666666" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{x1:.1f}" y="{axis_y + 20}" text-anchor="middle" '
            f'font-family="system-ui,sans-serif" font-size="11" fill="#333">'
            f"{tick:g}</text>"
        )
    parts.append(
        '<text x="24" y="' + str(height - 12) + '" font-family="system-ui,sans-serif" '
        'font-size="11" fill="#666">'
        f'{escape(str(spec.data.get("label", "")))}</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _wrap(text: str, max_chars: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) <= max_chars or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines[:2]


def render_flow_svg(spec: FigureSpec) -> str:
    """Builtin renderer for ``strobe_flow``: inclusion/exclusion flow diagram."""
    stages: list[dict] = list(spec.data.get("stages") or [])
    exclusions: list[dict] = list(spec.data.get("exclusions") or [])
    width = 760
    box_x, box_w, box_h, gap, top = 110, 330, 58, 46, 96
    ex_x, ex_w, ex_h = 480, 250, 50
    height = top + max(1, len(stages)) * box_h + (max(1, len(stages)) - 1) * gap + 40

    def stage_y(i: int) -> float:
        return top + i * (box_h + gap)

    parts = _svg_header(width, height)
    parts.append(
        f'<text x="24" y="34" font-family="system-ui,sans-serif" font-size="18" '
        f'font-weight="600">{escape(spec.title)}</text>'
    )
    parts.append(
        '<text x="24" y="56" font-family="system-ui,sans-serif" font-size="12" fill="#666">'
        f'run {escape(spec.source.run_id)} · '
        f'{escape(str(spec.data.get("label", "")))}</text>'
    )
    cohort_note = str(spec.data.get("cohort_note") or "")
    if cohort_note:
        parts.append(
            '<text x="24" y="74" font-family="system-ui,sans-serif" font-size="12" '
            f'fill="#666">{escape(cohort_note)}</text>'
        )
    parts.append(
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M 0 0 L 10 5 L 0 10 z" fill="#666666"/></marker></defs>'
    )

    for i, stage in enumerate(stages):
        y = stage_y(i)
        cx = box_x + box_w / 2
        parts.append(
            f'<rect x="{box_x}" y="{y:.1f}" width="{box_w}" height="{box_h}" rx="6" '
            f'fill="#f7f7f7" stroke="#666666" stroke-width="1.2"/>'
        )
        parts.append(
            f'<text x="{cx}" y="{y + 24:.1f}" text-anchor="middle" '
            f'font-family="system-ui,sans-serif" font-size="12">'
            f"{escape(str(stage.get('label', '')))}</text>"
        )
        parts.append(
            f'<text x="{cx}" y="{y + 44:.1f}" text-anchor="middle" '
            f'font-family="system-ui,sans-serif" font-size="15" font-weight="600">n = '
            f"{int(stage.get('n', 0))}</text>"
        )
        if i + 1 < len(stages):
            parts.append(
                f'<line x1="{cx}" y1="{y + box_h:.1f}" x2="{cx}" '
                f'y2="{stage_y(i + 1):.1f}" stroke="#666666" stroke-width="1.2" '
                f'marker-end="url(#arrow)"/>'
            )

    for exclusion in exclusions:
        after = int(exclusion.get("after", 0))
        # An exclusion branches off between two consecutive stages; there is
        # nothing to exclude after the final (analysed) stage.
        if not 0 <= after < max(0, len(stages) - 1):
            continue
        y_center = stage_y(after) + box_h + gap / 2
        parts.append(
            f'<line x1="{box_x + box_w}" y1="{y_center:.1f}" x2="{ex_x}" '
            f'y2="{y_center:.1f}" stroke="#c44e52" stroke-width="1.2" '
            f'marker-end="url(#arrow)"/>'
        )
        parts.append(
            f'<rect x="{ex_x}" y="{y_center - ex_h / 2:.1f}" width="{ex_w}" '
            f'height="{ex_h}" rx="6" fill="#fdf3f3" stroke="#c44e52" '
            f'stroke-width="1.1"/>'
        )
        label_lines = _wrap(str(exclusion.get("label", "")), 34)
        for j, line in enumerate(label_lines):
            parts.append(
                f'<text x="{ex_x + ex_w / 2}" y="{y_center - 6 + j * 14:.1f}" '
                f'text-anchor="middle" font-family="system-ui,sans-serif" '
                f'font-size="11">{escape(line)}</text>'
            )
        parts.append(
            f'<text x="{ex_x + ex_w / 2}" y="{y_center + ex_h / 2 - 8:.1f}" '
            f'text-anchor="middle" font-family="system-ui,sans-serif" '
            f'font-size="12" font-weight="600">n = {int(exclusion.get("n", 0))}</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _stat_section(session: AnalysisSession, stat: StatResult) -> str:
    slots = build_stat_slots(
        run_id=session.run_id,
        gene=session.gene,
        drug=session.test_name,
        stat=stat,
        generated_at=session.created_at,
        data_class=session.data_class,
        missing=MISSING_EN,
    )
    diag_text = (
        "; ".join(escape(str(item)) for item in stat.diagnostics)
        if stat.diagnostics
        else "none"
    )
    return f"""## Statistical result

| Group | Count |
|---|---:|
| gene+ / resistant | {slots["a"]} |
| gene+ / susceptible | {slots["b"]} |
| gene- / resistant | {slots["c"]} |
| gene- / susceptible | {slots["d"]} |

- n = {slots["n"]}
- odds ratio = {slots["or"]} (95% CI {slots["ci_low"]}–{slots["ci_high"]})
- Fisher exact p = {slots["p"]}
- diagnostics: {diag_text}
"""


def render_report_markdown(session: AnalysisSession, stat: StatResult) -> str:
    return f"""# AMR association report — {escape(session.gene)} × {escape(session.test_name)}

> **{escape(session.label or session.status.value)}**. Generated deterministically from existing
> evidence; this is not a publication-ready claim.

## Study input

- run: `{escape(session.run_id)}`
- gene: `{escape(session.gene)}`
- phenotype test: `{escape(session.test_name)}`
- profile: `{escape(session.profile.value)}`
- data class: D{session.data_class}
- session: `{escape(session.session_id)}`

{_stat_section(session, stat)}

## Interpretation

The table is a descriptive association between gene presence and the recorded phenotype. It does
not establish causality, mechanism, or transferability. Lineage structure, co-carried genes,
sampling bias and phenotype measurement error are not controlled in this P1 slice.

## Reproducibility

The numbers above are reproducible from the named run and the local `gom.sqlite` and
`data/bacmap.sqlite`; see the session ledger for creation details.

![association figure](figure.svg)
"""


def render_manuscript_markdown(session: AnalysisSession, stat: StatResult) -> str:
    """Legacy session entry point: delegate to the single canonical IMRAD renderer."""
    from bacmap.research.report_dag import render_imrad_manuscript

    rendered = render_imrad_manuscript(
        run_id=session.run_id,
        gene=session.gene,
        drug=session.test_name,
        stat=stat,
        table_artifact=f"session:{session.session_id}",
        generated_at=session.created_at or None,
        data_class=session.data_class,
    )
    return str(rendered["markdown"])


def _md_table_cell(value: str) -> str:
    text = re.sub(r"[\r\n\t]+", " ", str(value or "")).strip()
    return escape(text).replace("\\", "\\\\").replace("|", "\\|")


def _association_table(result: AssociationResult) -> str:
    lines = [
        "| exposure | outcome | OR (95% CI) | p | q (BH) | n |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for row in result.rows:
        ci = (
            f"{_fmt_num(row.ci_low)}–{_fmt_num(row.ci_high)}"
            if _is_finite_number(row.ci_low) and _is_finite_number(row.ci_high)
            else "NA"
        )
        lines.append(
            f"| {_md_table_cell(row.exposure)} | {_md_table_cell(row.outcome)} | "
            f"{_fmt_num(row.odds_ratio)} ({ci}) | {_fmt_p(row.p_value)} | "
            f"{_fmt_p(row.q_value)} | {row.n} |"
        )
    if not result.rows:
        lines.append("| — | — | — | — | — | 0 |")
    return "\n".join(lines)


def render_generic_report_markdown(
    session: AnalysisSession, result: AssociationResult
) -> str:
    scope = result.scope
    scope_text = (
        f"cohort `{escape(str(scope.get('cohort_id')))}`"
        if scope.get("cohort_id")
        else "run(s) " + ", ".join(f"`{escape(str(r))}`" for r in scope.get("run_ids", []))
    )
    diagnostics = "\n".join(f"- {escape(item)}" for item in result.diagnostics) or "- 无"
    return f"""# 通用关联分析报告 — {escape(session.session_id)}

> **{escape(session.label or session.status.value)}**. 由既有本地证据确定性生成，
> 不是可发表结论。

## 数据范围

- {scope_text}
- 成员数：{scope.get("n_members", "—")}
- profile：`{escape(session.profile.value)}`
- 数据级别：D{session.data_class}
- 会话：`{escape(session.session_id)}`

## 结果

{_association_table(result)}

## 诊断

{diagnostics}

## 解释边界

本报告只描述暴露变量与药敏表型之间的关联；不建立因果、机制或传播结论。
多重比较使用 Benjamini–Hochberg FDR（q 值）；未校正的 p 值仅作参考。
"""


def render_generic_manuscript_markdown(
    session: AnalysisSession, result: AssociationResult
) -> str:
    scope = result.scope
    scope_text = (
        f"cohort `{scope.get('cohort_id')}`"
        if scope.get("cohort_id")
        else "、".join(str(r) for r in scope.get("run_ids", []))
    )
    return f"""# 暴露变量与药敏表型的关联分析（研究草案）

> **REVIEW REQUIRED / 非发表稿** — 由 Research Workbench 的通用关联分析生成。
> 正式发表前需要队列冻结、混杂控制、敏感性分析与人工评审。

## 摘要

本研究在 {escape(scope_text)} 的数据范围内，评估 {len(result.rows)} 组
暴露变量—表型关联。结果以 2×2 表、Fisher 精确检验、Woolf OR 置信区间和
Benjamini–Hochberg q 值呈现。该分析为观察性、探索性分析，不推断因果。

## 方法

数据来自本地 GOM 基因索引、菌株索引、湿实验元数据与药敏化验结果；缺少暴露或
表型解释的菌株被排除。零格使用 Haldane–Anscombe 0.5 校正。多重比较采用
Benjamini–Hochberg FDR。

## 结果

{_association_table(result)}

## 限制

- 未做克隆群/谱系校正；
- 未做混杂变量调整；
- 关联不等于因果；
- 需要在独立队列或前瞻性数据中验证。
"""
