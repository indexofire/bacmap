"""研究计划器（P3）：把自然语言问题编译成可执行 DAG 草案。

边界（ADR-16/ADR-21）：

- 计划器**只提案**：不创建计划、不确认、不执行；确认仍在 bacmap CLI/Web。
- 计划器只看到算子目录与 run 摘要（D2 元数据），**不接触**样本明细/序列/表型表。
- 出站数据级别由实际载荷内容派生：自由文本问题 + run 摘要取最高级别，
  不得被调用方的 DAG 上限（``max_data_class``）下调；cloud 外发由网关按该级别
  和角色清单（``role="planner"``，仅 local/lan）联合校验，超限 fail-closed。
- 输出必须过 ``ResearchDag`` 的类型校验及全部计划器约束（数据级别、检查点、
  线性执行、run_id 白名单、物种范围）；校验失败把结构化问题回传模型修复，
  最多 ``max_attempts`` 轮。
- 缺关键参数（基因、药物、run_id、时间范围）时**不许猜**：返回澄清问题。

LLM 不可用时抛 ``LlmUnavailableError``，由接口层给出可操作的配置提示。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bacmap.agent.llm.gateway import (
    LlmGateway,
    LlmUnavailableError,
)
from bacmap.agent.llm.gateway import (
    classify_text_data_class as _gateway_classify_text,
)
from bacmap.research.dag import DagValidationError, ResearchDag
from bacmap.research.operators import catalog
from bacmap.research.operators.spec import OperatorError
from bacmap.tools.spec import DataClass

DEFAULT_PURPOSE = "planner"
PLANNER_ROLE = "planner"
PROMPT_VERSION = "planner/2"

_D4_KEYS = frozenset(
    {
        "patient_id",
        "patient_name",
        "patient_age",
        "patient_gender",
        "patient_phone",
        "symptoms",
        "onset_date",
        "diagnosis",
        "outcome",
        "hospital",
        "facility",
        "receiver",
        "submitting_lab",
    }
)


class PlannerConstraints(BaseModel):
    """计划器可见的约束。

    ``max_dag_data_class`` / ``max_operator_data_class`` 只限制生成的 DAG 与算子
    （``max_data_class`` 是兼容别名，同时设置两者）；它们绝不用于下调外发载荷
    的数据级别声明——载荷级别始终由问题与 run 摘要内容派生。
    """

    model_config = ConfigDict(extra="forbid")

    max_data_class: int = Field(
        default=2, ge=0, le=4, description="DAG 与算子的数据级别上限（兼容别名）"
    )
    max_dag_data_class: int = Field(default=2, ge=0, le=4, description="DAG 数据级别上限")
    max_operator_data_class: int = Field(
        default=2, ge=0, le=4, description="算子数据级别上限"
    )
    species: str = ""
    allow_checkpoints: bool = True

    @staticmethod
    def _coerce_limit_for_sync(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and (
                stripped.isdigit()
                or (stripped[0] in "+-" and stripped[1:].isdigit())
            ):
                return int(stripped)
        return None

    @field_validator(
        "max_data_class", "max_dag_data_class", "max_operator_data_class", mode="before"
    )
    @classmethod
    def _reject_bool_limit(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("data class limit must be an integer (0-4), not a boolean")
        return value

    @model_validator(mode="before")
    @classmethod
    def _sync_dag_limit_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        merged = dict(data)
        if "max_data_class" in merged:
            base = merged["max_data_class"]
            merged.setdefault("max_dag_data_class", base)
            merged.setdefault("max_operator_data_class", base)
        elif "max_dag_data_class" in merged or "max_operator_data_class" in merged:
            dag_limit = merged.get(
                "max_dag_data_class",
                merged.get("max_operator_data_class", 2),
            )
            op_limit = merged.get(
                "max_operator_data_class",
                merged.get("max_dag_data_class", 2),
            )
            merged.setdefault("max_dag_data_class", dag_limit)
            merged.setdefault("max_operator_data_class", op_limit)
            dag_int = cls._coerce_limit_for_sync(dag_limit)
            op_int = cls._coerce_limit_for_sync(op_limit)
            if dag_int is not None and op_int is not None:
                merged["max_data_class"] = max(dag_int, op_int)
        return merged


class PlannerOutput(BaseModel):
    """LLM 的结构化输出；dag 为 None 表示需要澄清。"""

    dag: dict[str, Any] | None = Field(
        default=None, description="符合 bacmap.research.dag/1 的 DAG；需要澄清时为 null"
    )
    questions: list[str] = Field(default_factory=list, description="需要用户回答的关键参数")
    rationale: str = Field(default="", description="一句话说明计划思路")


class PlanProposal(BaseModel):
    dag: dict[str, Any] | None = None
    questions: list[str] = Field(default_factory=list)
    rationale: str = ""
    problems: list[str] = Field(default_factory=list)
    attempts: int = 1
    payload_data_class: int = 0
    role: str = PLANNER_ROLE

    @property
    def ok(self) -> bool:
        return self.dag is not None and not self.problems


def classify_text_data_class(text: str | None) -> int:
    """Conservative outbound classification for free text (D2 baseline, D3/D4 via gateway)."""
    value = text or ""
    if not value.strip():
        return 0
    return max(2, int(_gateway_classify_text(value)))


def _nested_data_class(value: Any) -> int:
    """Return the highest ADR-16 data class (0..4) observed across nested structures."""
    if isinstance(value, dict):
        highest = 0
        for key, item in value.items():
            if str(key).strip().lower() in _D4_KEYS:
                return 4
            highest = max(highest, _nested_data_class(item))
            if highest >= 4:
                return 4
        return highest
    if isinstance(value, list):
        highest = 0
        for item in value:
            highest = max(highest, _nested_data_class(item))
            if highest >= 4:
                return 4
        return highest
    if isinstance(value, str):
        return int(_gateway_classify_text(value))
    return 0


def _contains_sensitive_keys(value: Any) -> bool:
    return _nested_data_class(value) >= 4


def planner_payload_data_class(
    question: str,
    runs: list[dict[str, Any]] | None,
    *,
    species: str = "",
) -> int:
    """Actual outbound payload level = max(free-text question, species, run summaries).

    Run summaries are D2 metadata; a caller's ``max_data_class`` (DAG cap) can
    never lower this level.
    """
    level = classify_text_data_class(question)
    if species and species.strip():
        level = max(level, int(_gateway_classify_text(species)))
    if runs:
        level = max(level, 2, _nested_data_class(runs))
    return level


def _catalog_prompt(entries: list[dict[str, Any]] | None = None) -> str:
    items = entries if entries is not None else catalog()
    compact = [
        {
            "ref": item["ref"],
            "doc": item["doc"],
            "inputs": item["inputs"],
            "outputs": item["outputs"],
            "data_class": item["data_class"],
            "params": item["params"].get("properties", {}),
            "required": item["params"].get("required", []),
        }
        for item in items
    ]
    return json.dumps(compact, ensure_ascii=False, indent=1)


def _runs_prompt(runs: list[dict[str, Any]] | None) -> str:
    if not runs:
        return "（未提供 run 列表；如需 run_id 请向用户询问）"
    lines = []
    for run in runs[:10]:
        strains = run.get("strain_ids") or []
        lines.append(
            f"- run_id={run.get('run_id')}  菌株数={len(strains)}  "
            f"开始={run.get('started_at', '')}"
        )
    return "\n".join(lines)


def build_prompt(
    question: str,
    *,
    constraints: PlannerConstraints,
    runs: list[dict[str, Any]] | None,
    entries: list[dict[str, Any]] | None = None,
    repair: list[str] | None = None,
) -> str:
    checkpoint_rule = (
        "允许在关键决策节点设置 checkpoints（例如关联结果出来之后、成文之前）。"
        if constraints.allow_checkpoints
        else "不要设置 checkpoints。"
    )
    species_rule = (
        f"- 物种范围：{constraints.species}。\n" if constraints.species else ""
    )
    repair_section = ""
    if repair:
        repair_section = (
            "\n上一版 DAG 未通过校验，请只修复下列问题后重新输出完整 DAG：\n"
            + "\n".join(f"- {item}" for item in repair)
            + "\n"
        )
    return f"""你是 bacmap 的研究计划器。把用户的研究问题编译成**可执行分析 DAG**。

