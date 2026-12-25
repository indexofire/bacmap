"""中文监测报告渲染（研究编排层 ``text.report`` 算子，P1 最小版）。

设计约束（见 ``dev/PLAN-research-orchestration.md`` §8）：

- 正文中的每个数值都来自槽位（``slots``），模板不做自由发挥；
- 返回值同时给出 ``slots`` 与 ``claims``（含证据 artifact id），供后续
  数字审计门与证据绑定使用；
- 阴性结果（无关联）与零单元格必须如实呈现，不得省略。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from bacmap.research.models import StatResult

if TYPE_CHECKING:
    from bacmap.research.dag import ResearchDag
    from bacmap.research.dagstore import DagStore
from bacmap.research.render import (
    MISSING_EN,
    MISSING_ZH,
    build_stat_slots,
    format_p_value,
    format_stat_value,
    interpret_stat,
    verdict_en,
    verdict_zh,
)

# 导出目录中图的固定文件名（dag export 写 figure.svg）；报告里的相对链接必须指向它。
FIGURE_EXPORT_NAME = "figure.svg"


def _fmt(value: float | None, digits: int = 2) -> str:
    return format_stat_value(value, digits=digits, missing=MISSING_ZH)


def _fmt_p(value: float | None) -> str:
    return format_p_value(value, missing=MISSING_ZH)


def _verdict(stat: StatResult) -> str:
    return verdict_zh(stat)


def build_slots(
    *,
    run_id: str,
    gene: str,
    drug: str,
    stat: StatResult,
    generated_at: str,
    data_class: int = 2,
    missing: str = MISSING_ZH,
) -> dict[str, Any]:
    return build_stat_slots(
        run_id=run_id,
        gene=gene,
        drug=drug,
        stat=stat,
        generated_at=generated_at,
        data_class=data_class,
        missing=missing,
    )


def _claim_evidence(table_artifact: str, figure_artifact: str) -> list[str]:
    return [item for item in (table_artifact, figure_artifact) if item]


def render_surveillance_report(
    *,
    run_id: str,
    gene: str,
    drug: str,
    stat: StatResult,
    table_artifact: str,
    figure_artifact: str = "",
    generated_at: str | None = None,
    data_class: int = 2,
) -> dict[str, Any]:
    """渲染中文监测报告；返回 markdown + 槽位 + claims（证据绑定）。"""
    stamp = generated_at or datetime.now(UTC).isoformat(timespec="seconds")
    s = build_slots(
        run_id=run_id,
        gene=gene,
        drug=drug,
        stat=stat,
        generated_at=stamp,
        data_class=data_class,
    )

    diagnostics = s["diagnostics"]
    diagnostics_md = (
        "\n".join(f"- {item}" for item in diagnostics) if diagnostics else "- 无"
    )
    figure_md = (
        f"\n![森林图]({FIGURE_EXPORT_NAME})\n"
        if figure_artifact
        else "\n（未附森林图）\n"
    )

    markdown = f"""# {s["gene"]} 与 {s["drug"]} 耐药关联分析报告

| 项目 | 内容 |
|---|---|
| 数据来源 | run `{s["run_id"]}` |
| 数据级别 | D{s["data_class"]} |
| 生成时间 | {s["generated_at"]} |
| 分析方法 | 2×2 列联表 + Woolf 95% 置信区间 |

## 摘要

在纳入分析的 **{s["n"]} 株**菌株中，{s["gene"]} 阳性 {s["gene_pos"]} 株、
阴性 {s["gene_neg"]} 株；{s["drug"]} 耐药 {s["resistant"]} 株、敏感 {s["susceptible"]} 株。

携带 {s["gene"]} 的菌株对 {s["drug"]} 耐药的比值比为 **{s["or"]}**
（95% CI {s["ci_low"]}–{s["ci_high"]}，p={s["p"]}）。{s["verdict"]}。

## 1 材料与方法

### 1.1 数据来源

本报告使用 bacmap 运行记录 `{s["run_id"]}` 的菌株集合；基因存在性来自本地
AMR 基因筛查结果，表型来自本地药敏记录。仅纳入基因与表型均可用的菌株。

### 1.2 统计方法

构建「基因存在 × 表型耐药」2×2 列联表（a={s["a"]}，b={s["b"]}，c={s["c"]}，d={s["d"]}），
估计比值比及其 95% 置信区间；零单元格按 Haldane–Anscombe 0.5 校正。
显著性水平取 α=0.05，未做多重比较校正（单假设）。

