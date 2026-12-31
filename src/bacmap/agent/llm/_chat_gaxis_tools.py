"""内置对话后端的 Gaxis 绘图与 AMR 图形工具面（ADR-16）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic_ai import Tool

from bacmap.agent.chat.agui import CustomEvent
from bacmap.agent.llm._chat_context import (
    _attachment_content_class,
    _dump,
    _guard_tool_output_for_ceiling,
    _scrub_host_paths,
    _tool_error,
    logger,
)
from bacmap.agent.llm.endpoints import LlmEndpoint
from bacmap.tools.spec import DataClass


class _GaxisChatTooling:
    """把可选的 gaxis 上游工具接入 Web 对话（与 MCP 适配器同一套数据级别门控）。

    gaxis 仍是独立进程；这里只做工具注册、JSON 调用和 run 归属校验，不 import 渲染器。
    未设置 ``BACMAP_GAXIS_URL`` 时返回空列表，对话行为完全不变。

    论文 ingest 和代码复现是长任务（网络/沙箱），不在同步聊天里直接开放；
    它们应走 plan/task 审批，避免一轮对话被数分钟的任务阻塞。
    """

    _DEFERRED = frozenset({"ingest_paper", "reproduce_chart_code"})

    def __init__(
        self,
        home: Path,
        engine: Any,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        attachments: list[Any] | None = None,
        *,
        session_id: str = "",
        allow_arbitrary_paths: bool = False,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._home = Path(home)
        self._engine = engine
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._attachments = {str(item.attachment_id): item for item in (attachments or [])}
        self._allow_arbitrary_paths = allow_arbitrary_paths
        self._session = session_id
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role
        self._upstream: Any | None = None

    def _build(self) -> Any:
        if self._upstream is not None:
            return self._upstream
        from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
        from bacmap.interfaces.mcp.upstream.gaxis import build_upstream

        profile = ProfileSpec(
            profile=(
                McpProfile.LOCAL_TRUSTED if self._ceiling >= DataClass.D3 else McpProfile.CLOUD
            ),
            max_data_class=self._ceiling,
            actor=self._actor.username,
        )
        self._upstream = build_upstream(profile, home=self._home)
        return self._upstream

    def _safe_error_reply(self, message: str, *, tool_name: str) -> str:
        if self._ceiling >= DataClass.D4:
            return _dump({"error": message})
        scrubbed = _scrub_host_paths({"error": message})
        return _guard_tool_output_for_ceiling(
            _dump(scrubbed),
            self._ceiling,
            tool_name=tool_name,
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    def _validate_arbitrary_path(self, key: str, raw: str) -> str:
        import stat
        from types import SimpleNamespace

        from bacmap.agent.sandbox.access import (
            InputPathError,
            _reject_sensitive,
            reject_protected_home_path,
        )

        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{key} must be an absolute path")
        resolved = path.resolve(strict=False)
        home_root = self._home.resolve(strict=False)
        try:
            _reject_sensitive(resolved)
            reject_protected_home_path(resolved, home_root)
        except InputPathError as exc:
            raise ValueError(str(exc)) from exc
        if resolved.exists():
            try:
                st = resolved.stat()
            except OSError as exc:
                raise ValueError(f"{key} cannot be accessed: {exc}") from exc
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"{key} must be a regular file")
        if self._ceiling < DataClass.D4:
            if not resolved.is_file():
                raise ValueError(f"{key} must point to an existing regular file")
            content_class = _attachment_content_class(
                SimpleNamespace(path=str(resolved)), stop_above=self._ceiling
            )
            if content_class > self._ceiling:
                raise ValueError(
                    f"{key} content {content_class.name} exceeds "
                    f"effective ceiling {self._ceiling.name}"
                )
        return str(resolved)

    def _resolve_file_arg(self, key: str, raw: str) -> str:
        if raw.startswith("attachment:"):
            attachment = self._attachments.get(raw.removeprefix("attachment:"))
            if attachment is None:
                raise ValueError(f"unknown attachment: {raw}")
            if self._ceiling < DataClass.D4:
                content_class = _attachment_content_class(
                    attachment, stop_above=self._ceiling
                )
                if content_class > self._ceiling:
                    raise ValueError(
                        f"attachment content {content_class.name} exceeds "
                        f"effective ceiling {self._ceiling.name}"
                    )
            return attachment.path
        if not self._allow_arbitrary_paths:
            raise ValueError(f"{key} must be attachment:<id> in chat")
        return self._validate_arbitrary_path(key, raw)

    def _resolve_paths(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Only uploaded attachments may be used as gaxis table paths in chat."""
        resolved = dict(arguments)
        for key in ("data_path", "schema_path", "query_image_path"):
            raw = resolved.get(key)
            if not isinstance(raw, str) or not raw:
                continue
            resolved[key] = self._resolve_file_arg(key, raw)
        inputs = resolved.get("inputs")
        if inputs:
            if not self._allow_arbitrary_paths:
                raise ValueError("input paths are not available in chat; use data_path")
            if not isinstance(inputs, dict) or not all(
                isinstance(value, str) for value in inputs.values()
            ):
                raise ValueError("all input paths must be absolute")
            resolved["inputs"] = {
                key: self._validate_arbitrary_path(f"inputs.{key}", value)
                for key, value in inputs.items()
            }
        return resolved

    def _resolve_amr_paths(
        self, tree_edges_path: str | None, out_dir: str | None
    ) -> tuple[str | None, str | None]:
        tree_edges = (
            self._resolve_file_arg("tree_edges_path", tree_edges_path)
            if tree_edges_path is not None
            else None
        )
        resolved_out: str | None = None
        if out_dir is not None:
            path = Path(out_dir).expanduser()
            if not path.is_absolute():
                raise ValueError("out_dir must be an absolute path")
            target = path.resolve()
            home = self._home.resolve()
            if target != home and home not in target.parents:
                raise ValueError("out_dir must be inside BACMAP_HOME")
            resolved_out = str(target)
        return tree_edges, resolved_out

    def _card_from_payload(
        self,
        payload: dict[str, Any],
        *,
        storage: str,
        run_id: str | None = None,
    ) -> None:
        figure_id = str(payload.get("figure_id") or "")
        if not figure_id:
            return
        paths: dict[str, str] = {}
        if storage == "chat":
            from bacmap.agent.chat.attachments import ChatAttachmentStore

            outputs = payload.get("outputs") or []
            if isinstance(outputs, list):
                paths = ChatAttachmentStore(self._home).save_figure(
                    self._session_id(),
                    figure_id,
                    [item for item in outputs if isinstance(item, dict)],
                )
            if not paths:
                return
        value: dict[str, Any] = {
            "figure_id": figure_id,
            "storage": storage,
            "figure_kind": str(payload.get("kind") or "figure"),
            "analysis_run_id": payload.get("analysis_run_id"),
            "lint_ok": payload.get("lint_ok"),
            "panels": payload.get("panels") or [],
        }
        if run_id:
            value["run_id"] = run_id
        self._side.append(CustomEvent(name="bacmap.figure_ref", value=value))

    def _session_id(self) -> str:
        # The attachment root is session-scoped; the tooling is built per run.
        return self._session

    def _run_visible(self, run_id: str) -> bool:
        """A normal user may only ask for a run from one of their own tasks."""
        if self._actor.can_read_all:
            return True
        from bacmap.store.runs import read_run

        try:
            run = read_run(run_id, self._home / "runs.sqlite")
        except Exception:
            logger.debug("chat gaxis: run lookup failed for %s", run_id, exc_info=True)
            return False
        if run is None or not run.task_id:
            return False
        try:
            task = self._engine.get_task(run.task_id)
        except Exception:
            logger.debug("chat gaxis: task lookup for run %s failed", run_id, exc_info=True)
            return False
        return str(task.get("submitted_by", "")) == self._actor.username

    def _amr_tool(self) -> Tool | None:
        from bacmap.interfaces.mcp.upstream.amr_figure import _render

        async def run(
            run_id: str,
            min_prevalence: float = 0.3,
            min_support: int = 2,
            tree_edges_path: str | None = None,
            tree_annotation: str = "auto",
            out_dir: str | None = None,
        ) -> str:
            if not self._run_visible(run_id):
                return _dump({"error": "run not found"})
            try:
                resolved_tree, resolved_out = self._resolve_amr_paths(
                    tree_edges_path, out_dir
                )
            except ValueError as exc:
                return self._safe_error_reply(
                    str(exc), tool_name="bacmap_chart_amr_summary"
                )
            try:
                text = await _render(
                    {
                        "run_id": run_id,
                        "min_prevalence": min_prevalence,
                        "min_support": min_support,
                        "tree_edges_path": resolved_tree,
                        "tree_annotation": tree_annotation,
                        "out_dir": resolved_out,
                    },
                    home=self._home,
                )
            except Exception as exc:
                return _tool_error(exc, "amr_render_error")
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                return _guard_tool_output_for_ceiling(
                    text,
                    self._ceiling,
                    tool_name="bacmap_chart_amr_summary",
                    endpoint=self._endpoint,
                    purpose=self._purpose,
                    role=self._role,
                )
            if isinstance(payload, dict):
                self._card_from_payload(payload, storage="run", run_id=run_id)
            return _guard_tool_output_for_ceiling(
                text,
                self._ceiling,
                tool_name="bacmap_chart_amr_summary",
                endpoint=self._endpoint,
                purpose=self._purpose,
                role=self._role,
            )

        schema = {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "bacmap results run id",
                },
                "min_prevalence": {
                    "type": "number",
                    "default": 0.3,
                    "description": "drop genes below this sample prevalence",
                },
                "min_support": {
                    "type": "integer",
                    "default": 2,
                    "description": "minimum co-occurrence support",
                },
                "tree_edges_path": {
                    "type": "string",
                    "description": "optional tree_edges.csv (otherwise auto-detect cgMLST)",
                },
                "tree_annotation": {
                    "type": "string",
                    "enum": ["auto", "source", "st", "species", "none"],
                    "default": "auto",
                    "description": "tree colour column for an auto-detected cgMLST tree",
                },
                "out_dir": {
                    "type": "string",
                    "description": "optional output root (defaults under BACMAP_HOME)",
                },
            },
            "required": ["run_id"],
        }
        return Tool.from_schema(
            run,
            name="bacmap_chart_amr_summary",
            description=(
                "[gaxis/D3] Export AMR calls from a bacmap run and render the gaxis "
                "AMR summary composite (network + tree + prevalence)."
            ),
            json_schema=schema,
        )

    def tools(self) -> list[Tool]:
        upstream = self._build()
        if upstream is None:
            return []
        from bacmap.interfaces.mcp.upstream.gaxis import is_exposable_spec

        tools: list[Tool] = []
        for spec in upstream.visible_specs():
            if not is_exposable_spec(spec):
                continue
            if spec.name in self._DEFERRED:
                continue
            data_class = str(spec.data_class)
            if data_class != "D1" and not self._actor.can_read_all:
                continue
            name = f"{upstream.prefix}{spec.name}"

            async def run(_name: str = name, **kwargs: Any) -> str:
                try:
                    resolved = self._resolve_paths(kwargs)
                except ValueError as exc:
                    return self._safe_error_reply(str(exc), tool_name=_name)
                try:
                    text = await upstream.call(_name, resolved)
                except Exception as exc:
                    return _tool_error(exc, "gaxis_tool_error")
                try:
                    payload = json.loads(text)
                except (TypeError, ValueError):
                    return _guard_tool_output_for_ceiling(
                        text,
                        self._ceiling,
                        tool_name=_name,
                        endpoint=self._endpoint,
                        purpose=self._purpose,
                        role=self._role,
                    )
                if isinstance(payload, dict) and payload.get("figure_id"):
                    self._card_from_payload(payload, storage="chat")
                return _guard_tool_output_for_ceiling(
                    text,
                    self._ceiling,
                    tool_name=_name,
                    endpoint=self._endpoint,
                    purpose=self._purpose,
                    role=self._role,
                )

            tools.append(
                Tool.from_schema(
                    run,
                    name=name,
                    description=f"[gaxis/{data_class}] {spec.summary}",
                    json_schema=dict(spec.input_schema),
                )
            )
        if self._actor.can_read_all and self._ceiling >= DataClass.D3:
            amr = self._amr_tool()
            if amr is not None:
                tools.append(amr)
        return tools
