"""任务通知 outbox 与智能体回调（v1.10.30）。

背景：智能体提交/确认计划后，任务可能在后台运行数小时。MCP 是请求驱动
协议，任务结束时不一定还有活跃请求；这里把通知写入 ``tasks.sqlite`` 的
outbox，并支持两种消费方式：

1. **callback_url（推荐）**：智能体/宿主暴露本机 HTTP 端点，bacmap 在
   step/终态/周期进度时 POST 一条通知（只含 D1 元数据）；
2. **轮询**：``bacmap_task_notifications`` 读取 outbox（可按 task/plan 过滤）。

回调地址默认只允许 loopback（防止 SSRF）；需要局域网回调时显式设置
``BACMAP_NOTIFY_ALLOWED_HOSTS=host1,host2``。通知不包含任务 message（可能含
样本 ID/路径，D2），智能体收到后再用 ``bacmap_task_status``/``result`` 取详情。
"""

from __future__ import annotations

import fcntl
import http.client
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from bacmap.store._sqlite import connect_sqlite

logger = logging.getLogger(__name__)

TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})
_DELIVER_BATCH_SIZE = 50


def _db(home: Path) -> Path:
    return Path(home) / "tasks.sqlite"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def validate_callback_url(url: str) -> str:
    """只允许 http(s) loopback 或显式白名单主机（无 userinfo）。"""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("callback_url must be an http(s) URL")
    if parsed.username or parsed.password:
        raise ValueError("callback_url must not contain credentials")
    allowed = _LOOPBACK | {
        host.strip().lower()
        for host in os.environ.get("BACMAP_NOTIFY_ALLOWED_HOSTS", "").split(",")
        if host.strip()
    }
    if parsed.hostname.lower() not in allowed:
        raise ValueError(
            "callback_url host is not allowed; use loopback or set "
            "BACMAP_NOTIFY_ALLOWED_HOSTS"
        )
    return url