## 2 结果

表 1　基因存在性与耐药表型交叉表

| | {s["drug"]} 耐药 | {s["drug"]} 敏感 | 合计 |
|---|---:|---:|---:|
| {s["gene"]} 阳性 | {s["a"]} | {s["b"]} | {s["gene_pos"]} |
| {s["gene"]} 阴性 | {s["c"]} | {s["d"]} | {s["gene_neg"]} |
| 合计 | {s["resistant"]} | {s["susceptible"]} | {s["n"]} |
{figure_md}
## 3 讨论

{s["verdict"]}。关联强度以 OR={s["or"]} 表示；置信区间跨越 1 时提示关联不确定，
应结合样本量、克隆结构（同一克隆株重复计数会高估关联）与耐药机制解释。

## 4 局限

- 本分析为横断面关联，不能推断因果关系。
- 菌株间亲缘关系未校正；同一暴发克隆可能造成非独立观测。
- 基因存在性不等于基因表达；表型判读依赖本地药敏方法与折点。

## 附录 A　诊断信息

{diagnostics_md}

## 附录 B　证据与复现

- 统计结果产物：`{table_artifact}`
- 图产物：`{figure_artifact or "无"}`
- 由 bacmap 研究编排层自动生成；数字均由产物槽位解析，未经语言模型改写。

"""

    evidence = _claim_evidence(table_artifact, figure_artifact)
    claims = [
        {
            "claim_type": "observation",
            "wording": f"纳入 {s['n']} 株菌株完成基因-表型关联分析",
            "evidence": list(evidence),
        },
        {
            "claim_type": "association",
            "wording": (
                f"{s['gene']} 与 {s['drug']} 耐药的 OR={s['or']}"
                f"（95% CI {s['ci_low']}–{s['ci_high']}，p={s['p']}）"
            ),
            "evidence": list(evidence),
        },
        {
            "claim_type": "association",
            "wording": str(s["verdict"]),
            "evidence": list(evidence),
        },
    ]
    return {"markdown": markdown, "slots": s, "claims": claims}


# ---------------------------------------------------------------------------
# 英文 IMRAD 稿（P5）：与中文报告共用槽位与审计门
# ---------------------------------------------------------------------------


def _verdict_en(stat: StatResult) -> str:
    return verdict_en(stat)


def render_imrad_manuscript(
    *,
    run_id: str,
    gene: str,
    drug: str,
    stat: StatResult,
    table_artifact: str,
    figure_artifact: str = "",
    title: str = "",
    generated_at: str | None = None,
    data_class: int = 2,
) -> dict[str, Any]:
    """IMRAD 稿（英文）；数字全部来自槽位，不含文献引用。"""
    stamp = generated_at or datetime.now(UTC).isoformat(timespec="seconds")
    s = build_slots(
        run_id=run_id,
        gene=gene,
        drug=drug,
        stat=stat,
        generated_at=stamp,
        data_class=data_class,
        missing=MISSING_EN,
    )
    reading = interpret_stat(stat)
    verdict = verdict_en(stat)
    if not reading.estimable:
        discussion_en = (
            f"In this batch, the data were insufficient to estimate an association between"
            f" {gene} carriage and {drug} resistance at α=0.05; neither a direction of"
            f" effect nor statistical significance can be claimed."
        )
        conclusion_en = (
            "These data were insufficient to estimate the local gene–phenotype relationship"
            " and do not provide a baseline for genomic resistance prediction."
        )
    elif reading.significant and reading.direction == "resistance":
        discussion_en = (
            f"In this batch, {gene} carriage was statistically significantly associated with"
            f" {drug} resistance at α=0.05 (OR > 1), consistent with higher odds of resistance"
            f" among carriers."
        )
        conclusion_en = (
            "These data quantify a statistically significant positive local gene–phenotype"
            " association and provide a candidate baseline for genomic resistance prediction"
            " that requires external validation."
        )
    elif reading.significant and reading.direction == "susceptibility":
        discussion_en = (
            f"In this batch, {gene} carriage was statistically significantly associated with"
            f" {drug} susceptibility at α=0.05 (OR < 1), indicating lower odds of resistance"
            f" among carriers; this direction does not support {gene} as a resistance marker."
        )
        conclusion_en = (
            "These data quantify a statistically significant inverse local gene–phenotype"
            " association (carriage with susceptibility) and do not support using this gene"
            " alone as a resistance prediction marker."
        )
    else:
        discussion_en = (
            f"In this batch, no statistically significant association between {gene} carriage"
            f" and {drug} resistance was observed at α=0.05."
        )
        conclusion_en = (
            "These data did not show a statistically significant local gene–phenotype"
            " association and do not establish a baseline for genomic resistance prediction."
        )
    manuscript_title = title or (
        f"Association between {gene} carriage and {drug} resistance "
        f"in a routine surveillance batch"
    )
    diagnostics = s["diagnostics"]
    diagnostics_md = (
        "\n".join(f"- {item}" for item in diagnostics) if diagnostics else "- None"
    )
    figure_md = (
        f"\n![Figure 1]({FIGURE_EXPORT_NAME})\n\n"
        "**Figure 1.** Forest plot of the association.\n"
        if figure_artifact
        else ""
    )

    markdown = f"""# {manuscript_title}

