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
_STOP_STATUSES = {"ERROR", "CANCELLED"}


def _current_app_version() -> str:
    from dbos._core import GlobalParams

    return str(GlobalParams.app_version)


def _stopped_task_ids(path: Path) -> set[str]:
    """读取 tasks.sqlite 中已无需自动恢复（人工终态/已完成/等待审批）的任务 ID。"""
    tasks_db = path if (path.is_file() or path.suffix == ".sqlite") else (path / "tasks.sqlite")
    if not tasks_db.is_file():
        return set()
    try:
        with closing(sqlite3.connect(f"file:{tasks_db}?mode=ro", uri=True)) as conn:
            rows = conn.execute(
                "SELECT task_id FROM tasks"
                " WHERE state IN ('cancelled','paused','failed','succeeded','awaiting_approval')"
            ).fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[0]) for row in rows}


def adopt_stale_pending_workflows(
    dbos_db: Path, *, tasks_db: Path | None = None
) -> int:
    """把旧版本的本地 PENDING 工作流"收养"为当前版本并触发恢复。

    返回收养数。只动 ``status='PENDING' AND executor_id='local'`` 的行；
    终态工作流（SUCCESS/ERROR/CANCELLED）永不触碰；任务行已处于
    cancelled/paused/failed 的 PENDING 工作流也跳过，绝不重新唤醒。
    """
    if not dbos_db.is_file():
        return 0
    stopped = _stopped_task_ids(Path(tasks_db) if tasks_db is not None else dbos_db.parent)
    version = _current_app_version()
    try:
        with closing(sqlite3.connect(dbos_db)) as conn, conn:
            if stopped:
                marks = ",".join("?" for _ in stopped)
                cur = conn.execute(
                    "UPDATE workflow_status SET application_version = ?"  # noqa: S608 — marks 固定占位符
                    " WHERE status = 'PENDING' AND executor_id = 'local'"
                    " AND application_version != ? "
                    f"AND workflow_uuid NOT IN ({marks})",
                    (version, version, *sorted(stopped)),
                )
            else:
                cur = conn.execute(
                    "UPDATE workflow_status SET application_version = ? "
                    "WHERE status = 'PENDING' AND executor_id = 'local' "
                    "AND application_version != ?",
                    (version, version),
                )
            adopted = cur.rowcount or 0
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
        with closing(sqlite3.connect(tasks_db)) as conn:
            rows = conn.execute(
                "SELECT task_id FROM tasks WHERE state = 'running'"
            ).fetchall()
    except sqlite3.Error:
        return []
    stuck: list[tuple[str, str]] = []
    for (task_id,) in rows:
        try:
            status = _workflow_status(dbos_db, str(task_id))
        except sqlite3.Error:
            # dbos.sqlite 存在但读失败（锁/损坏）：基础设施故障不能当成
            # "工作流缺失"——放弃本轮对账，任务行保留 running 待下轮。
            logger.warning(
                "reconcile_stuck_tasks: dbos.sqlite 读取失败，本轮跳过",
                exc_info=True,
            )
            return []
        if status is None or status in _STOP_STATUSES:
            stuck.append((str(task_id), status or "absent"))
    if not stuck:
        return []
    from bacmap.tasks import notifications
    from bacmap.tasks.events import EventLog, EventType
    from bacmap.tools.spec import DataClass

    reconciled: list[str] = []
    try:
        event_log = EventLog(tasks_db)
        with closing(sqlite3.connect(tasks_db, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            has_finished = any(
                str(r[1]) == "finished_at"
                for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
            )
            for task_id, ws in stuck:
                message = f"interrupted (workflow {ws}); 恢复：bacmap task resume {task_id}"
                now = _now()
                if has_finished:
                    changed = (
                        conn.execute(
                            "UPDATE tasks SET state = 'failed', message = ?, updated_at = ?,"
                            " finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
                            " THEN ? ELSE finished_at END"
                            " WHERE task_id = ? AND state = 'running'",
                            (message, now, now, task_id),
                        ).rowcount
                        > 0
                    )
                else:
                    changed = (
                        conn.execute(
                            "UPDATE tasks SET state = 'failed', message = ?, updated_at = ? "
                            "WHERE task_id = ? AND state = 'running'",
                            (message, now, task_id),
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
    except sqlite3.Error:
        logger.warning("reconcile_stuck_tasks update failed", exc_info=True)
        return []
    return reconciled


def _workflow_status(dbos_db: Path, workflow_uuid: str) -> str | None:
    """None = 工作流行不存在（或 dbos.sqlite 缺失）；sqlite3.Error 向上传播——
    读取失败与缺失是两件事，调用方不得把前者当成"任务卡死"的证据。"""
    if not dbos_db.is_file():
        return None
    with closing(sqlite3.connect(f"file:{dbos_db}?mode=ro", uri=True)) as conn:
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
