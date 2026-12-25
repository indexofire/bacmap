"""研究热点报告（v1.10.77）。

把热点元数据、查询器范围、挖掘概览与命中样本渲染为 Markdown，落盘到
``$BACMAP_HOME/research/hotspots/<hotspot_id>/reports/<report_id>.md``，
并在 ``research_hotspot_reports`` 记录 SHA256、背景模式、生成者与时间，便于
后续报告/Claim 证据链引用。

报告只包含**可安全展示**的命中摘要（物种/ST/基因/地区/来源/化验判读），
不写入患者姓名、电话等身份字段；所有统计仍是描述性筛选。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap import __version__
from bacmap.research.hotspot_mining import summarize_hotspot
from bacmap.research.hotspots import HotspotReport, HotspotStore

MAX_REPORT_MATCHES = 500


def markdown_cell(value: Any, limit: int = 160) -> str:
    raw = re.sub(r"[\r\n\t]+", " ", str(value if value is not None else "")).strip()
    clipped = raw[:limit]
    escaped = clipped.replace("\\", "\\\\").replace("|", "\\|")
    return escaped + ("…" if len(raw) > limit else "")


def markdown_table(
    headers: list[str], rows: list[list[Any]], *, cell_limit: int = 160
) -> str:
    head = "| " + " | ".join(headers) + " |"
    sep = "| " + " | ".join("---" for _ in headers) + " |"
    if rows:
        body = [
            "| " + " | ".join(markdown_cell(cell, cell_limit) for cell in row) + " |"
            for row in rows
        ]
    else:
        body = ["| " + " | ".join("—" for _ in headers) + " |"]
    return "\n".join([head, sep, *body])


def safe_path_under_root(root: Path, path: str, *, missing_message: str) -> Path:
    resolved_root = root.resolve()
    candidate = Path(path).resolve()
    if not candidate.is_relative_to(resolved_root) or not candidate.is_file():
        raise KeyError(missing_message)
    return candidate


def _cell(value: Any, limit: int = 160) -> str:
    return markdown_cell(value, limit)


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    return markdown_table(headers, rows, cell_limit=160)


def render_enrichment_table(
    enrichment: list[dict[str, Any]],
    *,
    limit: int | None = None,
    ci_formatter: Callable[[dict[str, Any]], str] | None = None,
    cell_limit: int = 160,
) -> str:
    def _ci(row: dict[str, Any]) -> str:
        if ci_formatter is not None:
            return ci_formatter(row)
        if row.get("ci_low") is None or row.get("ci_high") is None:
            return "—"
        return f"{row.get('ci_low')}–{row.get('ci_high')}"

    rows = [
        [
            row.get("gene", ""),
            f"{row.get('in_matches', 0)}/{row.get('match_total', 0)}"
            f" ({row.get('match_pct', 0)}%)",
            f"{row.get('in_background', 0)}/{row.get('background_total', 0)}"
            f" ({row.get('background_pct', 0)}%)",
            row.get("odds_ratio"),
            _ci(row),
            row.get("p_value"),
            row.get("q_value"),
            row.get("lift"),
        ]
        for row in (enrichment[:limit] if limit is not None else enrichment)
    ]
    return markdown_table(
        ["基因", "命中", "背景", "OR", "95% CI", "p", "q", "lift"],
        rows,
        cell_limit=cell_limit,
    )


def _dsl_summary(dsl: dict[str, Any]) -> str:
    parts: list[str] = []
    for group in ("all", "any"):
        conditions = dsl.get(group)
        if not isinstance(conditions, list):
            continue
        for condition in conditions:
            if not isinstance(condition, dict):
                continue
            parts.append(
                f"{condition.get('field', '?')} {condition.get('op', '?')} "
                f"{json.dumps(condition.get('value'), ensure_ascii=False)}"
            )
        if group == "any" and parts:
            parts.append("(any)")
    return "; ".join(parts)[:240] or "—"


def _distribution_table(rows: list[dict[str, Any]]) -> str:
    return _table(
        ["名称", "数量", "占比"],
        [[row.get("name", ""), row.get("count", 0), f"{row.get('pct', 0)}%"] for row in rows],
    )


def render_hotspot_report(
    *,
    hotspot: dict[str, Any],
    queryers: list[dict[str, Any]],
    matches: list[dict[str, Any]],
    mining: dict[str, Any],
    generated_at: str,
    generated_by: str,
) -> str:
    title = str(hotspot.get("title") or "研究热点")
    lines: list[str] = [
        f"# 研究热点报告：{title}",
        "",
        "> 描述性筛选报告。报告中的富集 q 值只用于排序，不建立因果、不创建 Claim、"
        "不改变证据等级；候选应在独立数据上确认。",
        "",
        "## 1. 基本信息",
        "",
        _table(
            ["字段", "值"],
            [
                ["热点 ID", hotspot.get("hotspot_id", "")],
                ["研究问题", hotspot.get("question", "")],
                ["状态", hotspot.get("status", "")],
                ["标签", ", ".join(hotspot.get("tags") or [])],
                ["生成时间", generated_at],
                ["生成者", generated_by],
                ["bacmap 版本", __version__],
                ["背景模式", mining.get("background", "all")],
                ["命中记录", mining.get("n_matches", 0)],
                ["命中菌株", mining.get("n_unique_strains", 0)],
                ["背景菌株", mining.get("n_background", 0)],
            ],
        ),
        "",
        "## 2. 查询器范围",
        "",
    ]
    if queryers:
        lines.append(
            _table(
                ["查询器", "名称", "版本", "状态", "命中", "条件"],
                [
                    [
                        item.get("queryer_id", ""),
                        item.get("name", ""),
                        f"v{item.get('dsl_version', 1)}",
                        "启用" if item.get("active") else "停用",
                        item.get("match_count", 0),
                        _dsl_summary(item.get("dsl") or {}),
                    ]
                    for item in queryers
                ],
            )
        )
    else:
        lines.append("（没有查询器。）")

    lines.extend(
        [
            "",
            "## 3. 方法",
            "",
            "- 查询器使用受控字段/操作符 DSL，本地确定性求值；AI 不参与实际筛选。",
            "- 基因富集使用 2×2 表：命中集 vs 背景集；零单元格采用 Haldane–Anscombe 0.5 校正。",
            "- p 值为 Fisher 精确检验；q 值为基因间 Benjamini–Hochberg 校正。",
            "- 背景集：`all` = 全库未命中菌株；`same_species` = 命中集出现的物种中未命中菌株。",
            "- 时间趋势仅使用采集/分离日期（缺失归为 unknown）；不回退分析日期，不回填未知时间。",
            "",
            "## 4. 基因富集",
            "",
        ]
    )
    enrichment = mining.get("genes", {}).get("enrichment", [])
    if enrichment:
        lines.append(render_enrichment_table(enrichment))
    else:
        lines.append("（暂无可检验的基因富集；命中数不足或背景为空。）")

    lines.extend(["", "## 5. 分布", ""])
    for label, key in (
        ("物种", "species"),
        ("MLST ST", "mlst_st"),
        ("省份", "province"),
        ("样本来源", "sample_source"),
        ("时间（月）", "temporal"),
        ("耐药基因", "genes.distribution"),
    ):
        if key == "genes.distribution":
            rows = mining.get("genes", {}).get("distribution", [])
        else:
            rows = mining.get(key, [])
        lines.extend([f"### {label}", "", _distribution_table(rows), ""])

    lines.extend(["## 6. 共现基因对", ""])
    pairs = mining.get("gene_pairs", [])
    if pairs:
        lines.append(
            _table(
                ["基因对", "命中数", "占命中集"],
                [
                    [" + ".join(row.get("genes", [])), row.get("count", 0), f"{row.get('pct', 0)}%"]
                    for row in pairs
                ],
            )
        )
    else:
        lines.append("（没有重复出现的基因对。）")

    lines.extend(
        [
            "",
            "## 7. 命中样本",
            "",
            f"最多展示 {MAX_REPORT_MATCHES} 条；完整列表可在控制台热点详情查看。",
            "",
        ]
    )
    match_rows: list[list[Any]] = []
    for match in matches[:MAX_REPORT_MATCHES]:
        summary = (match.get("evidence") or {}).get("summary") or {}
        genes = summary.get("amr_genes") or []
        match_rows.append(
            [
                match.get("subject_id", ""),
                summary.get("species", ""),
                summary.get("mlst_st", ""),
                ", ".join(str(gene) for gene in genes[:8]),
                summary.get("province", ""),
                summary.get("sample_source", ""),
                match.get("matched_at", ""),
            ]
        )
    lines.append(
        _table(
            ["菌株", "物种", "MLST ST", "耐药基因", "省份", "来源", "命中时间"],
            match_rows,
        )
    )

    lines.extend(["", "## 8. 限制与警告", ""])
    warnings = mining.get("warnings") or []
    if warnings:
        lines.extend(f"- {warning}" for warning in warnings)
    else:
        lines.append("- 无额外警告。")
    lines.extend(
        [
            f"- {mining.get('guard', 'Descriptive screening only.')}",
            "- 报告不包含患者姓名、电话等身份字段。",
            "- 本报告不是论文、不是临床结论，也不替代人工复核。",
            "",
        ]
    )
    return "\n".join(lines)


def _report_dir(home: Path, hotspot_id: str) -> Path:
    return home / "research" / "hotspots" / hotspot_id / "reports"


def generate_hotspot_report(
    home: Path | str,
    hotspot_id: str,
    *,
    queryer_id: str | None = None,
    background: str = "all",
    min_matches: int = 2,
    actor: str = "cli",
) -> dict[str, Any]:
    home = Path(home)
    with HotspotStore(home) as store:
        hotspot = store.get_hotspot(hotspot_id)
        queryers = store.list_queryers(hotspot_id)
        if queryer_id is not None:
            known = {queryer.queryer_id for queryer in queryers}
            if queryer_id not in known:
                raise KeyError(f"no such queryer in hotspot: {queryer_id}")
            queryers = [
                queryer
                for queryer in queryers
                if queryer.queryer_id == queryer_id
            ]
        all_matches = list(
            store.iter_matches(
                hotspot_id,
                queryer_id=queryer_id,
                include_dismissed=False,
            )
        )
        events = store.list_events(hotspot_id)
        promotion = store.latest_promotion(hotspot_id)
    snapshot_match_ids = [match.match_id for match in all_matches]
    snapshot_queryer_ids = [queryer.queryer_id for queryer in queryers]
    detail: dict[str, Any] = {
        "hotspot": hotspot.model_dump(mode="json"),
        "queryers": [q.model_dump(mode="json") for q in queryers],
        "matches": [
            match.model_dump(mode="json")
            for match in all_matches[:MAX_REPORT_MATCHES]
        ],
        "match_total": len(all_matches),
        "promotion": promotion,
        "events": [event.model_dump(mode="json") for event in events],
    }
    mining = summarize_hotspot(
        home,
        hotspot_id,
        queryer_id=queryer_id,
        background=background,
        min_matches=min_matches,
        match_ids=snapshot_match_ids,
    )
    report_summary = dict(mining)
    report_summary["match_ids"] = snapshot_match_ids
    report_summary["queryer_ids"] = snapshot_queryer_ids
    report_summary["match_total"] = len(snapshot_match_ids)
    report_summary["snapshot"] = {
        "match_ids": snapshot_match_ids,
        "queryer_ids": snapshot_queryer_ids,
        "n_matches": len(snapshot_match_ids),
    }
    generated_at = datetime.now(UTC).isoformat()
    text = render_hotspot_report(
        hotspot=detail["hotspot"],
        queryers=detail["queryers"],
        matches=detail["matches"],
        mining=mining,
        generated_at=generated_at,
        generated_by=actor,
    )
    report_id = f"hreport-{uuid.uuid4().hex[:12]}"
    path = _report_dir(home, hotspot_id) / f"{report_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with HotspotStore(home) as store:
        report = store.add_report(
            report_id,
            hotspot_id,
            queryer_id or "",
            background,
            sha256,
            str(path),
            report_summary,
            actor,
        )
        store.append_event(
            hotspot_id,
            "hotspot.report",
            actor,
            {"report_id": report_id, "sha256": sha256, "background": background},
        )
    return report.model_dump(mode="json")


def list_hotspot_reports(
    home: Path | str, hotspot_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    with HotspotStore(home) as store:
        store.get_hotspot(hotspot_id)
        items = store.list_reports(hotspot_id, limit)
    return [
        {
            key: value
            for key, value in item.model_dump(mode="json").items()
            if key != "summary"
        }
        for item in items
    ]


def _safe_report_path(
    home: Path, raw_path: str, *, hotspot_id: str | None = None
) -> Path:
    root = home / "research" / "hotspots"
    if hotspot_id:
        root = root / hotspot_id
    return safe_path_under_root(
        root,
        raw_path,
        missing_message="hotspot report file is missing or outside the reports root",
    )


def read_hotspot_report(
    home: Path | str, hotspot_id: str, report_id: str | None = None
) -> tuple[HotspotReport, Path, str]:
    home = Path(home)
    with HotspotStore(home) as store:
        if report_id:
            found = store.get_report(report_id)
            if found.hotspot_id != hotspot_id:
                raise KeyError(f"report {report_id} does not belong to hotspot {hotspot_id}")
        else:
            latest = store.latest_report(hotspot_id)
            if latest is None:
                raise KeyError(f"no reports for hotspot: {hotspot_id}")
            found = latest
    path = _safe_report_path(home, found.path, hotspot_id=hotspot_id)
    text = path.read_text(encoding="utf-8")
    actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if not found.sha256 or actual != found.sha256:
        raise ValueError(
            f"hotspot report {found.report_id} sha256 mismatch: "
            f"expected {found.sha256!r}, got {actual}"
        )
    return found, path, text
