"""任务步骤进度（v1.5.2）：写 ``tasks.current_step`` 并追加 ``task.step`` 事件。

在既有 DBOS step 函数体内调用（不新增 step，避免改变在途工作流的回放序列）；
DBOS 不重放已完成的 step，故正常情况下每步只记一次（重试时至多重复记一次）。
进度是展示信息：记录失败只告警，不得影响分析本身；但绝不能写终态任务或
篡改终态时间——任务更新、事件与 outbox 通知在同一事务里提交（观察性组件
失败用 SAVEPOINT 隔离，不拖垮进度记录）。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path

from bacmap.tasks.events import EventLog, EventType
from bacmap.tools.spec import DataClass

logger = logging.getLogger(__name__)


def record_step(home: Path, task_id: str, step: str) -> None:
    _record(home, task_id, step, extra_payload={}, data_class=DataClass.D0)


def record_step_result(
    home: Path,
    task_id: str,
    step: str,
    *,
    subject: str = "",
    result: dict | None = None,
    artifact: str = "",
    notify: bool = False,
) -> None:
    """步级结果事件（StepWatcher）：payload 富化样本/主题、轻量结果摘要与产物路径。

    载荷含样本级数据，标注 D2（与既有任务事件的数据级语义一致：样本标识即 D2）。
    颗粒度事件量大（步数 × 样本数），默认不写通知 outbox——outbox/回调保留给
    里程碑步（``notify=True``，如 prelim/final 汇总），避免刷屏。
    """
    extra: dict = {"subject": subject, "result": result or {}}
    if artifact:
        extra["artifact"] = artifact
    _record(home, task_id, step, extra_payload=extra, data_class=DataClass.D2, notify=notify)


def _record(
    home: Path,
    task_id: str,
    step: str,
    *,
    extra_payload: dict,
    data_class: DataClass,
    notify: bool = True,
) -> None:
    db = Path(home) / "tasks.sqlite"
    if not task_id or not db.is_file():
        return
    try:
        progress_pct: int | None = None
        state = ""
        changed = False
        event_log = EventLog(db)
        with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 只更新运行中任务：终态（succeeded/failed/cancelled）与 paused /
                # awaiting_approval 的 current_step/updated_at 均不得被迟到事件覆盖。
                changed = bool(
                    conn.execute(
                        "UPDATE tasks SET current_step = ?, updated_at = ?"
                        " WHERE task_id = ? AND state = 'running'",
                        (step, datetime.now(UTC).isoformat(), task_id),
                    ).rowcount
                )
                if not changed:
                    conn.execute("ROLLBACK")
                    return
                # 观察性事件/通知：各自 SAVEPOINT，失败不回滚 task.current_step。
                try:
                    conn.execute("SAVEPOINT ev_step")
                    event_log.append_on(
                        conn,
                        EventType.TASK_STEP,
                        task_id=task_id,
                        payload={"step": step, **extra_payload},
                        data_class=data_class,
                    )
                    conn.execute("RELEASE SAVEPOINT ev_step")
                except Exception:
                    with suppress(sqlite3.Error):
                        conn.execute("ROLLBACK TO SAVEPOINT ev_step")
                        conn.execute("RELEASE SAVEPOINT ev_step")
                    logger.warning(
                        "step event append failed for %s/%s", task_id, step, exc_info=True
                    )
                if notify:
                    row = conn.execute(
                        "SELECT state, current_step, task_type, created_at, updated_at"
                        " FROM tasks WHERE task_id = ?",
                        (task_id,),
                    ).fetchone()
                    if row is not None:
                        state = str(row["state"])
                        try:
                            from bacmap.tasks.progress import compute as compute_progress

                            raw = compute_progress(conn, row).get("progress_pct")
                            progress_pct = (
                                int(raw) if isinstance(raw, (int, float)) else None
                            )
                        except Exception:  # 进度计算失败不回滚 current_step 更新
                            logger.warning(
                                "progress compute failed for %s/%s",
                                task_id,
                                step,
                                exc_info=True,
                            )
                    try:
                        from bacmap.tasks import notifications

                        conn.execute("SAVEPOINT ev_notify")
                        notifications.append_on(
                            conn,
                            task_id,
                            "step",
                            state=state,
                            step=step,
                            progress_pct=progress_pct,
                        )
                        conn.execute("RELEASE SAVEPOINT ev_notify")
                    except Exception:
                        with suppress(sqlite3.Error):
                            conn.execute("ROLLBACK TO SAVEPOINT ev_notify")
                            conn.execute("RELEASE SAVEPOINT ev_notify")
                        logger.warning(
                            "step notify append failed for %s/%s",
                            task_id,
                            step,
                            exc_info=True,
                        )
                conn.execute("COMMIT")
            except BaseException:
                with suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
    except Exception:  # 展示信息：任何记录失败只告警，不得拖垮分析步骤
        logger.warning("record_step failed for %s/%s", task_id, step, exc_info=True)