**Running title:** {gene} and {drug} resistance

## Abstract

**Background.** Antimicrobial resistance surveillance increasingly relies on genomic
predictors, but the strength of individual gene–phenotype associations must be quantified
in local populations before they inform practice.

**Methods.** We analysed {s["n"]} isolates from surveillance run `{s["run_id"]}`. Carriage of
{s["gene"]} was cross-tabulated against {s["drug"]} susceptibility. We estimated the odds
ratio (OR) with a Woolf 95% confidence interval (CI) and tested the association at α=0.05.

**Results.** {s["gene"]} was detected in {s["gene_pos"]} isolates; {s["resistant"]} isolates
were resistant to {s["drug"]}. The OR was {s["or"]} (95% CI {s["ci_low"]}–{s["ci_high"]},
p={s["p"]}). {verdict.capitalize()}.

**Conclusions.** {conclusion_en}

## Introduction

Genomic surveillance of bacterial pathogens generates gene presence calls alongside
phenotypic susceptibility testing. Translating the former into the latter requires
population-specific estimates of association, because resistance mechanisms vary by
lineage, plasmid background and setting. Here we estimate the association between
{s["gene"]} carriage and {s["drug"]} resistance in a single routine surveillance batch.

## Methods

### Data source

Isolates were drawn from bacmap analysis run `{s["run_id"]}`. Gene presence was taken from
the local AMR gene screen and phenotype from local susceptibility records. Only isolates
with both a gene call and an interpretable phenotype were analysed.

### Statistical analysis

A 2×2 table was constructed (a={s["a"]}, b={s["b"]}, c={s["c"]}, d={s["d"]}). The odds ratio
and its Woolf 95% CI were estimated; zero cells were handled with the Haldane–Anscombe 0.5
correction. The significance level was α=0.05. No adjustment for multiple comparisons was
applied (single hypothesis).

## Results

Of {s["n"]} isolates, {s["gene_pos"]} carried {s["gene"]} and {s["resistant"]} were resistant
to {s["drug"]}. The cross-tabulation is shown in Table 1.

**Table 1.** {s["gene"]} carriage by {s["drug"]} susceptibility.

| | Resistant | Susceptible | Total |
|---|---:|---:|---:|
| {s["gene"]} positive | {s["a"]} | {s["b"]} | {s["gene_pos"]} |
| {s["gene"]} negative | {s["c"]} | {s["d"]} | {s["gene_neg"]} |
| Total | {s["resistant"]} | {s["susceptible"]} | {s["n"]} |
{figure_md}
The estimated OR was {s["or"]} (95% CI {s["ci_low"]}–{s["ci_high"]}, p={s["p"]}).
{verdict.capitalize()}.

## Discussion

{discussion_en} The point estimate should be interpreted alongside its confidence interval,
which reflects the limited sample size and the zero-cell correction where applicable.

## Limitations

- The design is cross-sectional; no causal inference is possible.
- Isolates are not corrected for clonal relatedness; repeated outbreak clones can inflate
  apparent associations.
- Gene presence is not gene expression, and phenotype depends on local testing methods and
  breakpoints.

## Data availability

All inputs are local (data class D{s["data_class"]}). Statistical results are stored as artifact
`{table_artifact}`; the analysis is reproducible from the run identifier and the parameters above.

