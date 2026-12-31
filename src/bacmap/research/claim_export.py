"""Claim 证据导出（v1.10.84）。

把 Claim 详情页的证据（报告/会话、证据边、审核账本）固化为 Markdown，落盘到
``$BACMAP_HOME/research/claims/<claim_id>/exports/<export_id>.md``（0600），并在
``research_claim_exports`` 记录 SHA256 与导出者/时间，便于归档、审阅与投稿附件。

边界：导出是证据快照，不改变 Claim 状态、不自动批准、不替代人工审核。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap import __version__
from bacmap.research.hotspot_report import (
    markdown_cell,
    markdown_table,
    render_enrichment_table,
    safe_path_under_root,
)
from bacmap.research.models import ClaimExport
from bacmap.research.reference_format import format_vancouver
from bacmap.research.service import ResearchObjectService
from bacmap.research.store import (
    ResearchObjectStore,
    research_transaction,
    safe_confined_path,
    safe_entity_root,
)


def _inline(value: Any) -> str:
    return " ".join(str(value or "").splitlines()).strip()


def _cell(value: Any, limit: int = 200) -> str:
    return markdown_cell(value, limit)


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    return markdown_table(headers, rows, cell_limit=200)


def _fmt(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "NA"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(num):
        return "NA"
    return format(num, ".3g")


def _ci_text(row: dict[str, Any]) -> str:
    low_text, high_text = _fmt(row.get("ci_low")), _fmt(row.get("ci_high"))
    return (
        f"{low_text}–{high_text}"
        if low_text != "NA" and high_text != "NA"
        else "NA"
    )


def _ledger_payload_text(row: dict[str, Any]) -> str:
    raw = row.get("payload_json")
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return "{}"
        try:
            return json.dumps(json.loads(stripped), ensure_ascii=False)
        except json.JSONDecodeError:
            return stripped
    if raw is not None:
        return json.dumps(raw, ensure_ascii=False)
    return json.dumps(row.get("payload") or {}, ensure_ascii=False)


def render_claim_evidence(
    context: dict[str, Any],
    *,
    generated_at: str,
    generated_by: str,
) -> str:
    claim = context["claim"]
    lines = [
        f"# Claim 证据导出：{_inline(claim.get('wording', ''))}",
        "",
        "> 本文件是 Claim 的证据快照，用于归档/审阅；不改变 Claim 状态，也不替代人工审核。",
        "",
        "## 1. Claim",
        "",
        _table(
            ["字段", "值"],
            [
                ["Claim ID", claim.get("claim_id", "")],
                ["Study", claim.get("study_id", "")],
                ["类型", claim.get("claim_type", "")],
                ["证据等级", claim.get("evidence_level", "")],
                ["状态", claim.get("status", "")],
                ["表述", claim.get("wording", "")],
                ["创建者", claim.get("created_by", "")],
                ["创建时间", claim.get("created_at", "")],
                ["审核人", claim.get("reviewed_by", "")],
                ["审核时间", claim.get("reviewed_at", "")],
                ["审核意见", claim.get("message", "")],
                ["导出时间", generated_at],
                ["导出者", generated_by],
                ["bacmap 版本", __version__],
            ],
        ),
        "",
    ]
    missing_evidence = list(context.get("missing_evidence") or [])
    if missing_evidence:
        lines.extend(
            [
                "## 1b. 缺失证据",
                "",
                *[
                    f"- {markdown_cell(item, limit=400)}"
                    for item in missing_evidence
                ],
                "",
            ]
        )

    report = context.get("report")
    if report:
        summary = report.get("summary") or {}
        lines.extend(
            [
                "## 2. 热点报告证据",
                "",
                _table(
                    ["字段", "值"],
                    [
                        ["报告 ID", report.get("report_id", "")],
                        ["SHA256", report.get("sha256", "")],
                        ["热点", report.get("hotspot_id", "")],
                        ["背景模式", report.get("background", "")],
                        ["生成时间", report.get("created_at", "")],
                        ["命中", summary.get("n_matches", 0)],
                        ["命中菌株", summary.get("n_unique_strains", 0)],
                        ["背景菌株", summary.get("n_background", 0)],
                    ],
                ),
                "",
                "### Top 基因富集",
                "",
            ]
        )
        enrichment = (summary.get("genes") or {}).get("enrichment", [])
        lines.append(
            render_enrichment_table(
                enrichment, ci_formatter=_ci_text, cell_limit=200
            )
        )
        lines.append("")

    session = context.get("session")
    if session:
        session_row = session.get("session") or {}
        result = session.get("result") or {}
        lines.extend(
            [
                "## 3. 研究会话证据",
                "",
                _table(
                    ["字段", "值"],
                    [
                        ["会话 ID", session_row.get("session_id", "")],
                        ["分析类型", session_row.get("analysis_type", "")],
                        ["状态", session_row.get("status", "")],
                        ["标签", session_row.get("label", "")],
                        ["创建时间", session_row.get("created_at", "")],
                    ],
                ),
                "",
                "### 关联结果",
                "",
            ]
        )
        assoc_rows = list(result.get("rows") or [])
        stat = session.get("stat")
        if not assoc_rows and isinstance(stat, dict) and stat:
            assoc_rows = [
                {
                    "exposure": session_row.get("gene") or "—",
                    "outcome": session_row.get("test_name") or "—",
                    "odds_ratio": stat.get("odds_ratio"),
                    "ci_low": stat.get("ci_low"),
                    "ci_high": stat.get("ci_high"),
                    "p_value": stat.get("p_value"),
                    "q_value": stat.get("q_value"),
                    "n": stat.get("n", 0),
                }
            ]
        lines.append(
            _table(
                ["暴露", "结局", "OR", "95% CI", "p", "q", "n"],
                [
                    [
                        row.get("exposure", ""),
                        row.get("outcome", ""),
                        _fmt(row.get("odds_ratio")),
                        _ci_text(row),
                        _fmt(row.get("p_value")),
                        _fmt(row.get("q_value")),
                        row.get("n", 0),
                    ]
                    for row in assoc_rows
                ],
            )
        )
        lines.append("")

    lines.extend(["## 4. 证据边", ""])
    edges = context.get("edges") or []
    lines.append(
        _table(
            ["关系", "目标", "原因", "创建者", "时间"],
            [
                [
                    edge.get("edge_type", ""),
                    f"{edge.get('dst_type', '')}:{edge.get('dst_id', '')}",
                    edge.get("reason", ""),
                    edge.get("created_by", ""),
                    edge.get("created_at", ""),
                ]
                for edge in edges
            ],
        )
    )

    lines.extend(["", "## 5. 参考文献", ""])
    references = context.get("references") or []
    lines.append(
        _table(
            ["引用 ID", "角色", "标题", "作者", "期刊", "年份", "DOI/PMID"],
            [
                [
                    ref.get("reference_id", ""),
                    ref.get("role", "supporting"),
                    ref.get("title", ""),
                    ref.get("authors", ""),
                    ref.get("journal", ""),
                    ref.get("year", ""),
                    ref.get("doi", "") or ref.get("pmid", ""),
                ]
                for ref in references
            ],
        )
    )
    if not references:
        lines.extend(["", "（未引用已登记文献。）"])
    else:
        lines.extend(["", "### 引用文本", ""])
        lines.extend(
            f"{index}. {format_vancouver(ref)}"
            for index, ref in enumerate(references, start=1)
        )
    lines.extend(["", "## 6. 审核账本", ""])
    ledger = context.get("ledger") or []
    lines.append(
        _table(
            ["事件", "操作者", "时间", "载荷"],
            [
                [
                    row.get("event", ""),
                    row.get("actor", ""),
                    row.get("at", ""),
                    _ledger_payload_text(row),
                ]
                for row in ledger
            ],
        )
    )

    evidence_json = json.dumps(
        claim.get("evidence") or {}, ensure_ascii=False, indent=2
    )
    longest_backticks = 0
    current = 0
    for char in evidence_json:
        if char == "`":
            current += 1
            longest_backticks = max(longest_backticks, current)
        else:
            current = 0
    fence = "`" * max(3, longest_backticks + 1)
    lines.extend(
        [
            "",
            "## 7. 原始证据",
            "",
            f"{fence}json",
            evidence_json,
            fence,
            "",
            "## 8. 边界",
            "",
            "- 证据导出不改变 Claim 状态，也不会自动批准 Claim。",
            "- 报告 SHA256 是导出时引用的报告版本；报告后续更新不改变本快照。",
            "- 本文件不包含患者姓名、电话等身份字段。",
            "- Claim 进入 approved_for_export 后引用锁定；本导出只列已登记文献。",
            "- 关联结果、富集 q 值均为筛选性/描述性指标，不建立因果。",
            "",
        ]
    )
    return "\n".join(lines)


def _export_dir(home: Path, claim_id: str) -> Path:
    research_dir = home / "research"
    if research_dir.is_symlink():
        raise ValueError("research root cannot be a symlink")
    claims_dir = research_dir / "claims"
    if claims_dir.is_symlink():
        raise ValueError("claims root cannot be a symlink")
    claims_dir.mkdir(parents=True, exist_ok=True)
    claim_root = safe_entity_root(claims_dir, claim_id, "claim", anchor=home)
    claim_root.mkdir(parents=True, exist_ok=True)
    exports_dir = safe_entity_root(claim_root, "exports", "claim exports", anchor=home)
    exports_dir.mkdir(parents=True, exist_ok=True)
    return exports_dir


def export_claim_evidence(
    home: Path | str,
    claim_id: str,
    *,
    actor: str = "cli",
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    home = Path(home)
    context = ResearchObjectService(home).claim_context(claim_id)
    generated_at = datetime.now(UTC).isoformat()
    text = render_claim_evidence(
        context, generated_at=generated_at, generated_by=actor
    )
    export_id = f"claim-export-{uuid.uuid4().hex[:12]}"
    exports_dir = _export_dir(home, claim_id)
    path = exports_dir / f"{export_id}.md"
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    replaced = False
    try:
        tmp_path.write_text(text, encoding="utf-8")
        with contextlib.suppress(OSError):
            tmp_path.chmod(0o600)
        with research_transaction(home) as conn:  # noqa: SIM117
            with ResearchObjectStore(home, conn=conn) as store:
                export = store.add_claim_export(
                    export_id, claim_id, sha256, str(path), actor
                )
                store._ledger(
                    "claim",
                    claim_id,
                    "claim.exported",
                    actor,
                    {"export_id": export_id, "sha256": sha256},
                )
                os.replace(tmp_path, path)
                replaced = True
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        if replaced:
            path.unlink(missing_ok=True)
        raise
    payload = export.model_dump(mode="json")
    payload["missing_evidence"] = list(context.get("missing_evidence") or [])
    if out_path:
        target = Path(out_path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        out_tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            out_tmp.write_text(text, encoding="utf-8")
            with contextlib.suppress(OSError):
                out_tmp.chmod(0o600)
            os.replace(out_tmp, target)
        except BaseException:
            out_tmp.unlink(missing_ok=True)
            raise
        payload["out"] = str(target)
    return payload


def list_claim_exports(
    home: Path | str, claim_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    from bacmap.research.claims import claim_max_data_class

    with ResearchObjectStore(home) as store:
        claim = store.get_claim(claim_id)
        items = store.list_claim_exports(claim_id, limit)
        if claim_max_data_class(home, claim, conn=store._conn) > 2:
            raise ValueError(
                f"claim {claim_id} evidence exceeds D2; claim evidence export is "
                "limited to D0-D2"
            )
    return [item.model_dump(mode="json") for item in items]


def _safe_path(home: Path, path: str) -> Path:
    return safe_path_under_root(
        home / "research" / "claims",
        path,
        missing_message="claim export file is missing or outside the exports root",
    )


def read_claim_export(
    home: Path | str, claim_id: str, export_id: str | None = None
) -> tuple[ClaimExport, Path, str]:
    home = Path(home)
    from bacmap.research.claims import claim_max_data_class

    with ResearchObjectStore(home) as store:
        claim = store.get_claim(claim_id)
        if export_id:
            found = store.get_claim_export(export_id)
            if found.claim_id != claim_id:
                raise KeyError(f"export {export_id} does not belong to claim {claim_id}")
        else:
            latest = store.latest_claim_export(claim_id)
            if latest is None:
                raise KeyError(f"no exports for claim: {claim_id}")
            found = latest
        if claim_max_data_class(home, claim, conn=store._conn) > 2:
            raise ValueError(
                f"claim {claim_id} evidence exceeds D2; claim evidence export is "
                "limited to D0-D2"
            )
    try:
        claim_root = safe_entity_root(
            home / "research" / "claims", claim_id, "claim", anchor=home
        )
        path = safe_confined_path(
            claim_root,
            found.path,
            unres_root=home / "research" / "claims" / claim_id,
            label="claim export",
        )
    except ValueError as exc:
        raise KeyError(
            "claim export file is missing or outside the claim export directory"
        ) from exc
    if not path.is_file():
        raise KeyError(
            "claim export file is missing or outside the claim export directory"
        )
    text = path.read_text(encoding="utf-8")
    actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if actual != found.sha256:
        raise ValueError(
            f"claim export {found.export_id} sha256 mismatch: recorded "
            f"{found.sha256} actual {actual}"
        )
    return found, path, text
