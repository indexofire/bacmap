"""DbosTaskEngine：tasks.sqlite 的 CRUD + 状态对账 + 审批落库。

从 dbos_engine 拆出（dbos_engine 保留 DBOS step/workflow——恢复语义与测试
monkeypatch 契约要求 step/workflow 与其可注入辅助同模块）。workflow 经
模块属性访问（``_wf.analyze_workflow``，submit 内延迟导入）以保持
``monkeypatch.setattr(dbos_engine, ...)`` 的可替换性并避免顶层循环导入。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID
from pydantic import BaseModel

import bacmap.tasks.engine._outcomes as _outcomes_mod
from bacmap.store.migrations import migrate
from bacmap.tasks.engine._outcomes import _APPROVE_FINALIZERS, _map_workflow_outcome
from bacmap.tasks.engine._runtime import init_dbos
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.params import parse_engine_params
from bacmap.tasks.spec import (
    TASKS_MIGRATIONS,
    Approval,
    TaskId,
    TaskState,
    TaskStatus,
    TaskType,
)
from bacmap.tools.spec import DataClass

_TERMINAL_STATES = frozenset(
    {TaskState.SUCCEEDED.value, TaskState.FAILED.value, TaskState.CANCELLED.value}
)


def _canonical_task_params(params: dict[str, Any]) -> str:
    """用于确定性 task_id 幂等校验的规范参数哈希（忽略每次调用都会变化的字段）。"""
    volatile = {"task_id", "submitted_at", "resumed"}
    # 回调地址不进入任务执行参数；提交时已被 pop 掉，兼容旧行显式剔除。
    volatile.add("callback_url")
    clean = {k: v for k, v in params.items() if k not in volatile}
    payload = json.dumps(
        clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

# 任务列表排序白名单（字段名 → 列）；未知字段回落到 created_at。
TASK_SORT_FIELDS: dict[str, str] = {
    "task_id": "task_id",
    "task_type": "task_type",
    "state": "state",
    "submitted_by": "submitted_by",
    "created_at": "created_at",
    "updated_at": "updated_at",
    "current_step": "current_step",
}

logger = logging.getLogger(__name__)


def _is_workflow_not_found(exc: Exception) -> bool:
    """True only when DBOS reports the workflow UUID does not exist."""
    if isinstance(exc, KeyError):
        return True
    name = type(exc).__name__.lower()
    if "nonexistent" in name or "notfound" in name:
        return True
    msg = str(exc).lower()
    return (
        "nonexistent" in msg
        or "does not exist" in msg
        or "not found" in msg
        or "no workflow" in msg
    )


def _parse_ps_table(
    ps_out: str, markers: tuple[str, ...]
) -> tuple[dict[int, int], dict[int, int], list[int]]:
    procs: dict[int, int] = {}
    pgids: dict[int, int] = {}
    matched: list[int] = []
    for line in ps_out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        procs[pid] = ppid
        pgids[pid] = pgid
        if any(marker in parts[3] for marker in markers):
            matched.append(pid)
    return procs, pgids, matched


def _plan_task_kill(
    ps_out: str,
    task_id: str,
    own_pid: int,
    own_pgid: int,
    *,
    extra_pids: set[int] | None = None,
) -> tuple[set[int], set[int]]:
    """解析 ``ps -eo pid,ppid,pgid,cmd`` 输出，返回 ``(进程组, 定点PID)``。

    匹配命令行携带本任务专属标记 ``runs/<task_id>``（Snakemake 管线及其
    子进程）或 ``workspaces/<task_id>``（mine/advstats/DAG 沙箱容器）的行，
    并合并 ``extra_pids``（如 cwd 落在 run/workspace 目录的直通子进程）作为
    同等待遇的种子。独立进程组（WorkflowRunner/Sandbox ``start_new_session``）
    → killpg 整组终止（带 TERM 宽限，且不重复放进 kill_pids 避免抢先 SIGKILL）；
    与调用方同组的老版本遗留进程 → 退化为该 PID + 进程后代的定点杀，绝不按
    进程名全局匹配（并发 analyze 任务与终端手跑的同名生信进程不能误伤）。
    """
    markers = (f"runs/{task_id}", f"workspaces/{task_id}")
    procs, pgids, matched = _parse_ps_table(ps_out, markers)
    seeds = list(dict.fromkeys(matched))
    if extra_pids:
        seed_set = set(seeds)
        for pid in extra_pids:
            if pid != own_pid and pid in pgids and pid not in seed_set:
                seeds.append(pid)
                seed_set.add(pid)
    children_by_ppid: dict[int, list[int]] = {}
    for child, ppid in procs.items():
        children_by_ppid.setdefault(ppid, []).append(child)
    kill_pgids: set[int] = set()
    kill_pids: set[int] = set()
    for pid in seeds:
        if pid == own_pid:
            continue
        queue, seen = [pid], {pid}
        while queue:
            cur = queue.pop()
            if cur == own_pid:
                continue
            cur_pgid = pgids.get(cur, own_pgid)
            if cur_pgid != own_pgid:
                kill_pgids.add(cur_pgid)
            else:
                kill_pids.add(cur)
            for child in children_by_ppid.get(cur, ()):
                if child not in seen and child != own_pid:
                    seen.add(child)
                    queue.append(child)
    kill_pids = {pid for pid in kill_pids if pgids.get(pid, own_pgid) not in kill_pgids}
    return kill_pgids, kill_pids


def _ps_snapshot() -> str:
    import subprocess as _sp

    try:
        return _sp.run(
            ["ps", "-eo", "pid,ppid,pgid,cmd"],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except (OSError, _sp.TimeoutExpired):
        return ""


def _proc_cwd_task_pids(task_id: str) -> set[int]:
    """命令行不含路径但 cwd 落在该任务 run/workspace 的进程（如直通 python）。"""
    import os

    proc = Path("/proc")
    if not task_id or not proc.is_dir():
        return set()
    markers = (f"/runs/{task_id}", f"/workspaces/{task_id}")
    own = os.getpid()
    found: set[int] = set()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == own:
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        if any(marker in cwd for marker in markers):
            found.add(pid)
    return found


def _task_process_targets(task_id: str) -> tuple[set[int], set[int]]:
    """该任务当前仍存活的生信/沙箱进程 ``(进程组, 定点PID)``。"""
    import os

    if not task_id:
        return set(), set()
    own_pid = os.getpid()
    own_pgid = os.getpgid(0)
    cwd_pids = _proc_cwd_task_pids(task_id)
    ps_out = _ps_snapshot()
    kill_pgids, kill_pids = _plan_task_kill(
        ps_out, task_id, own_pid, own_pgid, extra_pids=cwd_pids
    )
    seen_in_ps: set[int] = set()
    for line in ps_out.splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            seen_in_ps.add(int(parts[0]))
    for pid in cwd_pids:
        if pid == own_pid or pid in seen_in_ps:
            continue
        try:
            pid_pgid = os.getpgid(pid)
        except OSError:
            continue
        if pid_pgid != own_pgid:
            kill_pgids.add(pid_pgid)
        elif pid_pgid not in kill_pgids:
            kill_pids.add(pid)
    return kill_pgids, kill_pids


def _kill_task_pipeline_processes(task_id: str) -> int:
    """杀掉该任务关联的生信/沙箱进程树（v1.10.24：cancel 即时终止 CPU 占用）。

    DBOS 的 cancel 是协作式的——只标记工作流状态，不会终止正在执行的
    subprocess。不杀的话 diamond 会持续吃满 CPU 直到自然结束（实测
    取消后 >10 分钟仍在跑）。按 run 目录 / workspace 路径匹配命令行后对
    **其进程组**发信号：TERM 宽限（让 snakemake 转发终止并解锁）→
    KILL 兜底；选组与退化策略见 :func:`_plan_task_kill`。
    """
    import os
    import signal
    import time

    kill_pgids, kill_pids = _task_process_targets(task_id)
    terminated = 0
    for pgid in sorted(kill_pgids):
        try:
            os.killpg(pgid, signal.SIGTERM)
            terminated += 1
        except (ProcessLookupError, PermissionError):
            continue
    for pid in sorted(kill_pids):
        try:
            os.kill(pid, signal.SIGKILL)
            terminated += 1
        except (ProcessLookupError, PermissionError):
            continue
    if kill_pgids:
        time.sleep(0.5)
        for pgid in sorted(kill_pgids):
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
    return terminated


class DbosTaskEngine:
    """analyze 任务的 DBOS 实现（curate/mine/write 随迁移第 7/10 步接入）。"""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.db = self.home / "tasks.sqlite"
        self.home.mkdir(parents=True, exist_ok=True)
        migrate(self.db, TASKS_MIGRATIONS)
        self.events = EventLog(self.db)
        init_dbos(self.home / "dbos.sqlite")

    @staticmethod
    def _workflows() -> dict[TaskType, Any]:
        """任务类型 → DBOS 工作流函数分发表（submit/resume 共用）。

        延迟导入 + 模块属性访问：workflow 函数解析发生在调用期，测试对
        dbos_engine 模块的 monkeypatch 仍然生效，且无顶层循环导入。
        """
        import bacmap.tasks.engine.dbos_engine as _wf

        return {
            TaskType.ANALYZE: _wf.analyze_workflow,
            TaskType.CURATE: _wf.curate_workflow,
            TaskType.MINE: _wf.mine_workflow,
            TaskType.WRITE: _wf.write_workflow,
            TaskType.RECORD: _wf.record_workflow,
            TaskType.RESEARCH: _wf.research_workflow,
            TaskType.REANALYZE: _wf.reanalyze_workflow,
        }

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """sqlite3 的 with 块只提交事务不关闭连接——必须显式 close，
        否则 SSE 轮询（count_states 每秒一次）会持续泄漏文件句柄。"""
        conn = sqlite3.connect(self.db, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE 写事务：原子 claim/状态迁移 + 事件/通知同事务提交。"""
        conn = sqlite3.connect(self.db, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def submit(  # noqa: C901
        self,
        task_type: TaskType,
        params: BaseModel | dict[str, Any],
        submitted_by: str,
        *,
        task_id: TaskId | None = None,
    ) -> TaskId:
        """提交任务。参数先经 TaskType→Pydantic 严格模型校验后才落任务行。

        ``task_id`` 显式给定时提交按 (task_type, 规范参数哈希) 幂等：
        - 同 ID/同类型/同参数且未处于失败/取消终态 → 幂等返回既有任务；
        - 类型或参数不同 → ValueError 冲突；
        - 既有任务已 failed/cancelled → ValueError 冲突（要求显式 resume 或新 ID），
          绝不把死任务伪装成“提交成功”。
        """
        workflows = self._workflows()
        if task_type not in workflows:
            raise NotImplementedError(f"unsupported task type: {task_type}")
        raw = params.model_dump() if isinstance(params, BaseModel) else dict(params)
        callback_url = str(raw.pop("callback_url", "") or "")
        # 引擎参数由服务端唯一确定：调用方载荷中的 home/submitted_by 必须
        # 被覆盖而不是 setdefault（否则提案/导入可伪造成员身份或改写入根目录）。
        if task_type == TaskType.RECORD:
            # 记录类参数在提交入口即校验（记录类型判别 + 字段白名单）。
            from bacmap.tasks.records import parse_record

            p = {
                key: value
                for key, value in raw.items()
                if key not in {"home", "cores", "submitted_by", "task_id", "resumed"}
            }
            p["home"] = str(self.home)
            p["submitted_by"] = submitted_by
            parse_record(p)
        else:
            # 类型化边界：剥离引擎注入字段后按该任务类型的严格模型校验/规范化；
            # 未知字段、非法步骤/相对路径/非法 scope 等在建任务行前拒绝。
            p = parse_engine_params(task_type, raw)
            p["home"] = str(self.home)
            p["submitted_by"] = submitted_by

        if task_id is None:
            new_id = uuid.uuid4().hex
        else:
            if not (len(task_id) == 32 and all(c in "0123456789abcdef" for c in task_id)):
                raise ValueError(f"task_id must be 32 lowercase hex chars: {task_id!r}")
            new_id = str(task_id)
        p["task_id"] = new_id
        now = datetime.now(UTC).isoformat()
        if task_type in (TaskType.ANALYZE, TaskType.REANALYZE):
            # v1.10.25：运行记录 started_at 优先取管线真实开始时间（_step_run），
            # 缺失时退回提交时间——不再是"登记运行记录那一刻"。
            p.setdefault("submitted_at", now)

        # 先落任务行（可见性）：workflow_id 用确定性的 SetWorkflowID(task_id)，
        # 因此可在启动前就写死映射；启动失败回滚为 FAILED，不留孤儿工作流。
        # 任务行 + submitted 事件 + outbox 通知同事务提交：崩溃不会留下无事件的任务。
        from bacmap.tasks import notifications

        new_hash = _canonical_task_params(p)
        inserted = False
        with self._tx() as conn:
            existing = None
            if task_id is not None:
                existing = conn.execute(
                    "SELECT task_type, state, params_json FROM tasks WHERE task_id = ?",
                    (new_id,),
                ).fetchone()
            if existing is not None:
                existing_type = str(existing["task_type"])
                if existing_type != task_type.value:
                    raise ValueError(
                        f"task {new_id} already exists with task_type {existing_type!r}; "
                        f"refusing conflicting resubmit as {task_type.value!r}"
                    )
                try:
                    loaded_existing = json.loads(existing["params_json"] or "{}")
                except ValueError:
                    loaded_existing = {}
                if not isinstance(loaded_existing, dict):
                    loaded_existing = {}
                if _canonical_task_params(loaded_existing) != new_hash:
                    raise ValueError(
                        f"task {new_id} already exists with different parameters; "
                        "refusing conflicting resubmit"
                    )
                existing_state = str(existing["state"])
                if existing_state in {TaskState.FAILED.value, TaskState.CANCELLED.value}:
                    raise ValueError(
                        f"task {new_id} already exists in state {existing_state!r}; "
                        "cannot submit the same idempotency key as a fresh task "
                        "(resume it explicitly or submit with a new task_id)"
                    )
                # 幂等返回既有未死亡任务（running/awaiting/succeeded/paused/pending）。
                logger.info(
                    "submit: task %s already exists (%s); idempotent return",
                    new_id,
                    existing_state,
                )
                return TaskId(new_id)
            inserted = (
                conn.execute(
                    "INSERT INTO tasks (task_id, task_type, state, params_json,"
                    " submitted_by, created_at, updated_at, workflow_id, current_step,"
                    " finished_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        new_id,
                        task_type.value,
                        "running",
                        json.dumps(p, ensure_ascii=False),
                        submitted_by,
                        now,
                        now,
                        new_id,
                        task_type.value,
                        "",
                    ),
                ).rowcount
                > 0
            )
            if inserted:
                self.events.append_on(
                    conn,
                    EventType.TASK_SUBMITTED,
                    task_id=new_id,
                    actor=submitted_by,
                    payload={"task_type": task_type.value},
                )
                notifications.append_on(
                    conn,
                    new_id,
                    "submitted",
                    state=TaskState.RUNNING.value,
                    step=task_type.value,
                    progress_pct=0,
                    payload={"task_type": task_type.value},
                )
        if not inserted:
            return TaskId(new_id)
        if callback_url:
            try:
                notifications.register_watch(
                    self.home, "task", new_id, callback_url
                )
            except ValueError:
                logger.warning("ignoring invalid callback_url for %s", new_id)
        with self._conn() as conn:
            pre_row = conn.execute(
                "SELECT state FROM tasks WHERE task_id = ?", (new_id,)
            ).fetchone()
        if pre_row is None or str(pre_row["state"]) != TaskState.RUNNING.value:
            return TaskId(new_id)
        try:
            with SetWorkflowID(new_id):
                DBOS.start_workflow(workflows[task_type], p)
        except Exception:
            self._update_state(
                TaskId(new_id),
                TaskState.FAILED,
                "workflow start failed",
                from_states=(TaskState.RUNNING.value,),
            )
            raise
        with self._conn() as conn:
            post_row = conn.execute(
                "SELECT state, message FROM tasks WHERE task_id = ?", (new_id,)
            ).fetchone()
        if post_row is not None:
            post_state = str(post_row["state"])
            post_msg = str(post_row["message"] or "")
            if post_state == TaskState.CANCELLED.value or (
                post_state == TaskState.PAUSED.value
                and not post_msg.startswith("checkpoint:")
            ):
                with contextlib.suppress(Exception):
                    DBOS.cancel_workflow(new_id)
        return TaskId(new_id)

    def _has_pending_finalization(self, task_id: TaskId) -> bool:
        """检查该任务是否正处于审批发布 finalization 窗口（此时不得按旧工作流回退状态）。"""
        with self._conn() as conn:
            try:
                row = conn.execute(
                    "SELECT 1 FROM approval_finalizations"
                    " WHERE task_id = ? AND status = 'pending'",
                    (str(task_id),),
                ).fetchone()
            except sqlite3.OperationalError:
                return False
        return row is not None

    def status(self, task_id: TaskId) -> TaskStatus:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT state, workflow_id, current_step, message, task_type, created_at,"
                " updated_at, finished_at FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"no such task: {task_id}")
        state = TaskState(row["state"])
        message: str | None = row["message"]

        if (
            state == TaskState.RUNNING
            and row["workflow_id"]
            and not self._has_pending_finalization(task_id)
        ):
            outcome: tuple[TaskState, str | None] | None = None
            try:
                handle: Any = DBOS.retrieve_workflow(row["workflow_id"])
                if handle is not None:
                    raw_status = handle.get_status()
                    ws = str(getattr(raw_status, "status", raw_status)).upper()
                    if ws == "SUCCESS":
                        raw_result = handle.get_result()
                        result = raw_result if isinstance(raw_result, dict) else {}
                    else:
                        result = {}
                    outcome = _map_workflow_outcome(ws, result, message)
            except Exception:  # 工作流尚未注册/已清理：保持 RUNNING，不炸查询
                logger.warning("retrieve_workflow failed for %s", row["workflow_id"], exc_info=True)
            if outcome is not None:
                next_state, next_message = outcome
                if self._transition_from_running(task_id, next_state.value, next_message):
                    state, message = next_state, next_message
                else:
                    # 并发 cancel/pause/approve 抢先改写了任务行：以库内当前状态为准，
                    # 避免返回陈旧状态或在 debug_mode 下对已取消任务误调 approve()。
                    with self._conn() as conn:
                        cur_row = conn.execute(
                            "SELECT state, message, current_step FROM tasks WHERE task_id = ?",
                            (task_id,),
                        ).fetchone()
                    if cur_row is not None:
                        state = TaskState(cur_row["state"])
                        message = cur_row["message"]
                        row = cur_row

        from bacmap.config import debug_mode

        if debug_mode() and state == TaskState.AWAITING_APPROVAL:
            # 开发模式：审批门自动通过（签名仅用于审计，不是生产批准）。
            self.approve(
                task_id,
                Approval(
                    approver="debug:auto-approve",
                    decision="approve",
                    signature="DEBUG_MODE",
                    comment="auto-approved by debug mode",
                    at=datetime.now(UTC),
                ),
            )
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT state, message, current_step, task_type, created_at, updated_at,"
                    " finished_at FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
            if row is not None:
                state, message = TaskState(row["state"]), row["message"]

        from bacmap.tasks.progress import compute as compute_progress

        with self._conn() as conn:
            fresh = conn.execute(
                "SELECT state, current_step, task_type, created_at, updated_at, finished_at"
                " FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            progress = compute_progress(conn, fresh) if fresh is not None else {}
        pct_raw = progress.get("progress_pct")
        elapsed_raw = progress.get("elapsed_seconds")
        eta_raw = progress.get("eta_seconds")
        return TaskStatus(
            task_id=task_id,
            state=state,
            current_step=row["current_step"],
            message=message,
            stage=str(progress.get("stage") or ""),
            progress_pct=int(pct_raw) if isinstance(pct_raw, (int, float)) else None,
            elapsed_seconds=(
                int(elapsed_raw) if isinstance(elapsed_raw, (int, float)) else None
            ),
            eta_seconds=int(eta_raw) if isinstance(eta_raw, (int, float)) else None,
            estimated=bool(progress.get("estimated", False)),
        )

    def get_task(self, task_id: TaskId) -> dict[str, Any]:
        """任务行（含提交者与阶段/进度/ETA）；不存在抛 KeyError。读取前对账状态。

        v1.10.64：Web 详情页需要「已运行 / 预计剩余」，这里把 ``status()`` 的
        阶段/进度字段并进任务行（此前只有 CLI/TUI 能拿到）。
        """
        status = self.status(task_id)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT task_id, task_type, state, submitted_by, created_at, updated_at,"
                " finished_at, current_step, message FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        data = dict(row)
        data.update(
            {
                "stage": status.stage or "",
                "progress_pct": status.progress_pct,
                "elapsed_seconds": status.elapsed_seconds,
                "eta_seconds": status.eta_seconds,
                "estimated": status.estimated,
            }
        )
        return data

    def workflow_result(self, task_id: TaskId) -> dict[str, Any] | None:
        """工作流已结束时的返回值（门评估、run_id 等）；未结束或不可得返回 None。"""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT workflow_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"no such task: {task_id}")
        if not row["workflow_id"]:
            return None
        try:
            handle: Any = DBOS.retrieve_workflow(row["workflow_id"])
            raw_status = handle.get_status()
        except Exception:  # 工作流不可检索（已清理/未注册）：如实返回"不可得"
            logger.warning("retrieve_workflow failed for %s", row["workflow_id"], exc_info=True)
            return None
        if str(getattr(raw_status, "status", raw_status)).upper() != "SUCCESS":
            return None
        result = handle.get_result()
        return result if isinstance(result, dict) else None

    def resolve_task_id(self, prefix: str) -> TaskId:
        """短前缀 → 完整任务 ID（git 短 SHA 式）：精确命中优先，唯一前缀放行，
        多义报错。``task ls``（12 位）/TUI（10 位）显示的都是截断 ID——直接
        粘贴给 task show/approve/cancel 由本方法兜住。"""
        # 任务 ID 一律为小写 hex（uuid4().hex / sha256 hex）；未过滤的
        # % 或 _ 前缀会被 LIKE 当通配符解析，把"非法输入"变成"前缀命中"。
        norm = prefix.lower()
        if not norm or any(c not in "0123456789abcdef" for c in norm):
            raise KeyError(f"no such task: {prefix}")
        with self._conn() as conn:
            exact = conn.execute(
                "SELECT task_id FROM tasks WHERE task_id = ?", (norm,)
            ).fetchone()
            if exact is not None:
                return TaskId(str(exact["task_id"]))
            rows = conn.execute(
                "SELECT task_id FROM tasks WHERE task_id LIKE ? ORDER BY created_at DESC",
                (norm + "%",),
            ).fetchall()
        if not rows:
            raise KeyError(f"no such task: {prefix}")
        if len(rows) > 1:
            shown = ", ".join(str(r["task_id"])[:12] for r in rows[:5])
            raise ValueError(f"task id prefix {prefix!r} matches {len(rows)} tasks: {shown}")
        return TaskId(str(rows[0]["task_id"]))

    def _emit_state_on(
        self,
        conn: sqlite3.Connection,
        task_id: TaskId | str,
        state: str,
        message: str | None,
        *,
        actor: str = "engine",
        idempotency_key: str | None = None,
    ) -> None:
        """状态事件 + 终态通知写入调用方事务（不执行任何网络 I/O）。"""
        tid = str(task_id)
        row = conn.execute(
            "SELECT task_type FROM tasks WHERE task_id = ?", (tid,)
        ).fetchone()
        task_type = str(row[0]) if row is not None and row[0] else ""
        payload: dict[str, Any] = {"state": state, "message": message or ""}
        if task_type:
            payload["task_type"] = task_type
        self.events.append_on(
            conn,
            EventType.TASK_STATE,
            task_id=tid,
            actor=actor,
            payload=payload,
            data_class=DataClass.D2,
            idempotency_key=idempotency_key,
        )
        if state in {"succeeded", "failed", "cancelled"}:
            from bacmap.tasks import notifications

            notifications.append_on(
                conn,
                tid,
                "finished",
                state=state,
                progress_pct=100,
            )

    def _transition(
        self,
        task_id: TaskId,
        new_state: TaskState,
        message: str | None = None,
        *,
        from_states: tuple[str, ...] | None = None,
        actor: str = "engine",
    ) -> bool:
        """条件状态迁移与事件/通知同事务提交；返回是否实际发生迁移。"""
        now = datetime.now(UTC).isoformat()
        terminal = new_state.value in _TERMINAL_STATES
        finished_sql = (
            ", finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
            " THEN ? ELSE finished_at END"
            if terminal
            else ""
        )
        with self._tx() as conn:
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
            args: list[Any] = [new_state.value, now]
            if terminal:
                args.append(now)
            args.append(message)
            if from_states is None:
                cur = conn.execute(
                    "UPDATE tasks SET state = ?, updated_at = ?"  # noqa: S608 — finished_sql/fin_guard 仅常量列片段
                    + finished_sql
                    + " , message = COALESCE(?, message) WHERE task_id = ?"
                    + fin_guard,
                    (*args, task_id),
                )
            else:
                marks = ",".join("?" for _ in from_states)
                sql = (
                    "UPDATE tasks SET state = ?, updated_at = ?"  # noqa: S608 — 仅常量列片段 + 固定占位符
                    + finished_sql
                    + " , message = COALESCE(?, message) WHERE task_id = ?"
                    f" AND state IN ({marks})"
                    + fin_guard
                )
                cur = conn.execute(sql, (*args, task_id, *from_states))
            changed = cur.rowcount > 0
            if changed:
                self._emit_state_on(conn, task_id, new_state.value, message, actor=actor)
        return changed

    def _transition_from_running(
        self, task_id: TaskId, new_state: str, message: str | None
    ) -> bool:
        """条件状态更新：仅当当前为 running 才写入（防与 approve() 的写竞态把终态降级）。"""
        return self._transition(
            task_id,
            TaskState(new_state),
            message,
            from_states=(TaskState.RUNNING.value,),
        )

    def _emit_state(self, task_id: TaskId, state: str, message: str | None) -> None:
        with self._tx() as conn:
            self._emit_state_on(conn, task_id, state, message)

    def cancel(self, task_id: TaskId) -> None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT state, workflow_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"no such task: {task_id}")
        terminal = (
            TaskState.SUCCEEDED.value,
            TaskState.FAILED.value,
            TaskState.CANCELLED.value,
        )
        # 终态任务不得被"取消"改写（否则会篡改已完成/已失败的历史状态）。
        if row["state"] in terminal:
            raise ValueError(
                f"task {task_id} is already {row['state']!r}; "
                "only non-terminal tasks can be cancelled"
            )
        if self._has_pending_finalization(task_id):
            raise ValueError(
                f"task {task_id} is finalizing approval publication; cannot cancel mid-publish"
            )
        changed = self._transition(
            task_id,
            TaskState.CANCELLED,
            None,
            from_states=(
                TaskState.PENDING.value,
                TaskState.RUNNING.value,
                TaskState.AWAITING_APPROVAL.value,
                TaskState.PAUSED.value,
            ),
        )
        if not changed:
            if self._has_pending_finalization(task_id):
                raise ValueError(
                    f"task {task_id} is finalizing approval publication; cannot cancel mid-publish"
                )
            # running→终态完成恰在查询与更新之间：不要覆盖终态，按当前状态报冲突。
            with self._conn() as conn:
                current = conn.execute(
                    "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
            current_state = str(current["state"]) if current is not None else "missing"
            raise ValueError(
                f"task {task_id} is already {current_state!r}; "
                "only non-terminal tasks can be cancelled"
            )
        with self._conn() as conn:
            post_row = conn.execute(
                "SELECT state, workflow_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        still_cancelled = (
            post_row is not None
            and str(post_row["state"]) == TaskState.CANCELLED.value
        )
        wf_id = (
            str(post_row["workflow_id"] or row["workflow_id"] or "")
            if still_cancelled and post_row is not None
            else ""
        )
        if wf_id:
            try:
                DBOS.cancel_workflow(wf_id)
            except Exception:
                logger.warning("cancel: cancel_workflow %s failed", task_id, exc_info=True)
        # v1.10.24：杀掉该任务遗留的生信/沙箱进程树（若已被并发 resume 接管则不误杀）。
        if post_row is None or still_cancelled:
            _kill_task_pipeline_processes(str(task_id))

    def pause(self, task_id: TaskId) -> None:
        """用户暂停（v1.10.22）：条件落库 paused 后再尽力取消工作流。

        顺序必须是先 claim 任务行状态再调外部 DBOS：若先取消工作流而落库
        前崩溃，任务行仍 running 却已无工作流，恢复对账会误标 failed。
        正在执行的 snakemake 不会被强杀——长管线跑完当前规则后，守卫在
        步骤边界检测 paused 即终态返回。恢复用 :meth:`resume`。
        """
        with self._conn() as conn:
            row = conn.execute(
                "SELECT state, workflow_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"no such task: {task_id}")
        if row["state"] not in (TaskState.RUNNING.value, TaskState.PENDING.value):
            raise ValueError(
                f"task {task_id} state is {row['state']!r}; only running tasks can pause"
            )
        if self._has_pending_finalization(task_id):
            raise ValueError(
                f"task {task_id} is finalizing approval publication; cannot pause mid-publish"
            )
        changed = self._transition(
            task_id,
            TaskState.PAUSED,
            "paused by user",
            from_states=(TaskState.RUNNING.value, TaskState.PENDING.value),
        )
        if not changed:
            if self._has_pending_finalization(task_id):
                raise ValueError(
                    f"task {task_id} is finalizing approval publication; cannot pause mid-publish"
                )
            with self._conn() as conn:
                current = conn.execute(
                    "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
            current_state = str(current["state"]) if current is not None else "missing"
            raise ValueError(
                f"task {task_id} state changed to {current_state!r}; cannot pause"
            )
        with self._conn() as conn:
            post_row = conn.execute(
                "SELECT state, workflow_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        wf_id = (
            str(post_row["workflow_id"] or row["workflow_id"] or "")
            if post_row is not None and str(post_row["state"]) == TaskState.PAUSED.value
            else ""
        )
        if wf_id:
            try:
                DBOS.cancel_workflow(wf_id)
            except Exception:  # 工作流可能已终态：以任务行为准
                logger.warning("pause: cancel_workflow %s failed", task_id, exc_info=True)

    def resume(self, task_id: TaskId) -> None:
        """恢复 paused/failed/cancelled 任务（v1.10.22）。

        先条件 claim 任务行（paused/failed/cancelled → running + 事件同事务），
        提交后再删除旧工作流并开始新工作流：并发 resume 只有一个能取得所有权，
        失败者不会删除赢家刚启动的工作流。
        """
        with self._conn() as conn:
            row = conn.execute(
                "SELECT state, task_type, params_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"no such task: {task_id}")
        if row["state"] not in (
            TaskState.PAUSED.value,
            TaskState.FAILED.value,
            TaskState.CANCELLED.value,
        ):
            raise ValueError(
                f"task {task_id} state is {row['state']!r}; "
                "only paused/failed/cancelled tasks can resume"
            )
        pgids, pids = _task_process_targets(str(task_id))
        if pgids or pids:
            raise ValueError(
                f"task {task_id} still has pipeline processes running "
                f"({len(pgids)} process group(s), {len(pids)} process(es)); "
                "wait for them to finish or cancel the task before resuming"
            )
        task_type = TaskType(row["task_type"])
        params = json.loads(row["params_json"])
        params.setdefault("home", str(self.home))
        params["task_id"] = str(task_id)
        params["resumed"] = True
        self._restart_workflow(task_id, task_type, params, actor="resume")

    def _restart_workflow(
        self, task_id: TaskId, task_type: TaskType, params: dict[str, Any], *, actor: str
    ) -> None:
        """条件 claim 后删除旧工作流并以同一 task_id 重建（resume/审批共用）。

        顺序：① SQLite 事务内条件状态迁移（取得唯一所有权并提交）；
        ② 事务外删除旧工作流；③ 事务外 start_workflow。启动失败条件迁移到
        failed，不把长 I/O / DBOS 调用放进 SQLite 写事务。
        """
        workflow = self._workflows().get(task_type)
        if workflow is None:
            raise ValueError(f"task type {task_type.value!r} cannot be resumed")
        expected = (
            (TaskState.AWAITING_APPROVAL.value,)
            if actor == "approval"
            else (
                TaskState.PAUSED.value,
                TaskState.FAILED.value,
                TaskState.CANCELLED.value,
            )
        )
        marks = ",".join("?" for _ in expected)
        now = datetime.now(UTC).isoformat()
        # Clear workflow_id inside the claim tx so concurrent status() /
        # _reconcile_running() cannot observe the stale DBOS workflow during restart.
        sql = (
            "UPDATE tasks SET state = ?, workflow_id = '', message = '', current_step = ?,"  # noqa: S608 — marks 固定占位符
            " updated_at = ?, finished_at = ''"
            f" WHERE task_id = ? AND state IN ({marks})"
        )
        with self._tx() as conn:
            changed = (
                conn.execute(
                    sql,
                    (
                        TaskState.RUNNING.value,
                        task_type.value,
                        now,
                        str(task_id),
                        *expected,
                    ),
                ).rowcount
                > 0
            )
            if changed and actor == "resume":
                self.events.append_on(
                    conn,
                    EventType.TASK_SUBMITTED,
                    task_id=str(task_id),
                    actor="resume",
                    payload={"task_type": task_type.value, "resumed": True},
                )
        if not changed:
            with self._conn() as conn:
                current = conn.execute(
                    "SELECT state FROM tasks WHERE task_id = ?", (str(task_id),)
                ).fetchone()
            current_state = str(current["state"]) if current is not None else "missing"
            raise ValueError(
                f"task {task_id} state changed to {current_state!r}; cannot restart"
            )
        # 事务外删除旧工作流行（并发失败者在 claim 前已退出，不会误删赢家）。
        # 仅当旧工作流确实不存在时才可跳过删除；任何其他错误（锁/损坏）必须
        # fail-closed，绝不带着旧 SUCCESS 工作流 ID 调 start_workflow。
        try:
            DBOS.delete_workflow(str(task_id))
        except Exception as exc:
            if not _is_workflow_not_found(exc):
                logger.exception("restart: delete_workflow %s failed", task_id)
                self._transition(
                    task_id,
                    TaskState.FAILED,
                    f"workflow delete failed: {type(exc).__name__}: {exc}"[:500],
                    from_states=(TaskState.RUNNING.value,),
                )
                raise
            logger.debug("restart: delete_workflow %s absent (%s)", task_id, exc)
        self._bind_and_start_restarted_workflow(
            task_id, workflow, params, label="restart"
        )

    def _bind_and_start_restarted_workflow(
        self,
        task_id: TaskId,
        workflow: Any,
        params: dict[str, Any],
        *,
        label: str,
    ) -> None:
        """旧工作流删除成功后先绑定 workflow_id 再启动新工作流（与 submit 对齐）。

        避免快任务在 start_workflow 返回前即落终态导致后置 ``WHERE state = 'running'``
        绑定命中 0 行、永久丢失 ``workflow_id`` 并误调 ``DBOS.cancel_workflow``。
        """
        with self._tx() as conn:
            bound = (
                conn.execute(
                    "UPDATE tasks SET workflow_id = ?"
                    " WHERE task_id = ? AND workflow_id = '' AND state = 'running'",
                    (str(task_id), str(task_id)),
                ).rowcount
                > 0
            )
        if not bound:
            return
        try:
            with SetWorkflowID(str(task_id)):
                DBOS.start_workflow(workflow, params)
        except Exception as exc:
            logger.exception("%s: start_workflow %s failed", label, task_id)
            self._transition(
                task_id,
                TaskState.FAILED,
                f"workflow start failed: {type(exc).__name__}: {exc}"[:500],
                from_states=(TaskState.RUNNING.value,),
            )
            raise
        with self._conn() as conn:
            post_row = conn.execute(
                "SELECT state, message FROM tasks WHERE task_id = ?", (str(task_id),)
            ).fetchone()
        if post_row is not None:
            post_state = str(post_row["state"])
            post_msg = str(post_row["message"] or "")
            if post_state == TaskState.CANCELLED.value or (
                post_state == TaskState.PAUSED.value
                and not post_msg.startswith("checkpoint:")
            ):
                with contextlib.suppress(Exception):
                    DBOS.cancel_workflow(str(task_id))

    def restart_for_approval(self, task_id: TaskId) -> None:
        """代码审核通过后重启 DAG 工作流（AWAITING_APPROVAL → RUNNING）。"""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT state, task_type, params_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"no such task: {task_id}")
        if row["state"] != TaskState.AWAITING_APPROVAL.value:
            raise ValueError(
                f"task {task_id} state is {row['state']!r}; only awaiting_approval tasks"
                " can restart after approval"
            )
        params = json.loads(row["params_json"])
        params.setdefault("home", str(self.home))
        params["task_id"] = str(task_id)
        params["resumed"] = True
        self._restart_workflow(
            task_id, TaskType(row["task_type"]), params, actor="approval"
        )

    def approve(  # noqa: C901
        self, task_id: TaskId, approval: Approval
    ) -> None:
        now = datetime.now(UTC).isoformat()
        decision = str(getattr(approval.decision, "value", approval.decision))
        restart_after: tuple[TaskType, dict[str, Any]] | None = None
        finalizer_error: Exception | None = None
        finalizer_call: (
            tuple[Callable[[Path, str, Approval], tuple[TaskState, str]], str] | None
        ) = None

        # 跨库预检放在 tasks.sqlite 写事务之外：篡改候选/门非 pass 在落审批行前拒绝。
        read_row = None
        pre_curate_hash = ""
        with self._conn() as conn:
            read_row = conn.execute(
                "SELECT state, task_type FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if (
            read_row is not None
            and decision == "approve"
            and str(read_row["state"]) == TaskState.AWAITING_APPROVAL.value
        ):
            pre_type = str(read_row["task_type"])
            pre_finalizer = _APPROVE_FINALIZERS.get(pre_type)
            if (
                pre_type == TaskType.CURATE.value
                and pre_finalizer is _outcomes_mod._finalize_curate_approval
            ):
                _m, _g, pre_curate_hash = _outcomes_mod._validate_curate_candidate(
                    self.home, str(task_id)
                )

        for _attempt in range(2):
            need_curate_precheck = False
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT state, task_type, params_json FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"no such task: {task_id}")
                if row["state"] != TaskState.AWAITING_APPROVAL.value:
                    raise ValueError(
                        f"task {task_id} state is {row['state']!r}; "
                        "only awaiting_approval tasks can be approved"
                    )
                task_type = str(row["task_type"])
                finalizer_check = _APPROVE_FINALIZERS.get(task_type)
                if (
                    decision == "approve"
                    and task_type == TaskType.CURATE.value
                    and finalizer_check is _outcomes_mod._finalize_curate_approval
                    and not pre_curate_hash
                ):
                    need_curate_precheck = True
                else:
                    try:
                        loaded = json.loads(row["params_json"] or "{}")
                        params: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
                    except ValueError:
                        params = {}
                    is_research_dag = (
                        task_type == TaskType.RESEARCH.value
                        and str(params.get("analysis") or "") == "dag"
                    )
                    conn.execute(
                        "INSERT INTO approvals"
                        " (task_id, approver, decision, signature, comment, at)"
                        " VALUES (?,?,?,?,?,?)",
                        (
                            task_id,
                            approval.approver,
                            decision,
                            approval.signature,
                            approval.comment,
                            now,
                        ),
                    )
                    self.events.append_on(
                        conn,
                        EventType.TASK_APPROVAL,
                        task_id=str(task_id),
                        actor=approval.approver,
                        payload={"decision": decision},
                    )
                    if decision != "approve":
                        message = f"rejected by {approval.approver}"
                        conn.execute(
                            "UPDATE tasks SET state = ?, message = ?, updated_at = ?,"
                            " finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
                            " THEN ? ELSE finished_at END WHERE task_id = ?",
                            (TaskState.FAILED.value, message, now, now, task_id),
                        )
                        self._emit_state_on(conn, task_id, TaskState.FAILED.value, message)
                    elif is_research_dag:
                        message = f"code approved by {approval.approver}"
                        conn.execute(
                            "UPDATE tasks SET state = ?, workflow_id = '', message = ?,"
                            " updated_at = ?, finished_at = '' WHERE task_id = ?",
                            (TaskState.RUNNING.value, message, now, task_id),
                        )
                        self._emit_state_on(conn, task_id, TaskState.RUNNING.value, message)
                        restart_params = dict(params)
                        restart_params.setdefault("home", str(self.home))
                        restart_params["task_id"] = str(task_id)
                        restart_params["resumed"] = True
                        restart_after = (TaskType(task_type), restart_params)
                    else:
                        finalizer = _APPROVE_FINALIZERS.get(task_type)
                        if finalizer is not None and task_type == TaskType.RESEARCH.value:
                            new_state, message = (
                                TaskState.SUCCEEDED,
                                f"approved by {approval.approver}",
                            )
                            conn.execute(
                                "UPDATE tasks SET state = ?, message = ?, updated_at = ?,"
                                " finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
                                " THEN ? ELSE finished_at END WHERE task_id = ?",
                                (new_state.value, message, now, now, task_id),
                            )
                            self._emit_state_on(conn, task_id, new_state.value, message)
                        elif finalizer is not None:
                            intent_hash = (
                                pre_curate_hash
                                if task_type == TaskType.CURATE.value
                                and finalizer is _outcomes_mod._finalize_curate_approval
                                else ""
                            )
                            conn.execute(
                                "UPDATE tasks SET state = ?, message = '', updated_at = ?,"
                                " finished_at = '' WHERE task_id = ?",
                                (TaskState.RUNNING.value, now, task_id),
                            )
                            conn.execute(
                                "INSERT INTO approval_finalizations"
                                " (task_id, task_type, approver, signature, manifest_sha256,"
                                " status, created_at, updated_at)"
                                " VALUES (?,?,?,?,?,'pending',?,?)"
                                " ON CONFLICT(task_id) DO UPDATE SET"
                                " task_type = excluded.task_type,"
                                " approver = excluded.approver,"
                                " signature = excluded.signature,"
                                " manifest_sha256 = excluded.manifest_sha256,"
                                " status = 'pending',"
                                " release_version = NULL,"
                                " error = '',"
                                " created_at = excluded.created_at,"
                                " updated_at = excluded.updated_at",
                                (
                                    str(task_id),
                                    task_type,
                                    approval.approver,
                                    approval.signature,
                                    intent_hash,
                                    now,
                                    now,
                                ),
                            )
                            finalizer_call = (finalizer, task_type)
                        else:
                            new_state, message = (
                                TaskState.SUCCEEDED,
                                f"approved by {approval.approver}",
                            )
                            conn.execute(
                                "UPDATE tasks SET state = ?, message = ?, updated_at = ?,"
                                " finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
                                " THEN ? ELSE finished_at END WHERE task_id = ?",
                                (new_state.value, message, now, now, task_id),
                            )
                            self._emit_state_on(conn, task_id, new_state.value, message)
            if need_curate_precheck:
                _m, _g, pre_curate_hash = _outcomes_mod._validate_curate_candidate(
                    self.home, str(task_id)
                )
                continue
            break
        if restart_after is not None:
            task_type_enum, restart_params = restart_after
            workflow = self._workflows().get(task_type_enum)
            if workflow is None:
                raise ValueError(f"task type {task_type_enum.value!r} cannot be restarted")
            try:
                DBOS.delete_workflow(str(task_id))
            except Exception as exc:
                if not _is_workflow_not_found(exc):
                    logger.exception("approve: delete_workflow %s failed", task_id)
                    self._transition(
                        task_id,
                        TaskState.FAILED,
                        f"workflow delete failed: {type(exc).__name__}: {exc}"[:500],
                        from_states=(TaskState.RUNNING.value,),
                    )
                    raise
                logger.debug("approve: delete_workflow %s absent (%s)", task_id, exc)
            self._bind_and_start_restarted_workflow(
                task_id, workflow, restart_params, label="approve"
            )
        if finalizer_call is not None:
            finalizer, task_type = finalizer_call
            try:
                new_state, message = finalizer(self.home, str(task_id), approval)
            except Exception as exc:
                logger.exception("approval finalizer failed for %s", task_id)
                message = (
                    f"approval finalizer failed: {type(exc).__name__}: {exc}"
                )[:500]
                _outcomes_mod.complete_finalization(
                    self.home,
                    str(task_id),
                    TaskState.FAILED,
                    message,
                    error=f"{type(exc).__name__}: {exc}",
                )
                finalizer_error = exc
            else:
                _outcomes_mod.complete_finalization(
                    self.home, str(task_id), new_state, message
                )
        if finalizer_error is not None:
            raise finalizer_error

    def _reconcile_running(self) -> None:
        """把仍在 running 的任务按工作流实际终态落库（列表/概览读取时惰性对账）。

        原来只有显式 ``status(task_id)`` 才迁移状态，于是 TUI/Web 的**列表视图**
        （走 ``list_tasks``/``count_states``）会永远显示 running——即便工作流早已
        以 FAILED/AWAITING_APPROVAL/SUCCEEDED 结束。这里单次读连接筛出非
        finalization 窗口的 running 任务，仅在工作流已结束时写库，避免每轮对账
        反复开关连接并运行被丢弃的全表 progress/ETA 扫描。
        """
        with self._conn() as conn:
            has_fin = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master"
                    " WHERE type='table' AND name='approval_finalizations'"
                ).fetchone()
            )
            if has_fin:
                rows = conn.execute(
                    "SELECT task_id, workflow_id, message FROM tasks"
                    " WHERE state = ? AND workflow_id IS NOT NULL AND workflow_id != ''"
                    " AND NOT EXISTS (SELECT 1 FROM approval_finalizations"
                    " WHERE task_id = tasks.task_id AND status = 'pending')",
                    (TaskState.RUNNING.value,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT task_id, workflow_id, message FROM tasks"
                    " WHERE state = ? AND workflow_id IS NOT NULL AND workflow_id != ''",
                    (TaskState.RUNNING.value,),
                ).fetchall()
        if not rows:
            return
        from bacmap.config import debug_mode

        auto_approve = debug_mode()
        for row in rows:
            tid = TaskId(str(row["task_id"]))
            wf_id = str(row["workflow_id"])
            cur_msg: str | None = row["message"]
            try:
                outcome: tuple[TaskState, str | None] | None = None
                try:
                    handle: Any = DBOS.retrieve_workflow(wf_id)
                    if handle is not None:
                        raw_status = handle.get_status()
                        ws = str(getattr(raw_status, "status", raw_status)).upper()
                        if ws == "SUCCESS":
                            raw_result = handle.get_result()
                            result = raw_result if isinstance(raw_result, dict) else {}
                        else:
                            result = {}
                        outcome = _map_workflow_outcome(ws, result, cur_msg)
                except Exception:
                    logger.warning("retrieve_workflow failed for %s", wf_id, exc_info=True)
                if outcome is None:
                    continue
                next_state, next_message = outcome
                transitioned = self._transition_from_running(
                    tid, next_state.value, next_message
                )
                if (
                    transitioned
                    and auto_approve
                    and next_state == TaskState.AWAITING_APPROVAL
                ):
                    self.approve(
                        tid,
                        Approval(
                            approver="debug:auto-approve",
                            decision="approve",
                            signature="DEBUG_MODE",
                            comment="auto-approved by debug mode",
                            at=datetime.now(UTC),
                        ),
                    )
            except Exception:  # 对账失败不得影响列表读取
                logger.warning("reconcile failed for %s", tid, exc_info=True)

    def list_tasks(
        self,
        limit: int = 50,
        *,
        offset: int = 0,
        task_type: str = "",
        submitted_by: str | None = None,
        sort: str = "created_at",
        order: str = "desc",
    ) -> list[dict[str, Any]]:
        """最近任务列表（Web 列表页消费）。读取前先对账 running 的终态。"""
        self._reconcile_running()
        clauses: list[str] = []
        params: list[Any] = []
        if task_type:
            clauses.append("task_type = ?")
            params.append(task_type)
        if submitted_by is not None:
            clauses.append("submitted_by = ?")
            params.append(submitted_by)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        base = (
            "SELECT task_id, task_type, state, submitted_by, created_at, updated_at,"
            " finished_at, current_step, message FROM tasks"
        )
        from bacmap.store.ordering import order_clause

        clause = order_clause(
            TASK_SORT_FIELDS, sort, order, tiebreak="task_id", default="created_at"
        )
        with self._conn() as conn:
            rows = conn.execute(
                base + where + clause + " LIMIT ? OFFSET ?",
                (*params, max(1, min(limit, 500)), max(0, offset)),
            ).fetchall()
            out: list[dict[str, Any]] = []
            # v1.10.64：列表行也带阶段/进度/ETA（Web 列表要显示「运行中 · 42%」）。
            # 只对未结束任务计算，历史中位耗时按 task_type 记忆，避免逐行重复查询。
            from bacmap.tasks.progress import compute as compute_progress

            for raw in rows:
                item = dict(raw)
                # 终态也算（pct=100、eta=0）：口径统一，前端不必两套分支。
                progress = compute_progress(conn, item)
                item["stage"] = str(progress.get("stage") or "")
                item["progress_pct"] = progress.get("progress_pct")
                item["elapsed_seconds"] = progress.get("elapsed_seconds")
                item["eta_seconds"] = progress.get("eta_seconds")
                item["estimated"] = bool(progress.get("estimated", False))
                out.append(item)
        return out

    def count_tasks(
        self, *, task_type: str = "", submitted_by: str | None = None
    ) -> int:
        """任务总数（分页用）；可按类型/提交者过滤。"""
        self._reconcile_running()
        clauses: list[str] = []
        params: list[Any] = []
        if task_type:
            clauses.append("task_type = ?")
            params.append(task_type)
        if submitted_by is not None:
            clauses.append("submitted_by = ?")
            params.append(submitted_by)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM tasks" + where, params  # noqa: S608 — where 仅由本模块常量拼装，值参数化
            ).fetchone()
        return int(row[0]) if row else 0

    def count_states(self) -> dict[str, int]:
        """按状态统计全部任务（概览页用；不受 list_tasks 的 limit 截断）。"""
        self._reconcile_running()
        with self._conn() as conn:
            rows = conn.execute("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state").fetchall()
        return {str(r["state"]): int(r["n"]) for r in rows}

    def _update_state(
        self,
        task_id: TaskId,
        state: TaskState,
        message: str | None = None,
        *,
        from_states: tuple[str, ...] | None = None,
    ) -> bool:
        if from_states is not None:
            return self._transition(task_id, state, message, from_states=from_states)
        now = datetime.now(UTC).isoformat()
        terminal = state.value in _TERMINAL_STATES
        finished_sql = (
            ", finished_at = CASE WHEN finished_at IS NULL OR finished_at = ''"
            " THEN ? ELSE finished_at END"
            if terminal
            else ""
        )
        with self._tx() as conn:
            args: list[Any] = [state.value, now]
            if terminal:
                args.append(now)
            args.append(message)
            args.extend([task_id, state.value, state.value])
            changed = (
                conn.execute(
                    "UPDATE tasks SET state = ?, updated_at = ?"  # noqa: S608 — finished_sql 仅常量列片段
                    + finished_sql
                    + " , message = COALESCE(?, message) WHERE task_id = ? AND state != ?"
                    " AND (state NOT IN ('succeeded', 'failed', 'cancelled') OR state = ?)",
                    args,
                ).rowcount
                > 0
            )
            if changed:
                self._emit_state_on(conn, task_id, state.value, message)
        return changed