## Diagnostics

{diagnostics_md}

"""

    evidence = _claim_evidence(table_artifact, figure_artifact)
    claims = [
        {
            "claim_type": "observation",
            "wording": f"{s['n']} isolates had both a gene call and a phenotype",
            "evidence": list(evidence),
        },
        {
            "claim_type": "association",
            "wording": (
                f"OR={s['or']} (95% CI {s['ci_low']}-{s['ci_high']}, p={s['p']})"
            ),
            "evidence": list(evidence),
        },
        {
            "claim_type": "association",
            "wording": verdict,
            "evidence": list(evidence),
        },
    ]
    return {"markdown": markdown, "slots": s, "claims": claims}


def _node_outputs(row: dict[str, Any]) -> dict[str, str]:
    raw = json.loads(str(row.get("outputs_json") or "{}"))
    return {str(k): str(v) for k, v in raw.items()}


def _select_text_node(
    *,
    task_id: str,
    node_id: str | None,
    dag: ResearchDag | None,
    succeeded: dict[str, dict[str, Any]],
    text_by_node: dict[str, str],
) -> str:
    if node_id is not None:
        if node_id not in text_by_node:
            raise ValueError(
                f"node {node_id!r} has no successful Text artifact for task {task_id}"
            )
        return node_id
    if dag is not None:
        dag_ids = [node.id for node in dag.nodes]
        order = {nid: idx for idx, nid in enumerate(dag_ids)}
        referenced: set[str] = set()
        for node in dag.nodes:
            for input_ref in node.inputs.values():
                src, _, _port = input_ref.partition(".")
                if src:
                    referenced.add(src)
        terminals = [nid for nid in dag_ids if nid not in referenced]
        candidates = sorted(
            (nid for nid in terminals if nid in text_by_node),
            key=order.__getitem__,
        )
    else:
        candidates = [nid for nid in succeeded if nid in text_by_node]
    if not candidates:
        raise ValueError(f"no terminal Text artifact for task {task_id}")
    if len(candidates) > 1:
        raise ValueError(
            "multiple terminal Text artifacts for task"
            f" {task_id}: {', '.join(candidates)}; pass node_id explicitly"
        )
    return candidates[0]


def _figure_input_edge(
    store: DagStore,
    task_id: str,
    dag: ResearchDag | None,
    selected_node: str,
) -> tuple[str, str]:
    if dag is None:
        return "", ""
    dag_node = next((item for item in dag.nodes if item.id == selected_node), None)
    if dag_node is None:
        return "", ""
    figure_ref = dag_node.inputs.get("figure")
    if not figure_ref:
        return "", ""
    src_id, _, src_port = figure_ref.partition(".")
    src_outputs = store.node_outputs(task_id, src_id)
    artifact_id = src_outputs.get(src_port, "")
    if not artifact_id:
        raise ValueError(
            f"node {selected_node!r} figure input {figure_ref!r} has no artifact"
        )
    return src_id, artifact_id


def _evidence_ids(text_payload: dict[str, Any]) -> list[str]:
    evidence: list[str] = []
    for claim in list(text_payload.get("claims") or []):
        if isinstance(claim, dict):
            evidence.extend(str(item) for item in (claim.get("evidence") or []))
    return evidence


def _resolve_figure_artifact(
    *,
    artifacts: dict[str, dict[str, Any]],
    evidence: list[str],
    figure_from_edge: str,
    text_artifact_id: str,
) -> str:
    if figure_from_edge:
        if not evidence or figure_from_edge not in evidence:
            raise ValueError(
                f"figure artifact {figure_from_edge} is not bound by the Text claims evidence"
            )
        return figure_from_edge
    linked = [
        artifact_id
        for artifact_id in dict.fromkeys(evidence)
        if artifact_id in artifacts
        and str(artifacts[artifact_id].get("type")) == "Figure"
    ]
    if len(linked) > 1:
        raise ValueError(
            f"Text artifact {text_artifact_id} references multiple Figure artifacts:"
            f" {', '.join(linked)}"
        )
    return linked[0] if linked else ""


def _verified_svg_payload(
    store: DagStore,
    *,
    artifacts: dict[str, dict[str, Any]],
    figure_artifact_id: str,
    task_id: str,
    text_payload: dict[str, Any],
) -> dict[str, Any]:
    if not figure_artifact_id:
        markdown = str(text_payload.get("markdown") or "")
        if f"]({FIGURE_EXPORT_NAME})" in markdown:
            raise ValueError(
                "report links figure.svg but no Figure artifact is bound to the Text claims"
            )
        return {}
    artifact_row = artifacts.get(figure_artifact_id)
    if artifact_row is None or str(artifact_row.get("type")) != "Figure":
        raise ValueError(
            f"artifact {figure_artifact_id} is not a Figure artifact for task {task_id}"
        )
    loaded_figure = store.load_artifact(figure_artifact_id)["value"]
    if not isinstance(loaded_figure, dict):
        raise ValueError(f"Figure artifact {figure_artifact_id} is not an object")
    if loaded_figure.get("format") != "svg":
        raise ValueError(
            f"Figure artifact {figure_artifact_id} format is"
            f" {loaded_figure.get('format')!r}, expected 'svg'"
        )
    svg = loaded_figure.get("data")
    if not isinstance(svg, str) or not svg.strip():
        raise ValueError(
            f"Figure artifact {figure_artifact_id} does not contain SVG data"
        )
    from bacmap.research.figure_checks import validate_svg_bytes

    problems = validate_svg_bytes(svg.encode("utf-8"))
    if problems:
        raise ValueError(
            f"Figure artifact {figure_artifact_id} failed SVG safety validation: "
            + "; ".join(problems)
        )
    return dict(loaded_figure)


def select_export_selection(
    store: DagStore,
    task_id: str,
    *,
    node_id: str | None = None,
    dag: ResearchDag | None = None,
) -> dict[str, Any]:
    """Resolve the Text/Figure pair for a task export along the DAG edge/claims.

    The CLI export path used to pick an arbitrary last Text and last Figure by
    insertion rowid.  This helper makes the choice deterministic and verified:

    - terminal Text nodes come from the DAG (or the single successful Text node);
    - multiple candidates require an explicit ``node_id``;
    - the figure is the selected node's ``figure`` input (or a unique Figure in
      the Text ``claims.evidence`` when no DAG is supplied);
    - the figure payload must be ``format == "svg"`` and the artifact id must be
      bound by the edge or by the Text claims evidence.
    """
    node_by_id = {str(row["node_id"]): row for row in store.node_rows(task_id)}
    succeeded = {
        key: row for key, row in node_by_id.items() if str(row.get("state")) == "succeeded"
    }
    artifacts = {
        str(row["artifact_id"]): row for row in store.list_artifacts(task_id)
    }
    text_by_node: dict[str, str] = {}
    for nid, row in succeeded.items():
        for artifact_id in _node_outputs(row).values():
            artifact = artifacts.get(artifact_id)
            if artifact is not None and str(artifact.get("type")) == "Text":
                text_by_node[nid] = artifact_id

    selected_node = _select_text_node(
        task_id=task_id,
        node_id=node_id,
        dag=dag,
        succeeded=succeeded,
        text_by_node=text_by_node,
    )
    text_artifact_id = text_by_node[selected_node]
    text_payload = store.load_artifact(text_artifact_id)["value"]
    if not isinstance(text_payload, dict):
        raise ValueError(f"Text artifact {text_artifact_id} is not an object")
    claims = list(text_payload.get("claims") or [])
    evidence = _evidence_ids(text_payload)
    figure_node, figure_from_edge = _figure_input_edge(
        store, task_id, dag, selected_node
    )
    figure_artifact_id = _resolve_figure_artifact(
        artifacts=artifacts,
        evidence=evidence,
        figure_from_edge=figure_from_edge,
        text_artifact_id=text_artifact_id,
    )
    figure_payload = _verified_svg_payload(
        store,
        artifacts=artifacts,
        figure_artifact_id=figure_artifact_id,
        task_id=task_id,
        text_payload=text_payload,
    )
    template = str(text_payload.get("template") or "surveillance-zh")
    filename = "manuscript.md" if template.startswith("imrad") else "report.md"
    return {
        "text_node": selected_node,
        "text_artifact": text_artifact_id,
        "text": dict(text_payload),
        "template": template,
        "filename": filename,
        "claims": claims,
        "figure_node": figure_node,
        "figure_artifact": figure_artifact_id,
        "figure": figure_payload or None,
    }
