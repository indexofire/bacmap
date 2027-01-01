"""Pure HTML/SVG formatting, metric coercion, and extraction primitives for reports.

Zero dependency on ``bacmap.config``, ``subprocess``, or ``yaml``.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import secrets
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

_QUAST_THRESHOLD_RE = re.compile(r">= (\d+) bp\)")
_SEROTYPE_PLACEHOLDERS = frozenset({"", "n/a", "na", "-", "-:-", "none", "unknown"})

_PANEL_LABELS = {
    "victors": "毒力基因（Victors）",
    "argannot": "耐药基因（ARG-ANNOT）",
    "bacmet2": "耐药基因（BacMet2）",
    "ncbi": "耐药基因（NCBI）",
    "megares": "耐药基因（MEGARes）",
    "resfinder": "耐药基因（ResFinder）",
}

_TYPING_LABELS = {
    "sen_sero": "沙门菌血清型",
    "shi_sero": "志贺菌血清型",
    "ecoh": "大肠 O/H 血清型",
    "vpa_ok": "副溶血弧菌 O/K 血清型",
    "vpa_vf": "副溶血弧菌毒力",
    "vpa_pai": "副溶血弧菌毒力岛",
    "vch_oagc": "霍乱弧菌 O 抗原",
    "vch_vf": "霍乱弧菌毒力",
    "cje_penner": "弯曲菌 Penner 血清型",
    "cam_vf": "弯曲菌毒力",
    "lmo_sero": "李斯特菌血清群",
    "kpn_ok": "肺炎克雷伯菌 O/K 位点",
    "kox_ok": "产酸克雷伯菌 O/K 位点",
    "aba_ok": "鲍曼不动杆菌 O/K 位点",
    "kpsc_k": "肺炎克雷伯菌 K 位点",
    "kpsc_o": "肺炎克雷伯菌 O 位点",
    "kosc_k": "产酸克雷伯菌 K 位点",
    "kosc_o": "产酸克雷伯菌 O 位点",
    "ab_k": "鲍曼不动杆菌 K 位点",
    "ab_o": "鲍曼不动杆菌 O 位点",
    "pau_sero": "铜绿假单胞菌 O 血清群",
    "spn_sero": "肺炎链球菌荚膜血清型",
    "nme_sero": "脑膜炎奈瑟菌血清群",
    "sag_sero": "无乳链球菌荚膜血清型",
    "spy_emm": "A 群链球菌 emm 分型",
    "str_lancefield": "链球菌 Lancefield 血清群",
    "sau_spa": "金黄色葡萄球菌 spa 分型",
    "sau_ent": "金黄色葡萄球菌肠毒素",
    "lpn_sero": "嗜肺军团菌血清群",
    "lpn_vf": "嗜肺军团菌毒力",
    "cdi_vf": "艰难梭菌毒素",
}


def _esc(value: object) -> str:
    return html.escape(str(value))


def _row(label: str, value: str, ok: bool = True) -> str:
    # P2-1：值域含样本衍生字符串（基因名/血清型/verdict），统一转义防 HTML 注入
    cls = "ok" if ok else "fail"
    return (
        f'<tr><td class="label">{_esc(label)}</td>'
        f'<td class="{cls}">{_esc(value)}</td></tr>'
    )


def _antigen_locus(value: str) -> str:
    """VPA 抗原位点：``OL10V1`` → ``OL10``；``KL4`` 保持；未知位点原样。"""
    text = str(value or "").strip()
    return re.sub(r"V\d+$", "", text) if text else ""


def _vpa_formula_from_screen(sample_dir: Path) -> str:
    """从 gspec ``vpa_ok_screen.json`` 取 O/K 位点（旧 summary 无位点 ID 时）。"""
    path = sample_dir / "gspec" / "vpa_ok_screen.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(document, dict):
        return ""
    files = document.get("files")
    entry = files[0] if isinstance(files, list) and files and isinstance(files[0], dict) else {}
    phenotypes = entry.get("phenotypes")
    if not isinstance(phenotypes, dict):
        return ""

    def winner(name: str) -> str:
        call = phenotypes.get(name)
        return _antigen_locus(call.get("winner_locus", "")) if isinstance(call, dict) else ""

    o_locus, k_locus = winner("o_group"), winner("k_group")
    return f"{o_locus}:{k_locus}" if o_locus and k_locus else ""


def _safe_int(value: object, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default
    return default


def _safe_float_metric(value: object, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float, str)):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return default
        return num if math.isfinite(num) else default
    return default


def _num(value: object) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        num = float(str(value).replace("%", "").strip())
    except (TypeError, ValueError):
        return 0.0
    return num if math.isfinite(num) else 0.0


def _bar_chart(rows: Sequence[tuple[str, float | int]], unit: str = "", limit: int = 10) -> str:
    """Pure-CSS horizontal bars (no scripts; works under the sandbox CSP)."""
    clean_rows: list[tuple[str, float]] = []
    for name, raw_value in rows:
        if not name:
            continue
        value = _safe_float_metric(raw_value, 0.0)
        if value < 0.0:
            value = 0.0
        clean_rows.append((str(name), value))
        if len(clean_rows) >= limit:
            break
    if not clean_rows:
        return '<p class="muted">未检出</p>'
    top = max(value for _, value in clean_rows) or 1.0
    pieces = []
    for name, value in clean_rows:
        width = min(100.0, max(1.0, value / top * 100))
        shown = f"{value:g}" if unit == "" else f"{value:g}{unit}"
        pieces.append(
            '<div class="bar-row">'
            f'<span class="bar-label" title="{html.escape(name)}">{html.escape(name)}</span>'
            f'<span class="bar-track"><span class="bar-fill" style="width:{width:.1f}%"></span></span>'
            f'<span class="bar-value mono">{html.escape(shown)}</span>'
            "</div>"
        )
    return '<div class="bars">' + "".join(pieces) + "</div>"


def _class_counts(genes: list[dict]) -> list[tuple[str, int]]:
    counts: Counter[str] = Counter()
    for gene in genes:
        raw = str(gene.get("RESISTANCE", "") or "")
        for part in raw.replace(";", ",").split(","):
            name = part.strip()
            if name and name.lower() not in {"serotype", "virulence", "replicon"}:
                counts[name] += 1
    return counts.most_common()


def _gene_table(
    genes: list[dict],
    title: str,
    *,
    value_key: str = "%COVERAGE",
    value_label: str = "%Coverage",
    limit: int = 12,
) -> str:
    if not genes:
        return f'<h3>{html.escape(title)}</h3><p class="muted">未检出</p>'

    def rows(items: list[dict]) -> str:
        return "".join(
            f"<tr><td><code>{html.escape(str(g.get('GENE', '?')))}</code></td>"
            f'<td class="mono">{html.escape(str(g.get("%IDENTITY", "?")))}</td>'
            f'<td class="mono">{html.escape(str(g.get(value_key, "?")))}</td>'
            f"<td>{html.escape(str(g.get('RESISTANCE', '') or '—'))}</td></tr>"
            for g in items
        )

    head = (
        "<table><tr><th>Gene</th><th>%Identity</th>"
        f"<th>{html.escape(value_label)}</th><th>类别 / 备注</th></tr>"
    )
    visible = rows(genes[:limit])
    more = ""
    if len(genes) > limit:
        more = (
            f'<details class="gene-details"><summary>查看全部 {len(genes)} 条</summary>'
            f"{head}{rows(genes)}</table></details>"
        )
    return (
        f'<h3>{html.escape(title)} <span class="muted">({len(genes)} genes)</span></h3>'
        f"{head}{visible}</table>{more}"
    )


def _stat_strip(items: list[tuple[str, str, str]]) -> str:
    return '<div class="stat-strip">' + "".join(
        '<div class="stat-strip__item">'
        f'<span class="stat-strip__label">{html.escape(label)}</span>'
        f'<strong class="stat-strip__value">{html.escape(value)}</strong>'
        f'<span class="stat-strip__hint">{html.escape(hint)}</span>'
        "</div>"
        for label, value, hint in items
    ) + "</div>"


def _fmt_bp(value: object) -> str:
    """碱基数 → 人类可读长度（4703412 → 4.70 Mb；170133 → 170.1 kb）。"""
    if value is None or isinstance(value, bool):
        return "—"
    try:
        n = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(n):
        return "—"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f} Mb"
    if n >= 1_000:
        return f"{n / 1_000:.1f} kb"
    return f"{n:g} bp"


def _quast_threshold_rows(
    metrics: dict[str, str], prefix: str
) -> list[tuple[int, str, float]]:
    """抽取 "# contigs (>= X bp)" / "Total length (>= X bp)" 系列并按阈值升序。"""
    rows: list[tuple[int, str, float]] = []
    for name, value in metrics.items():
        match = _QUAST_THRESHOLD_RE.search(name)
        if not match or not name.startswith(prefix):
            continue
        rows.append((int(match.group(1)), f"≥ {int(match.group(1)):,} bp", _num(value)))
    rows.sort(key=lambda row: row[0])
    return rows


def _quast_bars(rows: list[tuple[str, float, str]], scale: float) -> str:
    """纯 CSS 水平条（复用报告既有 bar-row 体系；CSP 禁脚本，不用 SVG/JS）。"""
    pieces = []
    for label, value, shown in rows:
        width = max(1.0, (value / scale * 100) if scale > 0 else 100.0)
        pieces.append(
            '<div class="bar-row">'
            f'<span class="bar-label">{html.escape(label)}</span>'
            f'<span class="bar-track"><span class="bar-fill" style="width:{width:.1f}%"></span></span>'
            f'<span class="bar-value mono quast-bar-value">{html.escape(shown)}</span>'
            "</div>"
        )
    return '<div class="bars quast-bars">' + "".join(pieces) + "</div>"


def _polar(cx: float, cy: float, radius: float, angle_deg: float) -> tuple[float, float]:
    rad = math.radians(angle_deg)
    return cx + radius * math.cos(rad), cy + radius * math.sin(rad)


def _arc_path(cx: float, cy: float, radius: float, a0: float, a1: float) -> str:
    x0, y0 = _polar(cx, cy, radius, a0)
    x1, y1 = _polar(cx, cy, radius, a1)
    large = 1 if (a1 - a0) > 180 else 0
    return f"M {x0:.2f} {y0:.2f} A {radius} {radius} 0 {large} 1 {x1:.2f} {y1:.2f}"


def _nx_svg(points: list[dict], *, width: int = 560, height: int = 180) -> str:
    """Nx 曲线（纯内联 SVG；报告 CSP 禁脚本，SVG 不进图片外链）。"""
    values: list[tuple[float, float]] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        raw_x = point.get("x", 0)
        raw_len = point.get("length", 0)
        if isinstance(raw_x, bool) or isinstance(raw_len, bool):
            continue
        try:
            xv = float(raw_x)
            lv = float(raw_len)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(xv) and math.isfinite(lv)):
            continue
        values.append((xv, max(0.0, lv)))
    if not values:
        return ""
    max_len = max(value for _x, value in values)
    if max_len <= 0:
        max_len = 1.0
    pad_l, pad_r, pad_t, pad_b = 48, 14, 14, 28
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    def px(x: float) -> float:
        return pad_l + plot_w * x / 100

    def py(y: float) -> float:
        return pad_t + plot_h * (1 - y / max_len)

    line = " ".join(f"{px(x):.1f},{py(y):.1f}" for x, y in values)
    area = f"{px(0):.1f},{py(0):.1f} " + line + f" {px(100):.1f},{py(0):.1f}"
    n50 = next((y for x, y in values if x == 50), 0)
    marker = ""
    if n50:
        marker = (
            f'<circle cx="{px(50):.1f}" cy="{py(n50):.1f}" r="3.5"'
            ' fill="var(--accent)" stroke="var(--panel)" stroke-width="1.5"/>'
            f'<text x="{px(50) + 6:.1f}" y="{py(n50) - 6:.1f}"'
            ' font-size="10" fill="var(--text-2)">N50 '
            f"{html.escape(_fmt_bp(n50))}</text>"
        )
    return (
        f'<svg class="nx-curve" viewBox="0 0 {width} {height}" role="img"'
        ' aria-label="Nx 曲线（累计长度百分比与 contig 长度）"'
        ' style="width:100%;height:auto;display:block">'
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}"'
        ' stroke="var(--border)" stroke-width="1"/>'
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}"'
        f' y2="{pad_t + plot_h}" stroke="var(--border)" stroke-width="1"/>'
        f'<polygon points="{area}" fill="var(--accent)" opacity="0.10"/>'
        f'<polyline points="{line}" fill="none" stroke="var(--accent)"'
        ' stroke-width="2" stroke-linejoin="round"/>'
        f'<text x="{pad_l - 6}" y="{pad_t + 8}" text-anchor="end" font-size="10"'
        f' fill="var(--text-3)">{html.escape(_fmt_bp(max_len))}</text>'
        f'<text x="{pad_l - 6}" y="{pad_t + plot_h}" text-anchor="end" font-size="10"'
        ' fill="var(--text-3)">0</text>'
        f'<text x="{pad_l}" y="{height - 8}" text-anchor="middle" font-size="10"'
        ' fill="var(--text-3)">0%</text>'
        f'<text x="{px(50):.1f}" y="{height - 8}" text-anchor="middle" font-size="10"'
        ' fill="var(--text-3)">50%</text>'
        f'<text x="{px(100):.1f}" y="{height - 8}" text-anchor="middle" font-size="10"'
        ' fill="var(--text-3)">100%</text>'
        f"{marker}</svg>"
    )


def _extract_species(summary: dict) -> str:
    sp = summary.get("steps", {}).get("species", {})
    if isinstance(sp, dict):
        return str(sp.get("species") or sp.get("verdict") or "")
    if isinstance(sp, str):
        return sp
    return ""


def _clean_serotype(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return "" if text.lower() in _SEROTYPE_PLACEHOLDERS else text


def _extract_serotype(summary: dict) -> str:
    """从 summary 提取血清型字符串（供 cgMLST 投影 caveats 与分型阈值使用）。"""
    steps = summary.get("steps", {})
    if not isinstance(steps, dict):
        return ""
    sero = steps.get("serotype")
    if isinstance(sero, str):
        return _clean_serotype(sero)
    if isinstance(sero, dict):
        for key in (
            "value",
            "serotype",
            "predicted_serotype",
            "sistr",
            "antigen_formula",
            "verdict",
            "antigen",
        ):
            cleaned = _clean_serotype(sero.get(key))
            if cleaned:
                return cleaned
    dec = steps.get("dec")
    if isinstance(dec, dict):
        for key in ("primary_serotype", "ecoh_serotype"):
            cleaned = _clean_serotype(dec.get(key))
            if cleaned:
                return cleaned
    vpa_sero = steps.get("vpa_serotype")
    if isinstance(vpa_sero, dict):
        cleaned = _clean_serotype(vpa_sero.get("predicted_serotype"))
        if cleaned:
            return cleaned
    return ""


def _atomic_write_text(output_path: Path, text: str) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(
        f".{output_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    )
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(output_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _validate_path_segment(name: str, label: str) -> str:
    if (
        not name
        or name in {".", ".."}
        or not re.fullmatch(r"[A-Za-z0-9._-]+", name)
    ):
        raise ValueError(f"invalid {label}: {name!r}")
    return name


def _render_report_nav(sample_id: str, items: list[tuple[str, str]]) -> str:
    links = "".join(
        f'<a href="#{html.escape(anchor)}">{html.escape(label)}</a>'
        for anchor, label in items
    )
    return (
        '<aside class="report-nav" aria-label="报告目录">'
        '<div class="report-nav__brand">bacmap <span>report</span></div>'
        f'<div class="report-nav__sample mono">{html.escape(sample_id)}</div>'
        f'<nav class="report-nav__links">{links}</nav>'
        f'<a class="report-nav__back" href="/console/samples/{html.escape(sample_id)}">'
        "← 返回控制台</a>"
        "</aside>"
    )