用户问题：
{question}

可用的既有 run（只能使用这里列出的 run_id，或向用户询问）：
{_runs_prompt(runs)}

约束：
- 数据级别上限：D{constraints.max_data_class}（不得越界）。
{species_rule}- 执行模式：线性（execution.mode="linear"）；不允许嵌套 DAG。
- {checkpoint_rule}
- 节点 op 必须精确等于下面目录中的 ref，禁止发明算子。
- inputs 用 "<节点id>.<端口名>"；每个输入端口都必须连线。
- 缺关键参数（基因名、药物名、run_id、时间范围）时**不要猜测**：
  在 questions 中列出问题并令 dag=null。
- 若问题已足够明确，dag 必须能通过以下校验：端口类型匹配、无环、检查点节点有产物。

算子目录（唯一可用集合）：
{_catalog_prompt(entries)}
{repair_section}
输出要求：dag 为 bacmap.research.dag/1 JSON（含 schema 字段）；rationale 用一句中文说明思路。"""


def _operator_limit_problems(dag: ResearchDag, limit: int) -> list[str]:
    problems: list[str] = []
    for node in dag.nodes:
        try:
            spec = dag.operator_of(node)
        except (OperatorError, ValueError) as exc:
            problems.append(f"node {node.id}: {exc}")
            continue
        if spec.data_class > limit:
            problems.append(
                f"node {node.id}: operator data_class D{spec.data_class} exceeds "
                f"planner max D{limit}"
            )
    return problems


def _run_id_problems(
    dag: ResearchDag, runs: list[dict[str, Any]]
) -> list[str]:
    allowed_run_ids = {
        str(item.get("run_id"))
        for item in runs
        if isinstance(item, dict) and item.get("run_id")
    }
    problems: list[str] = []
    for node in dag.nodes:
        if node.op.split("@", 1)[0] != "cohort.from_run":
            continue
        run_id = node.params.get("run_id")
        if str(run_id) not in allowed_run_ids:
            problems.append(
                f"node {node.id}: run_id {run_id!r} is not in the provided run list"
            )
    return problems


def _species_problems(dag: ResearchDag, species: str) -> list[str]:
    expected = species.strip().lower()
    problems: list[str] = []
    for node in dag.nodes:
        for key in ("species", "organism", "pathogen"):
            raw = node.params.get(key)
            if not isinstance(raw, str) or not raw.strip():
                continue
            actual = raw.strip().lower()
            if expected not in actual and actual not in expected:
                problems.append(
                    f"node {node.id}: species {raw!r} is outside planner "
                    f"species scope {species!r}"
                )
    return problems


def validate_planner_dag(
    dag: ResearchDag,
    constraints: PlannerConstraints,
    runs: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Validate planner-specific constraints on top of ``ResearchDag.validate_dag``."""
    dag_limit = constraints.max_dag_data_class
    operator_limit = constraints.max_operator_data_class
    problems: list[str] = []
    if dag.data_class > dag_limit:
        problems.append(
            f"plan data_class D{dag.data_class} exceeds planner max D{dag_limit}"
        )
    problems.extend(_operator_limit_problems(dag, operator_limit))
    if not constraints.allow_checkpoints and dag.checkpoints:
        problems.append("checkpoints are not allowed by planner constraints")
    if dag.execution.mode != "linear":
        problems.append(
            f"execution.mode={dag.execution.mode!r} is not allowed; "
            "planner requires 'linear'"
        )
    if runs is not None:
        problems.extend(_run_id_problems(dag, runs))
    if constraints.species:
        problems.extend(_species_problems(dag, constraints.species))
    return problems