def append_on(
    conn: sqlite3.Connection,
    task_id: str,
    kind: str,
    *,
    state: str = "",
    step: str = "",
    progress_pct: int | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    """在调用方事务内追加通知（与状态迁移同事务提交）。"""
    if not task_id:
        return 0
    body = dict(payload or {})
    body.setdefault("task_id", task_id)
    cur = conn.execute(
        "INSERT INTO task_notifications"
        " (task_id, kind, state, step, progress_pct, created_at, payload_json)"
        " VALUES (?,?,?,?,?,?,?)",
        (
            task_id,
            kind,
            state,
            step,
            progress_pct,
            _now(),
            json.dumps(body, ensure_ascii=False),
        ),
    )
    return int(cur.lastrowid or 0)


def append(
    home: Path,
    task_id: str,
    kind: str,
    *,
    state: str = "",
    step: str = "",
    progress_pct: int | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    """追加一条通知（幂等由调用方控制；重复 step 重试可接受）。"""
    db = _db(home)
    if not task_id or not db.is_file():
        return 0
    with closing(
        connect_sqlite(db, timeout=30.0, wal=True, isolation_level=None)
    ) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            seq = append_on(
                conn,
                task_id,
                kind,
                state=state,
                step=step,
                progress_pct=progress_pct,
                payload=payload,
            )
            conn.execute("COMMIT")
            return seq
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def _rows_to_notifications(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = {}
        try:
            loaded = json.loads(row["payload_json"] or "{}")
            if isinstance(loaded, dict):
                payload = loaded
        except ValueError:
            payload = {}
        out.append(
            {
                "seq": int(row["seq"]),
                "task_id": str(row["task_id"]),
                "kind": str(row["kind"]),
                "state": str(row["state"]),
                "step": str(row["step"]),
                "progress_pct": row["progress_pct"],
                "created_at": str(row["created_at"]),
                "payload": payload,
            }
        )
    return out


def _plan_task_ids(conn: sqlite3.Connection, plan_id: str) -> list[str]:
    row = conn.execute(
        "SELECT task_ids_json FROM plans"
        " WHERE plan_id = ?"
        " ORDER BY version DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    if row is None:
        return []
    try:
        loaded = json.loads(row["task_ids_json"] or "[]")
    except ValueError:
        return []
    return [str(item) for item in loaded] if isinstance(loaded, list) else []


def _actor_owns_task(
    conn: sqlite3.Connection,
    task_id: str,
    actor: str,
    *,
    _plan_owners: dict[str, str | None] | None = None,
) -> bool:
    """任务归属：本主体直接提交，或本主体创建的计划派生的任务。"""
    row = conn.execute(
        "SELECT submitted_by FROM tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if row is None:
        return False
    by = str(row["submitted_by"] or "")
    if by == actor:
        return True
    marker = " via plan "
    if marker not in by:
        return False
    plan_ref = by.rsplit(marker, 1)[1]
    plan_id = plan_ref.split("@", 1)[0]
    if _plan_owners is not None and plan_id in _plan_owners:
        return _plan_owners[plan_id] == actor
    plan_row = conn.execute(
        "SELECT created_by FROM plans WHERE plan_id = ? ORDER BY version DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    creator = str(plan_row["created_by"]) if plan_row is not None else None
    if _plan_owners is not None:
        _plan_owners[plan_id] = creator
    return creator == actor


def list_after(
    home: Path,
    *,
    after: int = 0,
    task_id: str = "",
    plan_id: str = "",
    limit: int = 200,
    owner_actor: str = "",
) -> list[dict[str, Any]]:
    db = _db(home)
    if not db.is_file():
        return []
    limit = max(1, min(limit, 500))
    clauses = ["seq > ?"]
    args: list[Any] = [max(0, after)]
    with closing(connect_sqlite(db, timeout=30.0, read_only=True)) as conn:
        if task_id:
            clauses.append("task_id = ?")
            args.append(task_id)
        elif plan_id:
            ids = _plan_task_ids(conn, plan_id)
            if not ids:
                return []
            clauses.append(f"task_id IN ({','.join('?' for _ in ids)})")
            args.extend(ids)
        if not owner_actor:
            args.append(limit)
            rows = conn.execute(
                f"SELECT * FROM task_notifications WHERE {' AND '.join(clauses)}"  # noqa: S608
                " ORDER BY seq LIMIT ?",
                args,
            ).fetchall()
            return _rows_to_notifications(rows)
        # 按主体过滤：可能跨过大量他人通知，分块扫描直到收集满 limit；
        # 同一 task_id / plan_id 在单次查询内记忆归属，避免逐行 N+1 查表。
        collected: list[sqlite3.Row] = []
        scan_after = max(0, after)
        fetch_size = max(limit, 200)
        task_owned: dict[str, bool] = {}
        plan_owners: dict[str, str | None] = {}
        while len(collected) < limit:
            chunk_args = [scan_after, *args[1:], fetch_size]
            rows = conn.execute(
                f"SELECT * FROM task_notifications WHERE {' AND '.join(clauses)}"  # noqa: S608
                " ORDER BY seq LIMIT ?",
                chunk_args,
            ).fetchall()
            if not rows:
                break
            for row in rows:
                scan_after = int(row["seq"])
                row_tid = str(row["task_id"])
                owned = task_owned.get(row_tid)
                if owned is None:
                    owned = _actor_owns_task(
                        conn, row_tid, owner_actor, _plan_owners=plan_owners
                    )
                    task_owned[row_tid] = owned
                if owned:
                    collected.append(row)
                    if len(collected) >= limit:
                        break
            if len(rows) < fetch_size:
                break
        return _rows_to_notifications(collected)


def register_watch(home: Path, scope: str, target_id: str, callback_url: str) -> int:
    """注册回调。scope=task|plan；同一目标+URL 复用（重置 last_seq=0）。"""
    if scope not in {"task", "plan"}:
        raise ValueError("scope must be 'task' or 'plan'")
    url = validate_callback_url(callback_url)
    from bacmap.store.migrations import migrate
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    db = _db(home)
    db.parent.mkdir(parents=True, exist_ok=True)
    migrate(db, TASKS_MIGRATIONS)
    with closing(
        connect_sqlite(db, timeout=30.0, wal=True, isolation_level=None)
    ) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT watch_id FROM task_watches"
                " WHERE scope=? AND target_id=? AND callback_url=?",
                (scope, target_id, url),
            ).fetchone()
            if row is not None:
                watch_id = int(row[0])
                conn.execute(
                    "UPDATE task_watches SET last_error='', updated_at=? WHERE watch_id=?",
                    (_now(), watch_id),
                )
                conn.execute("COMMIT")
                _reset_watch_backoff(home, watch_id)
                return watch_id
            cur = conn.execute(
                "INSERT INTO task_watches"
                " (scope, target_id, callback_url, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (scope, target_id, url, _now(), _now()),
            )
            watch_id = int(cur.lastrowid or 0)
            conn.execute("COMMIT")
            _reset_watch_backoff(home, watch_id)
            return watch_id
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def _watch_payload(watch: Mapping[str, Any], notification: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": notification["task_id"],
        "kind": notification["kind"],
        "state": notification["state"],
        "step": notification["step"],
        "progress_pct": notification["progress_pct"],
        "seq": notification["seq"],
        "created_at": notification["created_at"],
        "plan_id": watch["target_id"] if watch["scope"] == "plan" else "",
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """回调禁止 3xx 跳转：初始 URL 的主机白名单不能替跳转目标背书。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ValueError(f"callback_url redirect ({code}) is not allowed: {newurl}")


def _callback_opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}) 显式禁用环境代理（http_proxy/https_proxy），避免白名单
    # 主机被代理转发到任意内网目标；禁止重定向防止 302 跳出白名单。
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirectHandler()
    )


def _post(url: str, payload: dict[str, Any], timeout: float) -> None:
    safe_url = validate_callback_url(url)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 — URL 已在注册时白名单校验
        safe_url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "bacmap-task-notifier",
            "X-Bacmap-Event": str(payload.get("kind", "task")),
        },
        method="POST",
    )
    with _callback_opener().open(req, timeout=timeout):
        return


_WATCH_LOCKS_GUARD = threading.Lock()
_WATCH_LOCKS: dict[tuple[str, int], threading.Lock] = {}
# Per-watch failure backoff: (home_resolved, watch_id) -> (consecutive_failures, next_retry_mono)
_WATCH_BACKOFF_GUARD = threading.Lock()
_WATCH_BACKOFF: dict[tuple[str, int], tuple[int, float]] = {}
_WATCH_BACKOFF_BASE_S = 5.0
_WATCH_BACKOFF_MAX_S = 300.0
_WATCH_MAX_CONSECUTIVE_FAILURES = 8


def _watch_key(home: Path, watch_id: int) -> tuple[str, int]:
    return (str(Path(home).resolve()), int(watch_id))


def _reset_watch_backoff(home: Path, watch_id: int) -> None:
    with _WATCH_BACKOFF_GUARD:
        _WATCH_BACKOFF.pop(_watch_key(home, watch_id), None)


def _record_watch_failure(home: Path, watch_id: int) -> int:
    key = _watch_key(home, watch_id)
    now = time.monotonic()
    with _WATCH_BACKOFF_GUARD:
        prev_failures = _WATCH_BACKOFF.get(key, (0, 0.0))[0]
        failures = prev_failures + 1
        delay = min(_WATCH_BACKOFF_BASE_S * (2 ** (failures - 1)), _WATCH_BACKOFF_MAX_S)
        _WATCH_BACKOFF[key] = (failures, now + delay)
    return failures


def _watch_in_backoff(home: Path, watch_id: int) -> bool:
    key = _watch_key(home, watch_id)
    with _WATCH_BACKOFF_GUARD:
        state = _WATCH_BACKOFF.get(key)
    if state is None:
        return False
    failures, next_retry = state
    if failures >= _WATCH_MAX_CONSECUTIVE_FAILURES:
        return True
    return time.monotonic() < next_retry


@contextmanager
def _watch_lock(home: Path, watch_id: int) -> Iterator[None]:
    """同一 watch 的投递互斥（进程内线程锁 + 跨进程文件锁）。

    deliver_pending（notifier 线程）与 deliver_task（终态同步路径）可能并发；
    没有互斥会同时读到同一 last_seq 并重复 POST。锁覆盖“读游标→发送→推进
    last_seq”整段，保证每条通知至多发送一次。
    """
    key = (str(Path(home).resolve()), int(watch_id))
    with _WATCH_LOCKS_GUARD:
        lock = _WATCH_LOCKS.setdefault(key, threading.Lock())
    with lock:
        lock_dir = Path(home) / ".task_watch_locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f"{int(watch_id)}.lock"
        with lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _plan_ids_for_task(conn: sqlite3.Connection, task_id: str) -> set[str]:
    """该任务所属的计划 ID（计划 watch 终态投递需要）。"""
    ids: set[str] = set()
    try:
        escaped = task_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = conn.execute(
            "SELECT plan_id, task_ids_json FROM plans"
            " WHERE task_ids_json LIKE ? ESCAPE '\\'",
            (f"%{escaped}%",),
        ).fetchall()
        for row in rows:
            try:
                loaded = json.loads(row["task_ids_json"] or "[]")
            except ValueError:
                continue
            if isinstance(loaded, list) and task_id in [str(item) for item in loaded]:
                ids.add(str(row["plan_id"]))
        row = conn.execute(
            "SELECT submitted_by FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is not None:
            by = str(row["submitted_by"] or "")
            marker = " via plan "
            if marker in by:
                plan_id = by.rsplit(marker, 1)[1].split("@", 1)[0]
                if plan_id:
                    ids.add(plan_id)
    except sqlite3.Error:
        logger.debug("plan lookup for task %s failed", task_id, exc_info=True)
    return ids


def _update_watch_cursor(
    db: Path,
    watch_id: int,
    *,
    last_seq: int | None = None,
    last_error: str = "",
) -> None:
    with closing(
        connect_sqlite(db, timeout=30.0, wal=True, isolation_level=None)
    ) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if last_seq is not None:
                conn.execute(
                    "UPDATE task_watches SET last_seq=?, last_error=?, updated_at=?"
                    " WHERE watch_id=?",
                    (last_seq, last_error, _now(), watch_id),
                )
            else:
                conn.execute(
                    "UPDATE task_watches SET last_error=?, updated_at=?"
                    " WHERE watch_id=?",
                    (last_error, _now(), watch_id),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def _fetch_watch_batch(
    db: Path,
    watch_id: int,
    *,
    only_task_id: str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    with closing(connect_sqlite(db, timeout=30.0, read_only=True)) as conn:
        watch = conn.execute(
            "SELECT * FROM task_watches WHERE watch_id = ?", (int(watch_id),)
        ).fetchone()
        if watch is None:
            return None, []
        watch_dict = dict(watch)
        last_seq = int(watch_dict["last_seq"])
        if only_task_id is not None:
            rows = conn.execute(
                "SELECT * FROM task_notifications WHERE seq > ? AND task_id = ?"
                " ORDER BY seq LIMIT ?",
                (last_seq, only_task_id, _DELIVER_BATCH_SIZE),
            ).fetchall()
        else:
            task_ids = (
                [str(watch_dict["target_id"])]
                if watch_dict["scope"] == "task"
                else _plan_task_ids(conn, str(watch_dict["target_id"]))
            )
            if not task_ids:
                return watch_dict, []
            marks = ",".join("?" for _ in task_ids)
            rows = conn.execute(
                f"SELECT * FROM task_notifications WHERE seq > ? AND task_id IN ({marks})"  # noqa: S608
                " ORDER BY seq LIMIT ?",
                [last_seq, *task_ids, _DELIVER_BATCH_SIZE],
            ).fetchall()
        return watch_dict, _rows_to_notifications(rows)


def _deliver_watch(
    home: Path,
    watch_id: int,
    *,
    timeout: float,
    only_task_id: str | None = None,
    respect_backoff: bool = True,
    drain_all: bool = False,
) -> int:
    db = _db(home)
    if not db.is_file():
        return 0
    if respect_backoff and _watch_in_backoff(home, watch_id):
        return 0
    delivered = 0
    with _watch_lock(home, watch_id):
        if respect_backoff and _watch_in_backoff(home, watch_id):
            return 0
        while True:
            watch, batch = _fetch_watch_batch(
                db, watch_id, only_task_id=only_task_id
            )
            if watch is None or not batch:
                break
            wid = int(watch["watch_id"])
            failed = False
            for notification in batch:
                try:
                    _post(
                        str(watch["callback_url"]),
                        _watch_payload(watch, notification),
                        timeout,
                    )
                except (
                    OSError,
                    urllib.error.URLError,
                    http.client.HTTPException,
                    ValueError,
                ) as exc:
                    _record_watch_failure(home, wid)
                    _update_watch_cursor(db, wid, last_error=str(exc)[:300])
                    failed = True
                    break
                _reset_watch_backoff(home, wid)
                delivered += 1
                _update_watch_cursor(
                    db, wid, last_seq=int(notification["seq"]), last_error=""
                )
            if failed or not drain_all or len(batch) < _DELIVER_BATCH_SIZE:
                break
    return delivered


def deliver_pending(home: Path, *, timeout: float = 3.0) -> int:
    """把未投递通知 POST 给所有 watch；返回成功投递条数。"""
    db = _db(home)
    if not db.is_file():
        return 0
    with closing(connect_sqlite(db, timeout=30.0, read_only=True)) as conn:
        watch_ids = [
            int(row[0]) for row in conn.execute("SELECT watch_id FROM task_watches").fetchall()
        ]
    delivered = 0
    for watch_id in watch_ids:
        try:
            delivered += _deliver_watch(home, watch_id, timeout=timeout)
        except Exception:
            logger.warning("deliver_watch(%s) failed", watch_id, exc_info=True)
    return delivered


def deliver_task(home: Path, task_id: str, *, timeout: float = 3.0) -> int:
    """终态投递该任务的通知（覆盖 task watch 与包含该任务的 plan watch）。

    终态路径允许一次新鲜探测（绕过历史退避/永久熔断，端点仍不可达时在首条失败即停），
    并按批排空至终态通知（不受单批 LIMIT 50 截断）。若当前无任何 plan watch，直接跳过
    plans 表扫描。
    """
    db = _db(home)
    if not db.is_file():
        return 0
    with closing(connect_sqlite(db, timeout=30.0, read_only=True)) as conn:
        task_rows = conn.execute(
            "SELECT watch_id FROM task_watches WHERE scope = 'task' AND target_id = ?",
            (task_id,),
        ).fetchall()
        watches: list[tuple[int, str]] = [
            (int(row["watch_id"]), "task") for row in task_rows
        ]
        plan_watch_rows = conn.execute(
            "SELECT watch_id, target_id FROM task_watches WHERE scope = 'plan'"
        ).fetchall()
        if plan_watch_rows:
            plan_ids = _plan_ids_for_task(conn, task_id)
            for row in plan_watch_rows:
                if str(row["target_id"]) in plan_ids:
                    watches.append((int(row["watch_id"]), "plan"))
    delivered = 0
    for watch_id, scope in watches:
        delivered += _deliver_watch(
            home,
            watch_id,
            timeout=timeout,
            only_task_id=task_id if scope == "task" else None,
            respect_backoff=False,
            drain_all=True,
        )
    return delivered
