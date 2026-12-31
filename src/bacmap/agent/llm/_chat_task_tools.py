"""内置对话后端的任务查询与版本化计划工具面（ADR-21）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from pydantic_ai import Tool

from bacmap.agent.chat.agui import CustomEvent
from bacmap.agent.llm._chat_context import (
    _SAFE_SPECIES_DB_NAME_RE,
    _actor_role_def,
    _dump,
    _guard_tool_output_for_ceiling,
    _guard_tool_result,
    _scrub_host_paths,
    _tool_error,
    logger,
)
from bacmap.agent.llm.endpoints import LlmEndpoint
from bacmap.agent.llm.gateway import audit_llm_event, classify_text_data_class
from bacmap.tasks.params import PlannableTask
from bacmap.tools.spec import DataClass


class _TaskTooling:
    """任务查询工具面（按角色分层；D2 以下脱敏，D4 以下经发送前门禁）。"""

    def __init__(
        self,
        engine: Any,
        home: Path,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._engine = engine
        self._home = home
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    _TASK_OPAQUE_KEYS = frozenset(
        {"task_id", "task_type", "state", "created_at", "updated_at", "finished_at"}
    )

    def _redact(self, data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        if self._ceiling >= DataClass.D4:
            return out
        for key in ("params", "params_json", "workspace_path"):
            out.pop(key, None)
        if self._ceiling < DataClass.D2:
            out.pop("submitted_by", None)
            if out.get("message"):
                out["message"] = ""
                out["message_withheld"] = True
        out = _scrub_host_paths(out)
        for key, value in list(out.items()):
            if key in self._TASK_OPAQUE_KEYS or key.endswith("_withheld"):
                continue
            if isinstance(value, str):
                if not value:
                    continue
                classified = classify_text_data_class(value)
            elif isinstance(value, (dict, list)):
                if not value:
                    continue
                classified = classify_text_data_class(_dump(value))
            else:
                continue
            if classified > self._ceiling:
                audit_llm_event(
                    "llm.tool_redact",
                    purpose=self._purpose,
                    endpoint=(
                        self._endpoint.name if self._endpoint is not None else "unknown"
                    ),
                    location=(
                        self._endpoint.location
                        if self._endpoint is not None
                        else "unknown"
                    ),
                    tool="bacmap_task",
                    field=key,
                    data_class=classified,
                    ceiling=self._ceiling,
                    role=self._role,
                    reason="task_field_exceeds_effective_ceiling",
                )
                out[key] = "" if isinstance(value, str) else None
                out[f"{key}_withheld"] = True
        return out

    @_guard_tool_result
    def task_status(self, task_id: str) -> str:
        """查询任务状态（state/step/message）。普通用户仅能查询本人任务。"""
        if not self._actor.can_read_all:
            try:
                task = self._engine.get_task(task_id)
            except KeyError:
                return _dump({"error": "task not found"})
            if task.get("submitted_by") != self._actor.username:
                return _dump({"error": "task not found"})
        try:
            st = self._engine.status(task_id)
        except KeyError:
            return _dump({"error": "task not found"})
        data = self._redact(st.model_dump(mode="json"))
        self._side.append(
            CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": task_id, "state": data.get("state", "")},
            )
        )
        return _dump(data)

    @_guard_tool_result
    def list_tasks(self, limit: int = 20, task_type: str = "") -> str:
        """列出最近的任务（可按类型过滤）。"""
        rows = self._engine.list_tasks(limit, task_type=task_type or "")
        return _dump({"items": [self._redact(dict(r)) for r in rows]})

    def _read_task_params(self, task_id: str) -> dict[str, Any] | None:
        from contextlib import closing

        home = getattr(self._engine, "home", None)
        if not home:
            return None
        db = Path(home) / "tasks.sqlite"
        if not db.is_file():
            return None
        from bacmap.store._sqlite import sqlite_ro_uri

        try:
            with closing(
                sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=5.0)
            ) as conn:
                row = conn.execute(
                    "SELECT params_json FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
        except sqlite3.Error:
            return None
        if row is None or not row[0]:
            return {}
        try:
            parsed = json.loads(str(row[0]))
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _structural_result_class(  # noqa: C901 — ADR-16 任务结果结构分级判定
        self, task_id: str, result: dict[str, Any]
    ) -> DataClass:
        """Derive minimum ADR-16 DataClass for a task's workflow_result."""
        get_task = getattr(self._engine, "get_task", None)
        task: Any = None
        if callable(get_task):
            try:
                task = get_task(task_id)
            except KeyError:
                task = None
        if isinstance(task, dict):
            task_type = str(task.get("task_type") or "").strip().lower()
            raw_params = task.get("params")
            params: dict[str, Any]
            if isinstance(raw_params, dict):
                params = raw_params
            else:
                loaded_params = self._read_task_params(task_id)
                if loaded_params is None:
                    if task_type in {"mine", "research"}:
                        return DataClass.D4
                    params = {}
                else:
                    params = loaded_params
            declared_raw = str(params.get("input_data_class") or "").strip().upper()
            declared = DataClass.D0
            if declared_raw in {"D0", "D1", "D2", "D3", "D4"}:
                declared = DataClass[declared_raw]
            if task_type == "record":
                return DataClass.D4
            if task_type in {"mine", "write"}:
                return max(DataClass.D3, declared)
            if task_type == "research":
                dag_dc = DataClass.D0
                dag_spec = params.get("dag")
                if isinstance(dag_spec, dict) and dag_spec.get("data_class") is not None:
                    raw_dc = dag_spec["data_class"]
                    if isinstance(raw_dc, bool):
                        return DataClass.D4
                    try:
                        dag_dc = DataClass(int(raw_dc))
                    except (TypeError, ValueError):
                        return DataClass.D4
                home = getattr(self._engine, "home", None)
                if home:
                    home_path = Path(home)
                    if (home_path / "research.sqlite").is_file():
                        try:
                            from bacmap.research.dagstore import DagStore

                            with DagStore(home_path) as dstore:
                                run_row = dstore.get_run(task_id)
                        except Exception:
                            logger.warning(
                                "dag run lookup failed for %s; failing closed to D4",
                                task_id,
                                exc_info=True,
                            )
                            return DataClass.D4
                        if run_row is not None and run_row.get("data_class") is not None:
                            row_dc = run_row["data_class"]
                            if isinstance(row_dc, bool):
                                return DataClass.D4
                            try:
                                dag_dc = max(dag_dc, DataClass(int(row_dc)))
                            except (TypeError, ValueError):
                                return DataClass.D4
                return max(DataClass.D2, declared, dag_dc)
            return max(DataClass.D2, declared)
        # Fallback for synthetic stubs without get_task() after status() succeeded:
        if "record" in result:
            return DataClass.D4
        if any(k in result for k in ("draft", "manifest", "artifacts", "repairs")):
            return DataClass.D3
        return DataClass.D2

    @_guard_tool_result
    def task_result(self, task_id: str) -> str:
        """已完成任务的结果摘要（run_id 与门结论）。"""
        try:
            st = self._engine.status(task_id)
            result = self._engine.workflow_result(task_id)
        except KeyError:
            return _dump({"error": "task not found"})
        out: dict[str, Any] = {
            "task_id": task_id,
            "state": st.state.value,
            "finished": result is not None,
        }
        if result is not None:
            if self._ceiling < DataClass.D2:
                out["result_withheld"] = True
            elif self._ceiling < DataClass.D4:
                out["run_id"] = result.get("run_id")
                structural = self._structural_result_class(task_id, result)
                if structural > self._ceiling:
                    audit_llm_event(
                        "llm.tool_redact",
                        purpose=self._purpose,
                        endpoint=(
                            self._endpoint.name if self._endpoint is not None else "unknown"
                        ),
                        location=(
                            self._endpoint.location
                            if self._endpoint is not None
                            else "unknown"
                        ),
                        tool="bacmap_task_result",
                        data_class=structural,
                        ceiling=self._ceiling,
                        role=self._role,
                        reason="workflow_result_task_type_exceeds_ceiling",
                    )
                    out["result_withheld"] = True
                    out["withheld_reason"] = (
                        f"task result requires {structural.name}, exceeding "
                        f"effective ceiling {self._ceiling.name}"
                    )
                    if isinstance(result.get("gates"), dict):
                        raw_gates = result["gates"]
                        if "verdict" in raw_gates:
                            gate_name = str(raw_gates.get("gate") or "gate")
                            out["gates"] = {
                                gate_name: {"verdict": str(raw_gates.get("verdict") or "")}
                            }
                        else:
                            out["gates"] = {
                                str(k): {"verdict": str(v.get("verdict") or "")}
                                for k, v in raw_gates.items()
                                if isinstance(v, dict)
                            }
                    return _dump(out)
                scrubbed = _scrub_host_paths(result)
                serialized = _dump(scrubbed)
                classified = classify_text_data_class(serialized)
                if classified > self._ceiling:
                    audit_llm_event(
                        "llm.tool_redact",
                        purpose=self._purpose,
                        endpoint=(
                            self._endpoint.name if self._endpoint is not None else "unknown"
                        ),
                        location=(
                            self._endpoint.location
                            if self._endpoint is not None
                            else "unknown"
                        ),
                        tool="bacmap_task_result",
                        data_class=classified,
                        ceiling=self._ceiling,
                        role=self._role,
                        reason="workflow_result_exceeds_effective_ceiling",
                    )
                    out["result_withheld"] = True
                    out["withheld_reason"] = (
                        f"result classified as {classified.name} exceeds "
                        f"effective ceiling {self._ceiling.name}"
                    )
                else:
                    out["result"] = scrubbed
            else:
                out["run_id"] = result.get("run_id")
                out["result"] = result
        return _dump(out)

    @_guard_tool_result
    def my_samples(self, query: str = "", limit: int = 20) -> str:
        """列出当前用户自己的样本（严格 owner 隔离）。"""
        if self._ceiling < DataClass.D2:
            return _dump({"withheld": True, "reason": "data ceiling below D2"})
        from bacmap.store.strain_index import StrainGenotypeIndex

        gom_db = self._home / "gom.sqlite"
        if not gom_db.is_file():
            return _dump({"items": [], "total": 0})
        with StrainGenotypeIndex(gom_db) as index:
            items, total = index.sample_page(
                query=query,
                owner_user_id=self._actor.username,
                limit=max(1, min(limit, 100)),
            )
        raw = _dump({"items": items, "total": total})
        return _guard_tool_output_for_ceiling(
            raw,
            self._ceiling,
            tool_name="bacmap_my_samples",
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    @_guard_tool_result
    def my_tasks(self, limit: int = 20, task_type: str = "") -> str:
        """列出当前用户自己提交的任务。"""
        rows = self._engine.list_tasks(
            limit, task_type=task_type or "", submitted_by=self._actor.username
        )
        return _dump({"items": [self._redact(dict(r)) for r in rows]})

    def tools(self) -> list[Tool]:
        tools = [
            Tool(
                self.task_status,
                name="bacmap_task_status",
                description=(
                    "查询任务状态（state: running/succeeded/failed/awaiting_approval/cancelled）。"
                ),
            )
        ]
        if self._actor.can_read_all:
            tools.extend(
                [
                    Tool(
                        self.list_tasks,
                        name="bacmap_list_tasks",
                        description="列出最近的分析/策展/挖掘任务及其状态。",
                    ),
                    Tool(
                        self.task_result,
                        name="bacmap_task_result",
                        description="已完成任务的结果摘要；大文件与报告请在控制台查看。",
                    ),
                ]
            )
        else:
            tools.extend(
                [
                    Tool(
                        self.my_samples,
                        name="bacmap_my_samples",
                        description="列出你自己名下的样本（不含其他用户的数据）。",
                    ),
                    Tool(
                        self.my_tasks,
                        name="bacmap_my_tasks",
                        description="列出你自己提交的任务及状态。",
                    ),
                ]
            )
        return tools


class _PlanTooling:
    """计划工具（ADR-21：模型只能创建/修订/查询；确认只在可信界面）。"""

    def __init__(
        self,
        service: Any,
        engine: Any,
        actor: Any,
        side: Any,
        *,
        ceiling: DataClass = DataClass.D4,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._service = service
        self._engine = engine
        self._actor = actor
        self._side = side
        self._ceiling = ceiling
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    def _card(self, rec: Any) -> dict[str, Any]:
        return {
            "plan_id": rec.plan_id,
            "version": rec.version,
            "state": rec.state.value,
            "plan_hash": rec.plan_hash,
            "short_hash": rec.short_hash,
            "rationale": rec.rationale,
            "tasks": [t.model_dump(mode="json") for t in rec.tasks],
            "task_ids": list(rec.task_ids),
            "created_by": rec.created_by,
            "can_confirm": self._actor.can_confirm_plans,
        }

    def _summary_card(self, rec: Any) -> dict[str, Any]:
        """D0/D1-safe plan summary without D2+ paths, samples, scripts, or rationale."""
        return {
            "plan_id": rec.plan_id,
            "version": rec.version,
            "state": rec.state.value,
            "plan_hash": rec.plan_hash,
            "short_hash": rec.short_hash,
            "task_count": len(rec.tasks),
            "task_types": [str(getattr(t, "task_type", "")) for t in rec.tasks],
            "task_ids": list(rec.task_ids),
            "can_confirm": self._actor.can_confirm_plans,
            "details_withheld": True,
        }

    def _model_card(self, rec: Any) -> dict[str, Any]:
        if self._ceiling < DataClass.D2:
            return self._summary_card(rec)
        card = self._card(rec)
        if self._ceiling < DataClass.D4:
            scrubbed = _scrub_host_paths(card)
            classified = classify_text_data_class(_dump(scrubbed))
            if classified > self._ceiling:
                audit_llm_event(
                    "llm.tool_redact",
                    purpose=self._purpose,
                    endpoint=(
                        self._endpoint.name if self._endpoint is not None else "unknown"
                    ),
                    location=(
                        self._endpoint.location
                        if self._endpoint is not None
                        else "unknown"
                    ),
                    tool="bacmap_plan",
                    data_class=classified,
                    ceiling=self._ceiling,
                    role=self._role,
                    reason="plan_card_exceeds_effective_ceiling",
                )
                return self._summary_card(rec)
            return scrubbed
        return card

    def _emit(self, rec: Any) -> None:
        card = self._card(rec)
        self._side.append(CustomEvent(name="bacmap.plan_card", value=card))
        for tid in rec.task_ids:
            self._side.append(
                CustomEvent(
                    name="bacmap.task_ref",
                    value={"task_id": tid, "plan_id": rec.plan_id},
                )
            )

    def _maybe_auto_confirm(self, rec: Any) -> Any:
        if not self._actor.can_confirm_plans:
            return rec
        from bacmap.interfaces.mcp.confirm import auto_confirm_allows

        if auto_confirm_allows(Path(self._engine.home), rec.tasks):
            return self._service.confirm(
                rec.plan_id, rec.version, rec.plan_hash, "policy:auto-confirm"
            )
        return rec

    @staticmethod
    def _species_db_host_path(selector: str) -> str | None:
        """Return the host path component of a species_db selector, or None if named DB."""
        from bacmap.core.analysis.species_modes import SINGLE_SPECIES_MODES

        token = str(selector or "").strip()
        prefix, sep, rest = token.partition(":")
        target = rest.strip() if (sep and prefix in SINGLE_SPECIES_MODES) else token
        if _SAFE_SPECIES_DB_NAME_RE.fullmatch(target) and ".." not in target:
            return None
        return target

    def _safe_error_reply(
        self, payload: dict[str, Any], *, tool_name: str = "bacmap_plan"
    ) -> str:
        if self._ceiling >= DataClass.D4:
            return _dump(payload)
        scrubbed = _scrub_host_paths(payload)
        return _guard_tool_output_for_ceiling(
            _dump(scrubbed),
            self._ceiling,
            tool_name=tool_name,
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    def _check_user_tasks(self, tasks: list[Any]) -> str | None:  # noqa: C901 — 计划任务权限与宿主路径集中校验
        from bacmap.agent.sandbox.access import (
            InputPathError,
            reject_protected_home_path,
            validate_input_path,
        )
        from bacmap.core.pipeline.definitions import SAFE_PIPELINE_NAME_RE
        from bacmap.tasks.params import (
            AnalyzeParams,
            MineParams,
            ReanalyzeParams,
            ResearchParams,
        )

        home_root = Path(self._engine.home).resolve()
        for t in tasks:
            if (
                isinstance(t, AnalyzeParams)
                and t.pipeline
                and not SAFE_PIPELINE_NAME_RE.match(t.pipeline)
            ):
                return _dump(
                    {
                        "error": "Web 对话中的 analyze 计划仅允许引用已注册的流程模板名称，"
                        "不允许传入宿主本地 YAML 文件路径"
                    }
                )
            host_paths: list[str] = []
            if isinstance(t, AnalyzeParams):
                host_paths.extend(p for p in (t.fasta_dir, t.fastq_dir) if p)
                for db_sel in t.species_db or ():
                    db_path = self._species_db_host_path(db_sel)
                    if db_path is not None:
                        if not self._actor.can_read_all:
                            return _dump(
                                {
                                    "error": "普通用户角色不能在 species_db 中传入宿主文件路径"
                                }
                            )
                        host_paths.append(db_path)
            elif isinstance(t, MineParams):
                host_paths.extend(p for p in t.input_paths if p)
            elif isinstance(t, ResearchParams):
                host_paths.extend(p for p in (t.data_path, t.code_path) if p)
                src = str(t.source or "").strip()
                if src and not src.lower().startswith(("http://", "https://")):
                    host_paths.append(src)
            for raw_path in host_paths:
                try:
                    resolved = validate_input_path(raw_path)
                    reject_protected_home_path(resolved, home_root)
                except InputPathError as exc:
                    return self._safe_error_reply(
                        {"error": f"rejected plan input path: {exc}"}
                    )
        role_def = _actor_role_def(self._actor)
        if role_def is not None:
            for t in tasks:
                task_type = str(getattr(t, "task_type", ""))
                try:
                    role_def.ensure_task_type_allowed(task_type)
                except PermissionError as exc:
                    return self._safe_error_reply({"error": str(exc)})
        if not self._actor.can_read_all:
            from bacmap.store.catalog import sample_owner

            home = Path(self._engine.home)
            for t in tasks:
                if isinstance(t, AnalyzeParams) and (t.fasta_dir or t.fastq_dir):
                    return _dump(
                        {"error": "普通用户角色不能通过计划访问宿主目录（fasta_dir/fastq_dir）"}
                    )
                if isinstance(t, AnalyzeParams) and t.sample_sheet_id:
                    return _dump(
                        {"error": "普通用户角色不能在对话计划中直接引用 sample_sheet_id"}
                    )
                if isinstance(t, (AnalyzeParams, ReanalyzeParams)) and t.samples:
                    denied = [
                        s
                        for s in t.samples
                        if sample_owner(home, str(s)) != self._actor.username
                    ]
                    if denied:
                        if self._ceiling < DataClass.D2:
                            return _dump(
                                {"error": "存在不属于你的样本，不能纳入计划"}
                            )
                        return self._safe_error_reply(
                            {
                                "error": "以下样本不属于你，不能纳入计划："
                                + ", ".join(denied[:5])
                            }
                        )
        if self._actor.can_confirm_plans:
            return None
        for t in tasks:
            if str(getattr(t, "task_type", "")) not in ("analyze", "reanalyze"):
                return _dump(
                    {
                        "error": "你的角色只能创建 analyze/reanalyze 类型的计划；"
                        "其他类型请由 analyst/admin 创建"
                    }
                )
        return None

    def _run_guarded(self, fn: Any) -> str:
        from bacmap.application.errors import ApplicationError

        try:
            rec = fn()
        except ApplicationError as exc:
            return self._safe_error_reply(exc.to_dict())
        except Exception as exc:
            return _tool_error(exc, "plan_tool_error")
        self._emit(rec)
        return _dump(self._model_card(rec))

    @_guard_tool_result
    def create_plan(self, tasks: list[PlannableTask], rationale: str = "") -> str:
        """创建分析计划。计划创建后必须由用户在控制台确认才会执行；你不能自行确认。
        对于 analyze 任务，可根据用户提出的数据前提灵活配置 skip_steps（如输入已是
        clean data 时传 ['qc'] 跳过 fastp）、tool_params（白名单 fastp/shovill/flye/
        unicycler 参数，如 flye.min_overlap=0 使用默认 auto、flye.ont_mode='raw'）
        与 input_assumptions（留痕说明），让用户在计划卡片上核对后确认。"""
        rejected = self._check_user_tasks(tasks)
        if rejected is not None:
            return rejected

        def _do() -> Any:
            rec = self._service.create(tasks, rationale, self._actor.username)
            return self._maybe_auto_confirm(rec)

        return self._run_guarded(_do)

    @_guard_tool_result
    def revise_plan(self, plan_id: str, tasks: list[PlannableTask], rationale: str = "") -> str:
        """修订未确认/已拒绝的计划（产生新版本，旧版本作废）。"""
        rejected = self._check_user_tasks(tasks)
        if rejected is not None:
            return rejected
        from bacmap.application.errors import ApplicationError

        try:
            existing = self._service.get(plan_id)
        except ApplicationError as exc:
            return self._safe_error_reply(exc.to_dict(), tool_name="bacmap_revise_plan")
        if not self._actor.can_confirm_plans and existing.created_by != self._actor.username:
            return _dump({"error": "只能修订自己创建的计划"})

        def _do() -> Any:
            rec = self._service.revise(plan_id, tasks, rationale, self._actor.username)
            return self._maybe_auto_confirm(rec)

        return self._run_guarded(_do)

    @_guard_tool_result
    def get_plan(self, plan_id: str, version: int | None = None) -> str:
        """查询计划状态；确认后返回 task_ids 供 bacmap_task_status 跟踪。"""
        from bacmap.application.errors import ApplicationError

        try:
            rec = self._service.get(plan_id, version)
        except ApplicationError as exc:
            return self._safe_error_reply(exc.to_dict(), tool_name="bacmap_get_plan")
        if not self._actor.can_read_all and rec.created_by != self._actor.username:
            return _dump({"error": "plan not found"})
        self._emit(rec)
        return _dump(self._model_card(rec))
