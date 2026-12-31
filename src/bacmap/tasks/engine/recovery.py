"""中断任务恢复（v1.10.22）。

DBOS 的启动恢复线程按 ``application_version`` 过滤 PENDING 工作流——代码
变更后版本哈希漂移，旧版本的中断工作流成为**永久孤儿**（任务行 running
但永远无人执行，实测发生于断电重启 + 代码升级之后）。本模块在 DBOS
启动后做两件事：

- **adopt**：把旧版本的 PENDING 工作流的 ``application_version`` 更新为
  当前版本并主动触发恢复——工作流步骤输入均为 JSON 标量，跨版本安全；
  snakemake 以 ``--rerun-incomplete`` 在同一 run 目录续跑，已完成规则不重算。
- **reconcile**：任务行 running 而工作流已终态（ERROR/CANCELLED）或不存在
  → 任务行改标 failed（interrupted），用户可 ``bacmap task resume <id>``
  恢复；PENDING 的保留 running（adopt 后会被接续执行）。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)

# SUCCESS 不算卡死：工作流完成但任务行未来及对账是正常中间态，由
# DbosTaskEngine._reconcile_running() 按工作流返回载荷映射终态
#（SUCCEEDED / AWAITING_APPROVAL / FAILED）——误标 failed 会绕过审批门。
_STOP_STATUSES = {"ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"}


def _current_app_version() -> str:
    from dbos._core import GlobalParams

    return str(GlobalParams.app_version)


def _stopped_task_ids(path: Path) -> set[str]:
    """读取 tasks.sqlite 中禁止自动收养的任务 ID（终态/停止/未绑定/审批发布中）。

    ``tasks.sqlite`` 缺失返回空集（兼容独立单测）；若库文件存在但读取失败
    （锁/损坏），``sqlite3.Error`` 向上传播，调用方必须 fail-closed 放弃收养，
    绝不能把读取失败当成"无已停止任务"而复活已取消/暂停/失败的工作流。
    """
    from bacmap.store._sqlite import sqlite_ro_uri

    tasks_db = path if (path.is_file() or path.suffix == ".sqlite") else (path / "tasks.sqlite")
    if not tasks_db.is_file():
        return set()
    excluded: set[str] = set()
    with closing(sqlite3.connect(sqlite_ro_uri(tasks_db), uri=True, timeout=10.0)) as conn:
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if not cols:
            return set()
        rows = conn.execute(
            "SELECT task_id FROM tasks"
            " WHERE state IN ('cancelled','paused','failed','succeeded','awaiting_approval')"
        ).fetchall()
        excluded.update(str(row[0]) for row in rows)
        if {"workflow_id", "task_type"}.issubset(cols):
            has_any_bound_wf = bool(
                conn.execute(
                    "SELECT 1 FROM tasks WHERE COALESCE(TRIM(workflow_id), '') != '' LIMIT 1"
                ).fetchone()
            )
            has_events = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
                ).fetchone()
            )
            if has_any_bound_wf:
                unbound_rows = conn.execute(
                    "SELECT task_id FROM tasks"
                    " WHERE state = 'running' AND COALESCE(TRIM(workflow_id), '') = ''"
                ).fetchall()
                excluded.update(str(row[0]) for row in unbound_rows)
            elif has_events:
                # Single-task DB where the sole task crashed after submit/resume/approve
                # cleared workflow_id (real engine tasks always emit an events row;
                # minimal test fixtures that seed tasks without workflow_id/events are preserved).
                unbound_rows = conn.execute(
                    "SELECT t.task_id FROM tasks AS t"
                    " WHERE t.state = 'running' AND COALESCE(TRIM(t.workflow_id), '') = ''"
                    " AND EXISTS (SELECT 1 FROM events AS e WHERE e.task_id = t.task_id)"
                ).fetchall()
                excluded.update(str(row[0]) for row in unbound_rows)
        has_fin = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master"
                " WHERE type='table' AND name='approval_finalizations'"
            ).fetchone()
        )
        if has_fin:
            fin_rows = conn.execute(
                "SELECT task_id FROM approval_finalizations WHERE status = 'pending'"
            ).fetchall()
            excluded.update(str(row[0]) for row in fin_rows)
    return excluded


def adopt_stale_pending_workflows(
    dbos_db: Path, *, tasks_db: Path | None = None
) -> int:
    """把旧版本的本地 PENDING 工作流"收养"为当前版本并触发恢复。

    返回收养数。只动 ``status='PENDING' AND executor_id='local'`` 的行；
    终态工作流（SUCCESS/ERROR/CANCELLED）永不触碰；任务行已处于
    cancelled/paused/failed/unbound/审批发布中的 PENDING 工作流也跳过，
    绝不重新唤醒。
    """
    if not dbos_db.is_file():
        return 0
    version = _current_app_version().strip()
    if not version:
        return 0
    try:
        stopped = _stopped_task_ids(
            Path(tasks_db) if tasks_db is not None else dbos_db.parent
        )
    except sqlite3.Error:
        logger.warning(
            "adopt_stale_pending_workflows: tasks.sqlite 读取失败，本轮放弃收养",
            exc_info=True,
        )
        return 0
    adopted = 0
    try:
        with closing(sqlite3.connect(dbos_db, timeout=30.0)) as conn, conn:
            candidates = [
                str(r[0])
                for r in conn.execute(
                    "SELECT workflow_uuid FROM workflow_status"
                    " WHERE status = 'PENDING' AND executor_id = 'local'"
                    " AND application_version != ?",
                    (version,),
                ).fetchall()
                if str(r[0]) not in stopped
            ]
            for start in range(0, len(candidates), 500):
                chunk = candidates[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    "UPDATE workflow_status SET application_version = ?"  # noqa: S608 — marks 固定占位符
                    " WHERE status = 'PENDING' AND executor_id = 'local'"
                    " AND application_version != ?"
                    f" AND workflow_uuid IN ({marks})",
                    (version, version, *chunk),
                )
                adopted += cur.rowcount or 0
    except sqlite3.Error:
        logger.warning("adopt_stale_pending_workflows failed", exc_info=True)
        return 0
    if adopted > 0:
        logger.info("adopted %d stale pending workflow(s) to version %s", adopted, version)
        from dbos import DBOS

        # 主动触发恢复（launch 线程启动时的查询早于我们的收养，不会重查）
        try:
            DBOS._recover_pending_workflows(["local"])
        except Exception:  # 恢复失败留给 reconcile 对账兜底
            logger.warning("post-adopt recovery trigger failed", exc_info=True)
    return max(0, adopted)


def reconcile_stuck_tasks(home: Path, *, dbos_db: Path | None = None) -> list[str]:
    """running 任务 × 工作流终态/缺失 → 改标 failed（可 resume）。

    返回被对账的 task_id 列表。PENDING/RUNNING 工作流对应的任务不动。
    """
    tasks_db = home / "tasks.sqlite"
    dbos_db = dbos_db or (home / "dbos.sqlite")
    if not tasks_db.is_file():
        return []
    try:
        with closing(sqlite3.connect(tasks_db, timeout=30.0)) as conn:
            has_fin = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master"
                    " WHERE type='table' AND name='approval_finalizations'"
                ).fetchone()
            )
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            has_wf_col = "workflow_id" in cols
            has_bound_wf_schema = {"workflow_id", "task_type"}.issubset(cols)
            select_cols = "task_id, workflow_id" if has_wf_col else "task_id, task_id"
            if has_fin:
                rows = conn.execute(
                    f"SELECT {select_cols} FROM tasks WHERE state = 'running'"  # noqa: S608
                    " AND NOT EXISTS (SELECT 1 FROM approval_finalizations"
                    " WHERE task_id = tasks.task_id AND status = 'pending')"
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {select_cols} FROM tasks WHERE state = 'running'"  # noqa: S608
                ).fetchall()
    except sqlite3.Error:
        return []
    stuck: list[tuple[str, str]] = []
    bound_rows: list[tuple[str, str]] = []
    expected_workflows: dict[str, str] = {}
    for task_id_raw, workflow_id_raw in rows:
        task_id_s = str(task_id_raw)
        wf_id_s = str(workflow_id_raw or "").strip()
        if has_bound_wf_schema and not wf_id_s:
            # Restart/approve cleared workflow_id before start_workflow completed
            # and crashed before re-binding it; _reconcile_running skips empty
            # workflow_id rows, so mark it stuck directly.
            stuck.append((task_id_s, "unbound"))
            expected_workflows[task_id_s] = ""
            continue
        bound_rows.append((task_id_s, wf_id_s or task_id_s))
    if bound_rows:
        try:
            statuses = _workflow_statuses(dbos_db, [wf for _, wf in bound_rows])
        except sqlite3.Error:
            # dbos.sqlite 存在但读失败（锁/损坏）：基础设施故障不能当成
            # "工作流缺失"——放弃本轮对账，任务行保留 running 待下轮。
            logger.warning(
                "reconcile_stuck_tasks: dbos.sqlite 读取失败，本轮跳过",
                exc_info=True,
            )
            return []
        for task_id_s, wf_id_s in bound_rows:
            status = statuses.get(wf_id_s)
            if status is None or status in _STOP_STATUSES:
                stuck.append((task_id_s, status or "absent"))
                if has_bound_wf_schema:
                    expected_workflows[task_id_s] = wf_id_s
    if not stuck:
        return []
    return _mark_stuck_tasks_failed(
        tasks_db,
        stuck,
        expected_workflows=expected_workflows if has_bound_wf_schema else None,
    )


def _mark_stuck_tasks_failed(
    tasks_db: Path,
    stuck: list[tuple[str, str]],
    *,
    expected_workflows: dict[str, str] | None = None,
) -> list[str]:
    """在同一 ``BEGIN IMMEDIATE`` 事务内把卡死任务改标 failed 并写事件与通知。"""
    from bacmap.tasks import notifications
    from bacmap.tasks.events import EventLog, EventType
    from bacmap.tools.spec import DataClass

    reconciled: list[str] = []
    try:
        event_log = EventLog(tasks_db)
        with closing(sqlite3.connect(tasks_db, timeout=30, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            try:
                cols = {
                    str(r[1])
                    for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
                }
                has_finished = "finished_at" in cols
                has_bound_wf = {"workflow_id", "task_type"}.issubset(cols)
                has_fin = bool(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master"
                        " WHERE type='table' AND name='approval_finalizations'"
                    ).fetchone()
                )
                fin_guard = (
                    " AND NOT EXISTS (SELECT 1 FROM approval_finalizations"
                    " WHERE task_id = tasks.task_id AND status = 'pending')"
                    if has_fin
                    else ""
                )
                for task_id, ws in stuck:
                    message = f"interrupted (workflow {ws}); 恢复：bacmap task resume {task_id}"
                    now = _now()
                    wf_guard = ""
                    wf_args: tuple[str, ...] = ()
                    if (
                        has_bound_wf
                        and expected_workflows is not None
                        and task_id in expected_workflows
                    ):
                        wf_guard = " AND COALESCE(TRIM(workflow_id), '') = ?"
                        wf_args = (expected_workflows[task_id],)
                    if has_finished:
                        changed = (
                            conn.execute(
                                "UPDATE tasks SET state = 'failed', message = ?, updated_at = ?,"  # noqa: S608 — 常量列与条件片段
                                " finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
                                " THEN ? ELSE finished_at END"
                                " WHERE task_id = ? AND state = 'running'"
                                + fin_guard
                                + wf_guard,
                                (message, now, now, task_id, *wf_args),
                            ).rowcount
                            > 0
                        )
                    else:
                        changed = (
                            conn.execute(
                                "UPDATE tasks SET state = 'failed', message = ?, updated_at = ? "  # noqa: S608 — 常量列与条件片段
                                "WHERE task_id = ? AND state = 'running'"
                                + fin_guard
                                + wf_guard,
                                (message, now, task_id, *wf_args),
                            ).rowcount
                            > 0
                        )
                    if not changed:
                        continue
                    # 状态迁移、TASK_STATE 事件与 finished 通知同事务提交：崩溃重试
                    # 不会漏事件/通知，幂等。
                    event_log.append_on(
                        conn,
                        EventType.TASK_STATE,
                        task_id=task_id,
                        actor="engine",
                        payload={"state": "failed", "message": message},
                        data_class=DataClass.D2,
                    )
                    notifications.append_on(
                        conn,
                        task_id,
                        "finished",
                        state="failed",
                        progress_pct=100,
                    )
                    reconciled.append(task_id)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except sqlite3.Error:
        logger.warning("reconcile_stuck_tasks update failed", exc_info=True)
        return []
    return reconciled


def _workflow_statuses(dbos_db: Path, workflow_uuids: list[str]) -> dict[str, str]:
    """单连接批量查询工作流状态；``dbos.sqlite`` 缺失返回空表，读故障抛 ``sqlite3.Error``。"""
    from bacmap.store._sqlite import sqlite_ro_uri

    if not dbos_db.is_file() or not workflow_uuids:
        return {}
    unique = list(dict.fromkeys(workflow_uuids))
    out: dict[str, str] = {}
    with closing(sqlite3.connect(sqlite_ro_uri(dbos_db), uri=True, timeout=10.0)) as conn:
        for start in range(0, len(unique), 500):
            chunk = unique[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT workflow_uuid, status FROM workflow_status"  # noqa: S608 — 固定占位符
                f" WHERE workflow_uuid IN ({marks})",
                chunk,
            ).fetchall()
            for wf_uuid, status in rows:
                out[str(wf_uuid)] = str(status)
    return out


def _workflow_status(dbos_db: Path, workflow_uuid: str) -> str | None:
    """None = 工作流行不存在（或 dbos.sqlite 缺失）；sqlite3.Error 向上传播——
    读取失败与缺失是两件事，调用方不得把前者当成"任务卡死"的证据。"""
    from bacmap.store._sqlite import sqlite_ro_uri

    if not dbos_db.is_file():
        return None
    with closing(sqlite3.connect(sqlite_ro_uri(dbos_db), uri=True, timeout=10.0)) as conn:
        row = conn.execute(
            "SELECT status FROM workflow_status WHERE workflow_uuid = ?",
            (workflow_uuid,),
        ).fetchone()
    return str(row[0]) if row else None


def _now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def recover_interrupted(home: Path, dbos_db: Path | None = None) -> dict:
    """DBOS 启动后的组合入口：收养跨版本 PENDING → 收敛审批意图 →
    对账卡死任务行 → 别名自愈。"""
    from bacmap.store.results_layout import repair_flat_aliases
    from bacmap.tasks.engine._outcomes import recover_pending_approvals

    dbos_db = dbos_db or (home / "dbos.sqlite")
    adopted = adopt_stale_pending_workflows(dbos_db, tasks_db=home / "tasks.sqlite")
    approvals = recover_pending_approvals(home)
    reconciled = reconcile_stuck_tasks(home, dbos_db=dbos_db)
    alias = repair_flat_aliases(home)
    return {
        "adopted": adopted,
        "approvals": approvals,
        "reconciled": reconciled,
        **alias,
    }
