"""任务终态化：审批副作用 + 工作流状态映射。

从 dbos_engine 拆出的纯编排逻辑——不依赖 DBOS step/workflow 的模块级
身份（恢复语义与测试 monkeypatch 契约要求那些留在 dbos_engine 同模块），
故可自由移动：

- mine/curate 审批通过后的类型专属副作用（``_APPROVE_FINALIZERS`` 分发表）；
- 不可变挖掘产物清单与 curate 发布幂等/门复检；
- 审批最终化 intent 的跨事务收敛；
- DBOS 工作流原始状态 → 任务终态的映射（``_map_workflow_outcome`` 纯函数）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.tasks.spec import Approval, TaskState, TaskType

logger = logging.getLogger(__name__)

# mine 工作区中不属于产物的内部文件（脚本本身与访问面清单）
_MINE_INTERNAL_FILES = {"analysis.py", "context.json"}
_MINE_MANIFEST_SCHEMA = "bacmap.mine_manifest/1"


def _sha256_file(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {path}")
        digest = hashlib.sha256()
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    finally:
        if fd >= 0:
            os.close(fd)


def _find_workspace_symlinks(workspace: Path) -> list[str]:
    """Return workspace-relative paths of any symlinks (excluding real ``repairs/`` internals)."""
    workspace = Path(workspace)
    if workspace.is_symlink():
        return ["<workspace>"]
    if not workspace.is_dir():
        return []
    found: list[str] = []
    for root, dirs, files in os.walk(workspace, followlinks=False):
        root_path = Path(root)
        keep_dirs: list[str] = []
        for name in sorted(dirs):
            candidate = root_path / name
            rel = candidate.relative_to(workspace).as_posix()
            if candidate.is_symlink():
                found.append(rel)
                continue
            if rel == "repairs":
                continue
            keep_dirs.append(name)
        dirs[:] = keep_dirs
        for name in sorted(files):
            candidate = root_path / name
            if candidate.is_symlink():
                found.append(candidate.relative_to(workspace).as_posix())
    return sorted(found)


def _mine_artifacts(workspace: Path, script_sha256: str = "") -> list[dict[str, Any]]:
    """mine 产物清单：递归覆盖工作区所有非内部文件，绑定大小/内容哈希。

    ``_step_mine_run`` 与审批复检共用同一口径；审批最终化会重新计算当前
    工作区清单并与执行时持久化的不可变 manifest 精确比对（多/少/改任一
    文件即拒绝），不再相信可被人修改的现场扫描。
    """
    workspace = Path(workspace)
    if workspace.is_symlink() or not workspace.is_dir():
        return []
    try:
        workspace_root = workspace.resolve(strict=True)
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for root, dirs, files in os.walk(workspace, followlinks=False):
        root_path = Path(root)
        keep_dirs: list[str] = []
        for name in sorted(dirs):
            candidate = root_path / name
            if candidate.is_symlink():
                continue
            rel_dir = candidate.relative_to(workspace).as_posix()
            if rel_dir == "repairs":
                continue
            keep_dirs.append(name)
        dirs[:] = keep_dirs
        for name in sorted(files):
            path = root_path / name
            if path.is_symlink():
                continue
            rel = path.relative_to(workspace).as_posix()
            if rel in _MINE_INTERNAL_FILES or rel.startswith("repairs/"):
                continue
            try:
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                if not path.resolve(strict=True).is_relative_to(workspace_root):
                    continue
                digest = _sha256_file(path)
            except OSError:
                continue
            out.append(
                {
                    "name": rel,
                    "path": rel,
                    "size": int(st.st_size),
                    "sha256": digest,
                    "script_sha256": script_sha256,
                    "reproducible": True,
                }
            )
    out.sort(key=lambda item: str(item["name"]))
    return out


def _build_mine_manifest(
    workspace: Path,
    *,
    script_text: str | None = None,
    sandbox_image: str = "",
    command: list[str] | None = None,
) -> dict[str, Any]:
    """构建完整不可变挖掘 manifest（脚本哈希 + 镜像/命令摘要 + 产物哈希）。"""
    workspace = Path(workspace)
    if workspace.is_symlink():
        return {
            "schema": _MINE_MANIFEST_SCHEMA,
            "script_sha256": "",
            "sandbox_image": sandbox_image,
            "command": list(command or []),
            "artifacts": [],
        }
    script_path = workspace / "analysis.py"
    if script_path.is_symlink():
        script_sha = ""
    elif script_path.is_file():
        try:
            script_sha = _sha256_file(script_path)
        except OSError:
            script_sha = (
                hashlib.sha256(script_text.encode("utf-8")).hexdigest()
                if script_text is not None
                else ""
            )
    elif script_text is not None:
        script_sha = hashlib.sha256(script_text.encode("utf-8")).hexdigest()
    else:
        script_sha = ""
    artifacts = _mine_artifacts(workspace, script_sha)
    return {
        "schema": _MINE_MANIFEST_SCHEMA,
        "script_sha256": script_sha,
        "sandbox_image": sandbox_image,
        "command": list(command or []),
        "artifacts": artifacts,
    }


def _canonical_manifest_sha256(manifest: dict[str, Any]) -> str:
    payload = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _ensure_tasks_db(home: Path) -> Path:
    from bacmap.store.migrations import migrate
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    db = Path(home) / "tasks.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    migrate(db, TASKS_MIGRATIONS)
    return db


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def store_task_manifest(home: Path, task_id: str, manifest: dict[str, Any]) -> None:
    """把任务不可变执行产物 manifest 写入 tasks.sqlite（按 task_id 覆盖为最新一次执行）。"""
    if not task_id:
        return
    db = _ensure_tasks_db(Path(home))
    now = datetime.now(UTC).isoformat()
    payload = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO task_manifests (task_id, manifest_json, created_at, updated_at)"
                " VALUES (?,?,?,?)"
                " ON CONFLICT(task_id) DO UPDATE SET"
                " manifest_json=excluded.manifest_json, updated_at=excluded.updated_at",
                (task_id, payload, now, now),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def load_task_manifest(home: Path, task_id: str) -> dict[str, Any] | None:
    db = Path(home) / "tasks.sqlite"
    if not db.is_file():
        return None
    try:
        from bacmap.store._sqlite import sqlite_ro_uri

        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)) as conn:
            if not _table_exists(conn, "task_manifests"):
                return None
            row = conn.execute(
                "SELECT manifest_json FROM task_manifests WHERE task_id = ?", (task_id,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        loaded = json.loads(str(row[0]))
    except ValueError:
        return None
    return loaded if isinstance(loaded, dict) else None


def load_approval_intent(home: Path, task_id: str) -> dict[str, Any] | None:
    db = Path(home) / "tasks.sqlite"
    if not db.is_file():
        return None
    try:
        from bacmap.store._sqlite import sqlite_ro_uri

        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            if not _table_exists(conn, "approval_finalizations"):
                return None
            row = conn.execute(
                "SELECT * FROM approval_finalizations WHERE task_id = ?", (task_id,)
            ).fetchone()
    except sqlite3.Error:
        return None
    return dict(row) if row is not None else None


def _finalize_mine_approval(
    home: Path, task_id: str, approval: Approval
) -> tuple[TaskState, str]:
    """mine 审批通过后的复检：重算工作区 manifest 并与执行时 manifest 精确比对。"""
    from bacmap.tasks import gates as _gates

    stored = load_task_manifest(home, task_id)
    if stored is None:
        return TaskState.FAILED, "mining gate rejected: artifact manifest missing; cannot verify"
    workspace = Path(home) / "workspaces" / task_id
    if workspace.is_symlink() or not workspace.is_dir():
        return (
            TaskState.FAILED,
            "mining gate rejected: workspace missing or symlinked; cannot verify",
        )
    unsafe_symlinks = _find_workspace_symlinks(workspace)
    if unsafe_symlinks:
        return (
            TaskState.FAILED,
            "mining gate rejected: unsafe symlink(s) in workspace "
            f"({unsafe_symlinks[:5]})",
        )
    expected_script = str(stored.get("script_sha256") or "")
    if not expected_script:
        return (
            TaskState.FAILED,
            "mining gate rejected: artifact manifest missing script_sha256",
        )
    current = _build_mine_manifest(
        workspace,
        sandbox_image=str(stored.get("sandbox_image") or ""),
        command=list(stored.get("command") or []),
    )
    stored_artifacts = stored.get("artifacts") or []
    if not isinstance(stored_artifacts, list):
        stored_artifacts = []
    stored_map = {
        str(a.get("name")): (int(a.get("size", -1)), str(a.get("sha256") or ""))
        for a in stored_artifacts
        if isinstance(a, dict)
    }
    current_map = {
        str(a.get("name")): (int(a.get("size", -1)), str(a.get("sha256") or ""))
        for a in current["artifacts"]
    }
    added = sorted(set(current_map) - set(stored_map))
    removed = sorted(set(stored_map) - set(current_map))
    modified = sorted(
        name for name in set(stored_map) & set(current_map) if stored_map[name] != current_map[name]
    )
    script_changed = current["script_sha256"] != expected_script
    if added or removed or modified or script_changed:
        problems = []
        if added:
            problems.append(f"added={added[:5]}")
        if removed:
            problems.append(f"removed={removed[:5]}")
        if modified:
            problems.append(f"modified={modified[:5]}")
        if script_changed:
            problems.append("script_changed")
        return (
            TaskState.FAILED,
            "mining gate rejected: artifact manifest mismatch (" + ", ".join(problems) + ")",
        )

    artifacts: list[dict[str, Any]] = []
    for item in sorted(
        (dict(a) for a in stored_artifacts if isinstance(a, dict)),
        key=lambda a: str(a.get("name", "")),
    ):
        # reproducible 与 manifest 校验绑定，而不是无条件 True。
        bound = {
            **item,
            "reproducible": bool(
                item.get("reproducible") is True
                and isinstance(item.get("sha256"), str)
                and bool(item.get("sha256"))
                and int(item.get("size", -1)) >= 0
            ),
        }
        artifacts.append(bound)
    gate = _gates.evaluate_mining({"artifacts": artifacts, "signed_by": approval.approver})
    if gate.verdict != _gates.GateVerdict.PASS:
        return TaskState.FAILED, f"mining gate rejected: {gate.details.get('problems')}"
    return TaskState.SUCCEEDED, f"approved by {approval.approver}"


def _validate_curate_candidate(
    home: Path, task_id: str
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """复核 curate 候选门结论与 manifest 哈希；篡改/非 pass 即拒绝（fail-closed）。"""
    from bacmap.store import baseline
    from bacmap.tasks import gates as _gates

    cand = baseline.load_candidate(Path(home) / "baseline.sqlite", task_id)
    if cand is None:
        raise ValueError("candidate manifest missing; cannot publish")
    manifest = cand.get("manifest")
    gate = cand.get("gate")
    if not isinstance(manifest, dict) or not isinstance(gate, dict):
        raise ValueError("candidate manifest/gate malformed; cannot publish")
    verdict = str(gate.get("verdict") or "")
    if verdict != _gates.GateVerdict.PASS.value:
        raise ValueError(f"baseline gate verdict is {verdict!r}, not pass; refuse to publish")
    recomputed = _gates.evaluate_baseline_release(manifest)
    if recomputed.verdict != _gates.GateVerdict.PASS:
        raise ValueError(
            "baseline gate re-evaluation rejected: "
            f"{recomputed.details.get('problems')}"
        )
    digest = _canonical_manifest_sha256(manifest)
    recorded = str(gate.get("manifest_sha256") or "")
    if recorded and recorded != digest:
        raise ValueError(
            "candidate manifest hash does not match the hash bound at gate evaluation"
        )
    return manifest, gate, digest


def _find_existing_baseline_release(
    home: Path, manifest: dict[str, Any], approval: Approval
) -> int | None:
    """查找同一签名人/签名/内容已发布的版本（基线库无 source_task_id 时的事务外幂等兜底）。"""
    db = Path(home) / "baseline.sqlite"
    if not db.is_file():
        return None
    expected = _canonical_manifest_sha256(manifest)
    try:
        from bacmap.store._sqlite import sqlite_ro_uri

        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)) as conn:
            if not _table_exists(conn, "baseline_releases"):
                return None
            rows = conn.execute(
                "SELECT version, manifest_json, created_by, signature"
                " FROM baseline_releases ORDER BY version"
            ).fetchall()
    except sqlite3.Error:
        return None
    for version, manifest_json, created_by, signature in rows:
        try:
            loaded = json.loads(str(manifest_json or "{}"))
        except ValueError:
            continue
        if (
            isinstance(loaded, dict)
            and _canonical_manifest_sha256(loaded) == expected
            and str(created_by) == approval.approver
            and str(signature) == approval.signature
        ):
            return int(version)
    return None


def _finalize_curate_approval(
    home: Path, task_id: str, approval: Approval
) -> tuple[TaskState, str]:
    """curate 审批通过后的副作用：复核门/哈希后幂等发布 baseline（签名归档）。"""
    from bacmap.store import baseline

    intent = load_approval_intent(home, task_id)
    manifest, _gate, digest = _validate_curate_candidate(home, task_id)
    if intent is not None:
        if str(intent.get("approver") or "") != approval.approver or str(
            intent.get("signature") or ""
        ) != approval.signature:
            raise ValueError("approval signature does not match the recorded approval intent")
        bound_hash = str(intent.get("manifest_sha256") or "")
        if not bound_hash:
            raise ValueError("approval intent is missing the candidate manifest hash")
        if bound_hash != digest:
            raise ValueError(
                "candidate manifest changed after approval intent was recorded; refuse to publish"
            )
    existing = _find_existing_baseline_release(home, manifest, approval)
    if existing is not None:
        return (
            TaskState.SUCCEEDED,
            f"published baseline v{existing} (signed by {approval.approver})",
        )
    db = Path(home) / "baseline.sqlite"
    try:
        version = baseline.publish(
            db,
            manifest,
            created_by=approval.approver,
            signature=approval.signature,
            source_task_id=task_id,
        )
    except Exception:
        # 崩溃窗口：publish 已提交但返回前抛异常；重扫确认是否已发布，避免重复版本。
        existing = _find_existing_baseline_release(home, manifest, approval)
        if existing is None:
            raise
        version = existing
    return (
        TaskState.SUCCEEDED,
        f"published baseline v{version} (signed by {approval.approver})",
    )


def _finalize_research_approval(
    home: Path, task_id: str, approval: Approval
) -> tuple[TaskState, str]:
    """研究 DAG 的代码审核通过：重启工作流继续执行（P4）。

    非 DAG 的 research 任务（session/advstats）不会进入 AWAITING_APPROVAL，
    这里按普通审批收敛为 SUCCEEDED。
    """
    from bacmap.tasks.engine.task_engine import DbosTaskEngine
    from bacmap.tasks.spec import TaskId

    analysis = ""
    db = Path(home) / "tasks.sqlite"
    if db.is_file():
        from bacmap.store._sqlite import sqlite_ro_uri

        try:
            with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=10.0)) as conn:
                row = conn.execute(
                    "SELECT params_json FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
            if row is not None:
                analysis = str(json.loads(row[0]).get("analysis") or "")
        except (sqlite3.Error, ValueError):
            analysis = ""
    if analysis != "dag":
        return TaskState.SUCCEEDED, f"approved by {approval.approver}"

    engine = DbosTaskEngine(Path(home))
    engine.restart_for_approval(TaskId(task_id))
    return TaskState.RUNNING, f"code approved by {approval.approver}"


# 审批副作用分发表：新增任务类型在此注册终态化函数，不再往 approve() 塞 if 链。
_APPROVE_FINALIZERS: dict[
    str, Callable[[Path, str, Approval], tuple[TaskState, str]]
] = {
    TaskType.MINE.value: _finalize_mine_approval,
    TaskType.CURATE.value: _finalize_curate_approval,
    TaskType.RESEARCH.value: _finalize_research_approval,
}

_RELEASE_VERSION_RE = re.compile(r"published baseline v(\d+)")


def complete_finalization(
    home: Path,
    task_id: str,
    new_state: TaskState,
    message: str,
    *,
    error: str = "",
) -> bool:
    """单独事务收敛审批终态：任务状态 + 事件 + finished 通知 + intent 标记。

    与审批 claim 事务分离：finalizer（跨 baseline 库发布）在事务外执行，
    崩溃后可由 :func:`recover_pending_approvals` 幂等补做并补记终态。
    """
    db = Path(home) / "tasks.sqlite"
    if not db.is_file() or not task_id:
        return False
    from bacmap.tasks import notifications
    from bacmap.tasks.events import EventLog, EventType
    from bacmap.tools.spec import DataClass

    now = datetime.now(UTC).isoformat()
    is_terminal = new_state.value in {"succeeded", "failed", "cancelled"}
    event_log = EventLog(db)
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            if is_terminal:
                sql = (
                    "UPDATE tasks SET state = ?, message = ?, updated_at = ?,"
                    " finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
                    " THEN ? ELSE finished_at END"
                    " WHERE task_id = ? AND state = 'running'"
                )
                args: list[Any] = [new_state.value, message, now, now, task_id]
            else:
                sql = (
                    "UPDATE tasks SET state = ?, message = ?, updated_at = ?"
                    " WHERE task_id = ? AND state = 'running'"
                )
                args = [new_state.value, message, now, task_id]
            changed = conn.execute(sql, args).rowcount > 0
            if not changed:
                conn.execute("COMMIT")
                return False
            task_type_row = conn.execute(
                "SELECT task_type FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            task_type = (
                str(task_type_row[0])
                if task_type_row is not None and task_type_row[0]
                else ""
            )
            payload: dict[str, Any] = {
                "state": new_state.value,
                "message": message or "",
            }
            if task_type:
                payload["task_type"] = task_type
            event_log.append_on(
                conn,
                EventType.TASK_STATE,
                task_id=task_id,
                actor="engine",
                payload=payload,
                data_class=DataClass.D2,
            )
            if is_terminal:
                notifications.append_on(
                    conn,
                    task_id,
                    "finished",
                    state=new_state.value,
                    progress_pct=100,
                )
            if _table_exists(conn, "approval_finalizations"):
                match = _RELEASE_VERSION_RE.search(message or "")
                version = int(match.group(1)) if match else None
                final_status = (
                    "published"
                    if new_state is TaskState.SUCCEEDED
                    else ("approved" if new_state is TaskState.RUNNING else "failed")
                )
                conn.execute(
                    "UPDATE approval_finalizations SET status = ?, release_version ="
                    " COALESCE(?, release_version), error = ?, updated_at = ?"
                    " WHERE task_id = ?",
                    (
                        final_status,
                        version,
                        error[:500],
                        now,
                        task_id,
                    ),
                )
            conn.execute("COMMIT")
            return True
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def recover_pending_approvals(home: Path) -> list[str]:
    """启动恢复：完成已记录审批意图但未落终态的 curate/mine 任务。"""
    home = Path(home)
    db = home / "tasks.sqlite"
    if not db.is_file():
        return []
    try:
        from bacmap.store._sqlite import sqlite_ro_uri

        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            if not _table_exists(conn, "approval_finalizations"):
                return []
            rows = conn.execute(
                "SELECT f.task_id, f.task_type, f.approver, f.signature, f.created_at"
                " FROM approval_finalizations AS f"
                " JOIN tasks AS t ON t.task_id = f.task_id"
                " WHERE f.status = 'pending' AND t.state = 'running'"
                " AND f.task_type IN ('curate', 'mine')"
            ).fetchall()
    except sqlite3.Error:
        return []
    recovered: list[str] = []
    for row in rows:
        task_id = str(row["task_id"])
        task_type = str(row["task_type"])
        finalizer = _APPROVE_FINALIZERS.get(task_type)
        if finalizer is None:
            continue
        try:
            at = datetime.fromisoformat(str(row["created_at"]))
            if at.tzinfo is None:
                at = at.replace(tzinfo=UTC)
        except (TypeError, ValueError):
            at = datetime.now(UTC)
        approval = Approval(
            approver=str(row["approver"]),
            decision="approve",
            signature=str(row["signature"]),
            comment="recovered approval finalization",
            at=at,
        )
        try:
            state, message = finalizer(home, task_id, approval)
        except Exception as exc:
            logger.exception("recovered approval finalizer failed for %s", task_id)
            complete_finalization(
                home,
                task_id,
                TaskState.FAILED,
                f"approval finalizer failed: {type(exc).__name__}: {exc}"[:500],
                error=f"{type(exc).__name__}: {exc}",
            )
        else:
            complete_finalization(home, task_id, state, message)
        recovered.append(task_id)
    return recovered


def _map_workflow_outcome(
    ws: str, result: dict[str, Any], fallback_message: str | None
) -> tuple[TaskState, str | None] | None:
    """DBOS 工作流原始状态 → ``(任务状态, 消息)``；未结束返回 ``None``。

    ``message=None`` 表示保持库中原值（SQL 侧 ``COALESCE``）。纯函数便于单测：
    SUCCESS 优先取工作流给出的具体原因（snakemake stderr / 沙箱脚本报错），
    没有时退回门结果 JSON；ERROR 结束（无 result 可读）时给可读提示，
    否则列表里 message 为空、用户不知道发生了什么。
    """
    if ws in ("PENDING", "RUNNING"):
        return None
    if ws == "SUCCESS":
        status_val = str(result.get("status", "SUCCEEDED"))
        mapping = {
            "SUCCESS": TaskState.SUCCEEDED,
            "SUCCEEDED": TaskState.SUCCEEDED,
            "AWAITING_APPROVAL": TaskState.AWAITING_APPROVAL,
            "PAUSED": TaskState.PAUSED,
            "FAILED": TaskState.FAILED,
            "CANCELLED": TaskState.CANCELLED,
        }
        if status_val not in mapping:
            # 未知状态 fail-closed：绝不默认当成成功（此前拼写错误/新增状态被
            # 静默记为 SUCCEEDED）。
            detail = str(result.get("message") or "")
            message = f"unknown workflow status: {status_val}"
            if detail:
                message = f"{message}: {detail}"
            return TaskState.FAILED, message
        state = mapping[status_val]
        message = str(result.get("message") or "") or json.dumps(
            # v1.10.101：curate 的门结果在 ``gate``（单数），analyze 逐样本门在 ``gates``；
            # 此前只读复数，curate 待审批任务的 message 落成 "{}"，CLI/Web 都看不到门结论。
            result.get("gates") or result.get("gate") or {},
            ensure_ascii=False,
        )
        return state, message
    if ws == "CANCELLED":
        return TaskState.CANCELLED, None
    # ERROR / 其他：无 result 可读——用原 message，为空则至少说明工作流状态。
    return TaskState.FAILED, fallback_message or f"workflow {ws}"
