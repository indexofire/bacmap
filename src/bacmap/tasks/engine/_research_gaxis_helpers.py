"""DBOS 科研 advstats 沙箱统计与 gaxis 远程图表协作步骤实现（ADR-16 / ADR-22）。"""

from __future__ import annotations

import json
import logging
import os
import socket
from collections.abc import Callable
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)


def _advstats_failure_result(
    home: Path,
    task_id: str,
    params: dict[str, Any],
    message: str,
    *,
    script: str = "",
    image: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> dict[str, Any]:
    """Persist structured failure metadata and ledger entry (ADR-22)."""
    from bacmap.research import advstats
    from bacmap.research.store import ResearchStore

    out_dir = home / "research" / "advstats" / task_id
    method = str(params.get("method", ""))
    summary = advstats.summarize_run(
        None,
        method=method,
        returncode=returncode,
        stderr=stderr,
        result_error=message,
    )
    summary["task_id"] = task_id
    summary.update(
        advstats.artifact_hashes(
            spec=params,
            script=script,
            stderr=stderr,
            payload_text="",
            image=image,
        )
    )
    summary["image"] = image
    result_path = out_dir / "result.json"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        if script:
            (out_dir / "advstats.R").write_text(script, encoding="utf-8")
        (out_dir / "stderr.log").write_text(stderr, encoding="utf-8")
        result_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        logger.warning("could not persist advstats failure artifacts", exc_info=True)
    try:
        with ResearchStore(home) as store:
            store.ledger(
                None,
                "research.advstats",
                str(params.get("submitted_by", "research")),
                advstats.ledger_entry(summary, result_path=result_path),
            )
    except Exception:
        logger.warning("could not persist advstats failure ledger", exc_info=True)
    return {
        "status": "FAILED",
        "analysis": "advstats",
        "message": message,
        "error": summary.get("error", message),
        "script_sha256": summary.get("script_sha256", ""),
        "result": str(result_path),
    }


def _run_advstats_impl(params: dict[str, Any],
    *,
    progress_fn: Callable[..., None],
    run_sandbox_fn: Callable[[Any], Any],
    stopped_output_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any]:
    """advstats（ADR-22）：类型化规格 → bacmap 渲染 R 脚本 → 固定镜像沙箱 → 归一。

    脚本由 bacmap 从类型化参数渲染（非 agent 编写），计划确认即授权，无挖掘门；
    spec/脚本/输出全部留 SHA-256，写入 ``research/advstats/<task_id>/``。
    """
    from bacmap.research import advstats
    from bacmap.research.advstats import AnalysisSpec

    stopped = stopped_output_fn(params)
    if stopped is not None:
        return stopped
    progress_fn(params, "advstats_sandbox")
    home = Path(params["home"])
    task_id = str(params.get("task_id", "")) or "advstats"
    workspace = home / "workspaces" / task_id
    workspace.mkdir(parents=True, exist_ok=True)

    # 数据零拷贝登记（同 mine：SHA256 证据链）→ 只读挂载
    raw_source = str(params.get("data_path", ""))
    try:
        from bacmap.agent.sandbox.access import (
            reject_protected_home_path,
            validate_input_path,
        )

        source = validate_input_path(raw_source)
        reject_protected_home_path(source, home)
    except Exception as exc:
        return _advstats_failure_result(
            home, task_id, params, f"数据表路径未通过安全校验：{exc}"
        )
    if not source.is_file():
        return _advstats_failure_result(
            home, task_id, params, f"数据表不存在：{source}"
        )
    try:
        from bacmap.store.datasets import DatasetRegistry

        registry = DatasetRegistry(home / "gom.sqlite")
        try:
            dataset = registry.register(
                source,
                registered_by=str(params.get("submitted_by", "research")),
                data_class="D2",
            )
        finally:
            registry.close()
    except Exception as exc:
        return _advstats_failure_result(
            home,
            task_id,
            params,
            f"数据表登记失败：{type(exc).__name__}: {exc}",
        )

    try:
        spec: AnalysisSpec = advstats.AnalysisSpec(
            method=params.get("method", "mixed_logistic"),
            data_path=dataset.mount_guest,
            outcome=str(params.get("outcome", "")),
            treatment=str(params.get("treatment", "")),
            predictors=list(params.get("predictors", []) or []),
            confounders=list(params.get("confounders", []) or []),
            group=str(params.get("group", "")),
            time=str(params.get("time", "")),
            event=str(params.get("event", "")),
            alpha=float(params.get("alpha", 0.05)),
        )
        script = advstats.render_r_script(spec)
    except Exception as exc:
        return _advstats_failure_result(
            home,
            task_id,
            params,
            f"统计规格无效：{type(exc).__name__}: {exc}",
        )
    script_path = workspace / "advstats.R"
    script_path.write_text(script, encoding="utf-8")

    from bacmap.agent.sandbox import SandboxSpec

    image = str(params.get("image") or advstats.DEFAULT_IMAGE)
    sandbox_spec = SandboxSpec(
        image=image,
        command=["Rscript", script_path.name],
        workspace=workspace,
        readonly_mounts={str(source): dataset.mount_guest},
        allowed_readonly_roots=(source,),
    )
    try:
        result = run_sandbox_fn(sandbox_spec)
    except Exception as exc:  # 环境级失败带回可操作原因
        logger.exception("advstats sandbox failed to start")
        return _advstats_failure_result(
            home,
            task_id,
            params,
            f"沙箱启动失败：{type(exc).__name__}: {exc}",
            script=script,
            image=image,
        )

    out_dir = home / "research" / "advstats" / task_id
    summary = advstats.prepare_result(
        workspace=workspace,
        out_dir=out_dir,
        task_id=task_id,
        params=params,
        script=script,
        image=image,
        method=str(params.get("method", "")),
        returncode=int(result.returncode),
        stderr=str(getattr(result, "stderr", "") or ""),
    )
    stopped = stopped_output_fn(params)
    if stopped is not None:
        return stopped
    from bacmap.research.store import ResearchStore

    with ResearchStore(home) as store:
        store.ledger(
            None,
            "research.advstats",
            str(params.get("submitted_by", "research")),
            advstats.ledger_entry(summary, result_path=out_dir / "result.json"),
        )
    if not summary["ok"]:
        return {
            "status": "FAILED",
            "analysis": "advstats",
            "message": str(summary.get("error") or "统计模型运行失败"),
            "script_sha256": summary.get("script_sha256", ""),
            "result": str(out_dir / "result.json"),
        }
    return {
        "status": "SUCCEEDED",
        "analysis": "advstats",
        "method": summary["method"],
        "n": summary.get("n"),
        "estimates": summary.get("estimates", []),
        "diagnostics": summary.get("diagnostics", {}),
        "script_sha256": summary.get("script_sha256", ""),
        "result": str(out_dir / "result.json"),
    }


def _is_local_or_private_gaxis_url(url: str) -> bool:
    """ADR-16: gaxis task execution may only target loopback/private HTTP(S) endpoints."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except OSError:
        return False
    addresses = {str(info[4][0]).split("%", 1)[0] for info in infos}
    if not addresses:
        return False
    for raw in addresses:
        try:
            ip = ip_address(raw)
        except ValueError:
            return False
        eff = ip.ipv4_mapped if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None else ip
        if eff.is_unspecified or eff.is_multicast or eff.is_reserved:
            return False
        if not (eff.is_loopback or (eff.is_private and not eff.is_link_local)):
            return False
    return True


def _validate_gaxis_local_path(raw: str, home: Path | None, *, label: str) -> str:
    """Validate local gaxis file path against sandbox input & protected-home rules."""
    from bacmap.agent.sandbox.access import (
        reject_protected_home_path,
        validate_input_path,
    )

    resolved = validate_input_path(raw)
    if home is not None:
        reject_protected_home_path(resolved, home)
    if not resolved.is_file():
        raise ValueError(f"{label} does not exist or is not a regular file: {resolved}")
    return str(resolved)


def _resolve_gaxis_paths(
    action: str, params: dict[str, Any], home: Path | None
) -> tuple[str, str | None, str]:
    """Resolve and confine local file paths referenced by a gaxis task."""
    code_path_val = ""
    data_path_val: str | None = None
    source_val = str(params.get("source", "")).strip()
    if action == "reproduce":
        raw_code = str(params.get("code_path", "")).strip()
        code_path_val = _validate_gaxis_local_path(raw_code, home, label="code_path")
        raw_data = str(params.get("data_path", "")).strip()
        if raw_data:
            data_path_val = _validate_gaxis_local_path(raw_data, home, label="data_path")
    elif source_val:
        low = source_val.lower()
        if low.startswith("file:"):
            parsed_src = urlparse(source_val)
            source_val = _validate_gaxis_local_path(
                unquote(parsed_src.path), home, label="source"
            )
        elif source_val.startswith(("/", "~")) or (
            not low.startswith(("http://", "https://")) and Path(source_val).exists()
        ):
            source_val = _validate_gaxis_local_path(source_val, home, label="source")
    return code_path_val, data_path_val, source_val


def _run_gaxis_action_impl(params: dict[str, Any],
    *,
    progress_fn: Callable[..., None],
    stopped_output_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any]:
    """Run a long gaxis action only after the plan/task was approved."""
    import asyncio

    stopped = stopped_output_fn(params)
    if stopped is not None:
        return stopped
    progress_fn(params, "gaxis_action")
    url = (os.environ.get("BACMAP_GAXIS_URL") or "").strip()
    token = (os.environ.get("BACMAP_GAXIS_TOKEN") or "").strip() or None
    if not url:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "message": "BACMAP_GAXIS_URL is not configured",
        }
    if not _is_local_or_private_gaxis_url(url):
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "message": (
                "ADR-16: BACMAP_GAXIS_URL must be a loopback or private HTTP(S) endpoint"
            ),
        }

    action = str(params.get("gaxis_action", "ingest"))
    home = Path(str(params["home"])) if params.get("home") else None
    try:
        code_path_val, data_path_val, source_val = _resolve_gaxis_paths(
            action, params, home
        )
    except Exception as exc:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "action": action,
            "message": f"gaxis path rejected: {exc}",
        }

    try:
        from gaxis.client import GaxisClient
        from gaxis.models.tools import IngestPaperRequest, ReproduceChartCodeRequest
    except Exception as exc:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "message": f"gaxis client unavailable: {exc}",
        }

    timeout = float(params.get("timeout_s") or 900)

    async def call() -> dict[str, Any]:
        async with GaxisClient(url, token=token, timeout_s=timeout) as client:
            if action == "reproduce":
                result = await client.reproduce_chart_code(
                    ReproduceChartCodeRequest(
                        manifest_id=str(params.get("manifest_id", "")),
                        code_path=code_path_val,
                        data_path=data_path_val,
                        engine=str(params.get("gaxis_engine", "podman")),
                    )
                )
                payload = result.model_dump(mode="json")
                ok = result.run_status == "success"
                return {
                    "status": "SUCCEEDED" if ok else "FAILED",
                    "analysis": "gaxis",
                    "action": "reproduce",
                    "level": result.level,
                    "run_status": result.run_status,
                    "message": result.failure_reason or "reproduced",
                    "outputs": [item.path for item in result.outputs],
                    "lint_ok": result.lint.ok,
                    "result": payload,
                }
            result = await client.ingest_paper(
                IngestPaperRequest(
                    source=source_val,
                    mode=str(params.get("gaxis_mode", "full")),
                    reproduce=str(params.get("gaxis_mode", "full")) == "full",
                )
            )
            return {
                "status": "SUCCEEDED",
                "analysis": "gaxis",
                "action": "ingest",
                "paper_id": result.paper_id,
                "manifest_ids": result.manifest_ids,
                "charts_found": result.charts_found,
                "message": result.message or "ingested",
                "result": result.model_dump(mode="json"),
            }

    stopped = stopped_output_fn(params)
    if stopped is not None:
        return stopped
    try:
        out = asyncio.run(call())
    except Exception as exc:
        return {
            "status": "FAILED",
            "analysis": "gaxis",
            "action": action,
            "message": f"{type(exc).__name__}: {exc}",
        }
    stopped = stopped_output_fn(params)
    if stopped is not None:
        return stopped
    return out