def propose_dag(
    question: str,
    gateway: LlmGateway,
    *,
    constraints: PlannerConstraints | None = None,
    runs: list[dict[str, Any]] | None = None,
    entries: list[dict[str, Any]] | None = None,
    purpose: str = DEFAULT_PURPOSE,
    max_attempts: int = 3,
) -> PlanProposal:
    """生成 DAG 草案；校验失败自动修复，仍失败则返回带 problems 的提案。"""
    limits = constraints or PlannerConstraints()
    payload_level = planner_payload_data_class(question, runs, species=limits.species)
    from bacmap.agent import roledef

    try:
        planner_role = roledef.load_role_def(PLANNER_ROLE)
        planner_role.ensure_task_type_allowed("research")
    except (OSError, ValueError, PermissionError) as exc:
        raise LlmUnavailableError(f"planner role {PLANNER_ROLE!r} unavailable: {exc}") from exc
    prompt = build_prompt(question, constraints=limits, runs=runs, entries=entries)
    attempts = 0
    problems: list[str] = []
    while attempts < max(1, max_attempts):
        attempts += 1
        attempt_level = max(payload_level, int(_gateway_classify_text(prompt)))
        payload_level = max(payload_level, attempt_level)
        output = gateway.structured(
            purpose=purpose,
            prompt=prompt,
            output_type=PlannerOutput,
            data_class=DataClass(attempt_level),
            role=PLANNER_ROLE,
        )
        if not isinstance(output, PlannerOutput):  # pragma: no cover - 防御
            output = PlannerOutput.model_validate(output)
        if output.dag is None:
            return PlanProposal(
                questions=list(output.questions),
                rationale=output.rationale,
                attempts=attempts,
                payload_data_class=payload_level,
            )
        dag: ResearchDag | None = None
        try:
            dag = ResearchDag.model_validate(output.dag)
            dag.validate_dag()
        except (DagValidationError, ValueError) as exc:
            problems = (
                list(exc.problems)
                if isinstance(exc, DagValidationError)
                else [f"invalid dag: {exc}"]
            )
        else:
            problems = validate_planner_dag(dag, limits, runs)
            if not problems:
                return PlanProposal(
                    dag=dag.model_dump(mode="json", by_alias=True),
                    questions=list(output.questions),
                    rationale=output.rationale,
                    attempts=attempts,
                    payload_data_class=payload_level,
                )
        prompt = build_prompt(
            question,
            constraints=limits,
            runs=runs,
            entries=entries,
            repair=problems,
        )
    return PlanProposal(
        problems=problems or ["planner failed to produce a valid dag"],
        attempts=attempts,
        payload_data_class=payload_level,
    )


def recent_run_summaries(home: Path | str, limit: int = 10) -> list[dict[str, Any]]:
    """最近 run 摘要（只含 run_id/菌株数/时间，D2 元数据）。"""
    from bacmap.store import runs as runs_store

    db = Path(home) / "runs.sqlite"
    if not db.is_file():
        return []
    return runs_store.list_runs(db, limit=limit)
