"""任务进度估算（v1.10.30）。

DBOS 只在 step 边界更新 ``current_step``；长 step（pipeline/sandbox）内部没有
细粒度进度。这里用「step 下限 + 同类型历史任务的中位耗时」给出可解释的估计：

- ``progress_pct``：running 时取 max(step 下限, elapsed/median)，上限 95；
- ``eta_seconds``：中位耗时 − elapsed；
- ``estimated``：是否使用了历史耗时（False 时只看 step 下限）。

没有历史成功任务时只报阶段，不伪造百分比。任务完成/失败/取消后固定 100。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from statistics import median
from typing import Any, Protocol

# step → 进度下限（跨任务类型；step 名称本身足够区分）
_STEP_FLOOR: dict[str, int] = {
    "register_inputs": 5,
    "prelim_ready": 15,
    "pipeline": 20,
    "sandbox": 15,
    "draft": 35,
    "curate_build": 70,
    "run_record": 82,
    "ingest_and_gates": 92,
    "record": 10,
    "research_session": 20,
    "advstats_sandbox": 20,
    # 步级实时推送（StepWatcher）的产物步：下限按管线中的典型位置渐进，
    # 保证 current_step 被颗粒度步覆盖时进度仍大致单调、阶段显示更精确。
    "species": 22,
    "assembly": 25,
    "mlst": 28,
    "serotype": 30,
    "amr": 32,
    "vfdb": 33,
    "victors": 33,
    "card": 34,
    "argannot": 34,
    "bacmet2": 34,
    "ncbi": 34,
    "megares": 34,
    "resfinder": 34,
    "plasmid": 35,
    "prelim_summary": 40,
    "final_summary": 85,
    "report": 88,
    "cgmlst": 90,
}
_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


def _parse(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    # 旧 fixture/手工行可能是 naive 时间；统一按 UTC，避免 aware-naive 相减。
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _median_duration(conn: sqlite3.Connection, task_type: str) -> float | None:
    try:
        rows = conn.execute(
            "SELECT created_at, COALESCE(NULLIF(finished_at, ''), updated_at)"
            " FROM tasks"
            " WHERE task_type = ? AND state = 'succeeded'"
            " ORDER BY COALESCE(NULLIF(finished_at, ''), updated_at) DESC LIMIT 20",
            (task_type,),
        ).fetchall()
    except sqlite3.OperationalError:
        # 兼容尚未迁移到版本 5（无 finished_at 列）的旧测试夹具库。
        rows = conn.execute(
            "SELECT created_at, updated_at FROM tasks"
            " WHERE task_type = ? AND state = 'succeeded'"
            " ORDER BY updated_at DESC LIMIT 20",
            (task_type,),
        ).fetchall()
    durations: list[float] = []
    for row in rows:
        start = _parse(str(row[0]))
        end = _parse(str(row[1]))
        if start is None or end is None:
            continue
        seconds = (end - start).total_seconds()
        if seconds >= 30:
            durations.append(seconds)
    return float(median(durations)) if durations else None


class TaskRowLike(Protocol):
    """``sqlite3.Row`` 与 ``dict`` 都只要求按列名取值（列表接口传的是 dict）。"""

    def __getitem__(self, key: str) -> Any: ...


def _row_value(row: TaskRowLike, key: str) -> Any:
    """兼容缺失列的旧 fixture/dict 行（sqlite3.Row 对未知列抛 IndexError）。"""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def compute(
    conn: sqlite3.Connection,
    row: TaskRowLike,
    *,
    median_cache: dict[str, float | None] | None = None,
) -> dict[str, object]:
    """任务行 → 可序列化进度块（API/MCP/通知共用）。"""
    state = str(row["state"])
    step = str(row["current_step"] or row["task_type"])
    floor = _STEP_FLOOR.get(step, 0)
    created = _parse(str(row["created_at"]))
    now = datetime.now(UTC)
    elapsed = max(0, int((now - created).total_seconds())) if created else 0

    if state in _TERMINAL:
        # 终态耗时冻结：优先使用不可变的 finished_at；旧库/旧 fixture 缺失时
        # 回退 updated_at（缺失/非法时退回 0），绝不继续随当前时间增长。
        finished_raw = _row_value(row, "finished_at")
        if finished_raw in (None, ""):
            finished_raw = _row_value(row, "updated_at")
        finished = _parse(str(finished_raw)) if finished_raw is not None else None
        if created is not None and finished is not None and finished >= created:
            elapsed = max(0, int((finished - created).total_seconds()))
        elif created is not None:
            elapsed = 0
        else:
            elapsed = 0
        return {
            "stage": step,
            "progress_pct": 100,
            "elapsed_seconds": elapsed,
            "eta_seconds": 0,
            "estimated": False,
        }
    if state == "pending":
        return {
            "stage": step,
            "progress_pct": 0,
            "elapsed_seconds": elapsed,
            "eta_seconds": None,
            "estimated": False,
        }

    pct = floor
    eta: int | None = None
    estimated = False
    if state == "running":
        task_type = str(row["task_type"])
        if median_cache is not None and task_type in median_cache:
            median_duration = median_cache[task_type]
        else:
            median_duration = _median_duration(conn, task_type)
            if median_cache is not None:
                median_cache[task_type] = median_duration
        if median_duration and median_duration > 0:
            time_pct = min(95, int(elapsed / median_duration * 100))
            pct = max(floor, time_pct)
            eta = max(0, int(median_duration - elapsed))
            estimated = True
    if state == "awaiting_approval":
        pct = max(pct, 90)
    return {
        "stage": step,
        "progress_pct": max(0, min(100, pct)),
        "elapsed_seconds": elapsed,
        "eta_seconds": eta,
        "estimated": estimated,
    }
