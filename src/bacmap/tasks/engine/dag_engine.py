"""研究 DAG 执行器（P1：线性 + 检查点 + 内容寻址产物）。

职责边界：
- 本模块只做**节点级编排**（取算子、校验参数、解析输入产物、落产物、记状态）；
- 具体计算在 ``bacmap.research.operators``（research 层不得导入 tasks，反向可以）；
- 工作流本体仍是 ``dbos_engine.research_workflow``（同一 task 身份），
  本模块的 ``run_dag`` 由它调用，避免出现"工作流里再开工作流"。

检查点语义：节点执行完且属于 ``dag.checkpoints`` 时返回 ``PAUSED``；恢复走
既有 ``DbosTaskEngine.resume``（删除旧工作流行、同 task_id 重建），本模块通过
``dag_nodes`` 的已完成集合跳过已完成节点。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dbos import DBOS

from bacmap.research.dag import DagValidationError, ResearchDag, parallel_waves
from bacmap.research.dagstore import DagStore
from bacmap.research.operators import OperatorContext, OperatorError, get_operator
from bacmap.store._sqlite import sqlite_ro_uri
from bacmap.tasks.engine.dag_runner import run_sandbox

logger = logging.getLogger(__name__)

# DAG 缓存保留策略（可被环境/测试覆盖）：TTL 秒数（0=不按时间过期）与 LRU 条目上限。
CACHE_TTL_SECONDS = float(os.environ.get("BACMAP_DAG_CACHE_TTL_S", str(30 * 86400)))
CACHE_MAX_ENTRIES = int(os.environ.get("BACMAP_DAG_CACHE_MAX_ENTRIES", "2048"))


def _parse_ts(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _delete_cache_keys(conn: sqlite3.Connection, keys: list[str]) -> int:
    removed = 0
    for start in range(0, len(keys), 500):
        chunk = keys[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        removed += conn.execute(
            f"DELETE FROM dag_cache WHERE cache_key IN ({placeholders})",  # noqa: S608
            chunk,
        ).rowcount
    return removed


def _prune_cache_rows(
    home: Path,
    *,
    ttl_seconds: float | None = None,
    max_entries: int | None = None,
) -> int:
    """删除过期/超限的 ``dag_cache`` 行；返回删除行数（GC 产物由 store.gc 处理）。"""
    ttl = CACHE_TTL_SECONDS if ttl_seconds is None else float(ttl_seconds)
    cap = CACHE_MAX_ENTRIES if max_entries is None else int(max_entries)
    db = home / "research.sqlite"
    if not db.is_file():
        return 0
    try:
        with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dag_cache'"
            ).fetchone()
            if table is None:
                return 0
            conn.execute("BEGIN IMMEDIATE")
            try:
                removed = 0
                if ttl > 0:
                    rows = conn.execute(
                        "SELECT cache_key, created_at, last_hit_at FROM dag_cache"
                    ).fetchall()
                    now = datetime.now(UTC)
                    expired_ids: list[str] = []
                    for row in rows:
                        last = _parse_ts(row["last_hit_at"]) or _parse_ts(
                            row["created_at"]
                        )
                        if last is not None and last < now - timedelta(seconds=ttl):
                            expired_ids.append(str(row["cache_key"]))
                    if expired_ids:
                        removed += _delete_cache_keys(conn, expired_ids)
                if cap >= 0:
                    count = int(
                        conn.execute("SELECT COUNT(*) FROM dag_cache").fetchone()[0]
                    )
                    if count > cap:
                        excess = count - cap
                        victims = conn.execute(
                            "SELECT cache_key FROM dag_cache ORDER BY"
                            " COALESCE(NULLIF(last_hit_at, ''), created_at) ASC,"
                            " rowid ASC LIMIT ?",
                            (excess,),
                        ).fetchall()
                        victim_keys = [str(row["cache_key"]) for row in victims]
                        if victim_keys:
                            removed += _delete_cache_keys(conn, victim_keys)
                conn.execute("COMMIT")
                return removed
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    except sqlite3.Error:
        logger.warning("dag cache prune failed", exc_info=True)
        return 0


def purge_dag_cache(
    home: Path,
    *,
    ttl_seconds: float | None = None,
    max_entries: int | None = None,
    gc_artifacts: bool = False,
) -> dict[str, Any]:
    """回收过期/LRU DAG 缓存行；``gc_artifacts`` 时同时清理无引用产物。"""
    removed = _prune_cache_rows(
        home, ttl_seconds=ttl_seconds, max_entries=max_entries
    )
    gc_result: dict[str, Any] | None = None
    if gc_artifacts and removed:
        with DagStore(home) as store:
            gc_result = store.gc(keep_days=0, dry_run=False)
    return {"cache_entries_removed": removed, "gc": gc_result}


def _cache_lookup_ttl(home: Path, store: DagStore, key: str) -> dict[str, str] | None:
    """带 TTL 的缓存读取：过期条目先驱逐再按未命中执行。"""
    db = store.db
    if CACHE_TTL_SECONDS > 0 and db.is_file():
        try:
            with closing(
                sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)
            ) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT created_at, last_hit_at FROM dag_cache WHERE cache_key = ?",
                    (key,),
                ).fetchone()
            if row is not None:
                last = _parse_ts(row["last_hit_at"]) or _parse_ts(row["created_at"])
                if last is not None and last < datetime.now(UTC) - timedelta(
                    seconds=CACHE_TTL_SECONDS
                ):
                    with closing(
                        sqlite3.connect(db, timeout=30, isolation_level=None)
                    ) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "DELETE FROM dag_cache WHERE cache_key = ?", (key,)
                        )
                        conn.execute("COMMIT")
                    return None
        except sqlite3.Error:
            logger.warning("dag cache TTL check failed; falling back to store", exc_info=True)
    return store.cache_get(key)


def _upgrade_artifact_data_class(
    store: DagStore, artifact_id: str, data_class: int
) -> None:
    """同内容产物再次生产时取最高 data_class（不降低既有级别/生产者）。"""
    db = store.db
    if not db.is_file():
        return
    try:
        with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE dag_artifacts SET data_class = ?"
                " WHERE artifact_id = ? AND data_class < ?",
                (int(data_class), artifact_id, int(data_class)),
            )
            conn.execute("COMMIT")
    except sqlite3.Error:
        logger.warning(
            "dag artifact data_class upgrade failed for %s", artifact_id, exc_info=True
        )


def _now_state(home: Path, task_id: str) -> str:
    db = Path(home) / "tasks.sqlite"
    if not task_id or not db.is_file():
        return ""
    try:
        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)) as conn:
            row = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    except sqlite3.Error:  # pragma: no cover - 读取失败按运行中处理
        return ""
    return str(row[0]) if row else ""


def _stopped(home: Path, task_id: str) -> bool:
    return _now_state(home, task_id) in {"paused", "cancelled", "failed"}


def _stop_envelope(home: Path, task_id: str, store: DagStore) -> dict[str, Any] | None:
    state = _now_state(home, task_id)
    if state not in {"paused", "cancelled", "failed"}:
        return None
    if state == "cancelled":
        store.set_run_state(task_id, "cancelled")
        return {
            "status": "CANCELLED",
            "message": "task cancelled",
            "nodes": store.node_rows(task_id),
        }
    if state == "failed":
        store.set_run_state(task_id, "failed")
        return {
            "status": "FAILED",
            "message": "task failed",
            "nodes": store.node_rows(task_id),
        }
    store.set_run_state(task_id, "paused")
    return {
        "status": "PAUSED",
        "message": "task paused",
        "nodes": store.node_rows(task_id),
    }


def _completed_nodes(home: Path, task_id: str) -> list[str]:
    store = DagStore(home)
    try:
        return sorted(store.completed_nodes(task_id))
    finally:
        store.close()


@DBOS.step()
def _step_dag_stopped(home_s: str, task_id: str, marker: str) -> bool:
    """兼容保留的 DBOS 步骤包装；run_dag 整体在单个步骤内执行，不调用它。"""
    _ = marker
    return _stopped(Path(home_s), task_id)


@DBOS.step()
def _step_dag_completed(home_s: str, task_id: str) -> list[str]:
    """兼容保留的 DBOS 步骤包装（见上方说明）。"""
    return _completed_nodes(Path(home_s), task_id)


def _has_code_approval(home: Path, task_id: str) -> bool:
    """任务是否已有一次 ``decision=approve``（代码签字）。"""
    db = Path(home) / "tasks.sqlite"
    if not task_id or not db.is_file():
        return False
    try:
        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)) as conn:
            row = conn.execute(
                "SELECT 1 FROM approvals WHERE task_id = ? AND decision = 'approve' LIMIT 1",
                (task_id,),
            ).fetchone()
    except sqlite3.Error:  # pragma: no cover - 读取失败按未签字处理
        return False
    return bool(row)


@DBOS.step()
def _step_dag_code_approval(home_s: str, task_id: str) -> bool:
    return _has_code_approval(Path(home_s), task_id)


def _first_code_node(dag: ResearchDag) -> str | None:
    for node in dag.linear_order():
        try:
            if get_operator(node.op).spec.approval == "code":
                return node.id
        except OperatorError:  # pragma: no cover - 校验阶段已拦截未知算子
            continue
    return None


def _task_produced_artifacts(
    store: DagStore, task_id: str, data_class: int
) -> set[str]:
    """Artifacts output by succeeded nodes of ``task_id`` within ``data_class``."""
    run = store.get_run(task_id)
    if run is None or int(run["data_class"]) > data_class:
        return set()
    owned: set[str] = set()
    for row in store.node_rows(task_id):
        if str(row.get("state") or "") != "succeeded":
            continue
        try:
            outputs = json.loads(str(row.get("outputs_json") or "{}"))
        except ValueError:
            continue
        if isinstance(outputs, dict):
            owned.update(str(v) for v in outputs.values() if v)
    return owned


def execute_node(payload: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
    """执行单个 DAG 节点（可单独测试；不依赖 DBOS）。"""
    home = Path(str(payload["home"]))
    task_id = str(payload["task_id"])
    node_id = str(payload["node_id"])
    op_ref = str(payload["op"])
    params = dict(payload.get("params") or {})
    input_artifacts = {str(k): str(v) for k, v in (payload.get("inputs") or {}).items()}
    data_class = int(payload.get("data_class", 2))

    store = DagStore(home)
    try:
        store.mark_running(task_id, node_id, op_ref)
        try:
            op = get_operator(op_ref)
        except OperatorError as exc:
            store.mark_failed(task_id, node_id, exc.message)
            return {"status": "failed", "error": exc.message}

        spec = op.spec
        if spec.data_class > data_class:
            message = (
                f"data class violation: operator needs D{spec.data_class},"
                f" plan allows D{data_class}"
            )
            store.mark_failed(task_id, node_id, message)
            return {"status": "failed", "error": message}

        try:
            validated = spec.params_model.model_validate(params)
        except Exception as exc:  # pydantic ValidationError
            message = f"invalid params: {exc}"
            store.mark_failed(task_id, node_id, message)
            return {"status": "failed", "error": message}

        input_artifact_classes: dict[str, int] = {}
        own_artifacts: set[str] | None = None
        for artifact_id in sorted(set(input_artifacts.values())):
            artifact_class = store.artifact_data_class(artifact_id)
            if artifact_class is not None:
                if artifact_class > data_class:
                    if own_artifacts is None:
                        own_artifacts = _task_produced_artifacts(
                            store, task_id, data_class
                        )
                    if artifact_id in own_artifacts:
                        input_artifact_classes[artifact_id] = data_class
                        continue
                    message = (
                        f"data class violation: input artifact {artifact_id} carries"
                        f" D{artifact_class}, plan allows D{data_class}"
                    )
                    store.mark_failed(task_id, node_id, message)
                    return {"status": "failed", "error": message}
                input_artifact_classes[artifact_id] = artifact_class

        inputs: dict[str, Any] = {}
        try:
            for port, artifact_id in input_artifacts.items():
                inputs[port] = store.load_artifact(artifact_id)["value"]
        except (KeyError, OSError, ValueError) as exc:
            message = f"missing input artifact: {exc}"
            store.mark_failed(task_id, node_id, message)
            return {"status": "failed", "error": message}

        workdir = home / "workspaces" / task_id / node_id
        workdir.mkdir(parents=True, exist_ok=True)

        cache_key = hashlib.sha256(
            json.dumps(
                {
                    "op": spec.ref,
                    "params": validated.model_dump(mode="json"),
                    "inputs": input_artifacts,
                    "input_data_classes": input_artifact_classes,
                    "data_class": data_class,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        if op.spec.determinism == "deterministic" and not payload.get("no_cache"):
            cached = _cache_lookup_ttl(home, store, cache_key)
            if cached:
                cache_valid = set(cached.keys()) == set(spec.outputs.keys()) and all(
                    bool(str(v)) for v in cached.values()
                )
                if cache_valid:
                    for port, cached_id in cached.items():
                        aid = str(cached_id)
                        meta = store.artifact_metadata(aid)
                        if (
                            meta is None
                            or str(meta.get("type") or "") != spec.outputs[port].value
                        ):
                            cache_valid = False
                            break
                        art_dc = int(meta.get("data_class", 4))
                        if art_dc > data_class:
                            prod_task = str(meta.get("producer_task") or "")
                            prod_node = str(meta.get("producer_node") or "")
                            prod_run = store.get_run(prod_task) if prod_task else None
                            if prod_run is not None:
                                if int(prod_run["data_class"]) > data_class:
                                    cache_valid = False
                                    break
                            elif not prod_task or aid not in store.node_outputs(
                                prod_task, prod_node
                            ).values():
                                cache_valid = False
                                break
                        try:
                            store.load_artifact(aid)
                        except (KeyError, OSError, ValueError):
                            cache_valid = False
                            break
                if cache_valid:
                    for cached_id in cached.values():
                        _upgrade_artifact_data_class(store, str(cached_id), data_class)
                    store.mark_succeeded(task_id, node_id, cached, cache_hit=True)
                    return {"status": "succeeded", "outputs": cached, "cache_hit": True}
                store.cache_delete(cache_key)
        ctx = OperatorContext(
            home=home,
            task_id=task_id,
            node_id=node_id,
            params=validated.model_dump(),
            inputs=inputs,
            input_artifacts=input_artifacts,
            workdir=workdir,
            runner=run_sandbox,
            data_class=data_class,
        )
        try:
            produced = op.fn(ctx)
        except OperatorError as exc:
            store.mark_failed(task_id, node_id, f"[{exc.code}] {exc.message}")
            return {"status": "failed", "error": exc.message}
        except Exception as exc:  # 节点失败要落库，不能拖垮工作流
            logger.exception("dag node %s/%s failed", task_id, node_id)
            store.mark_failed(task_id, node_id, f"{type(exc).__name__}: {exc}")
            return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}

        missing = [port for port in spec.outputs if port not in produced]
        extra = [port for port in produced if port not in spec.outputs]
        if missing or extra:
            message = f"operator output mismatch: missing={missing} extra={extra}"
            store.mark_failed(task_id, node_id, message)
            return {"status": "failed", "error": message}

        outputs = {
            port: store.put_artifact(
                type_=spec.outputs[port].value,
                value=produced[port],
                task_id=task_id,
                node_id=node_id,
                data_class=data_class,
            )
            for port in spec.outputs
        }
        for artifact_id in outputs.values():
            # 内容寻址产物共享行：同内容由更高数据级别任务生产时元数据取最高级别。
            _upgrade_artifact_data_class(store, str(artifact_id), data_class)
        store.mark_succeeded(task_id, node_id, outputs)
        if op.spec.determinism == "deterministic":
            store.cache_put(cache_key, spec.ref, outputs)
            _prune_cache_rows(home)
        return {"status": "succeeded", "outputs": outputs, "cache_hit": False}
    finally:
        store.close()


def _step_dag_operator(payload: dict[str, Any]) -> dict[str, Any]:
    """节点执行入口（run_dag 由单个 DBOS 步骤包裹，重放稳定性由 DagStore 幂等保证）。"""
    return execute_node(payload)


def _resolve_inputs(store: DagStore, task_id: str, node: Any) -> dict[str, str] | None:
    resolved: dict[str, str] = {}
    for port, ref in node.inputs.items():
        src, _, src_port = str(ref).partition(".")
        artifact_id = store.node_outputs(task_id, src).get(src_port)
        if not artifact_id:
            return None
        resolved[str(port)] = artifact_id
    return resolved


def _execute_parallel_wave(
    home: Path, task_id: str, payloads: list[dict[str, Any]]
) -> tuple[str, str] | None:
    """Run one wave concurrently and wait for all in-flight nodes to settle."""
    from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed

    from bacmap.tasks.engine._progress import record_step

    abort = threading.Event()

    def _run_node(payload: dict[str, Any]) -> dict[str, Any]:
        if abort.is_set() or _stopped(home, task_id):
            abort.set()
            return {"status": "skipped"}
        record_step(home, task_id, f"dag:{payload['node_id']}")
        return execute_node(payload)

    failure: tuple[str, str] | None = None
    with ThreadPoolExecutor(max_workers=min(4, len(payloads))) as pool:
        futures = {pool.submit(_run_node, payload): payload for payload in payloads}
        for future in as_completed(futures):
            payload = futures[future]
            try:
                result = future.result()
            except CancelledError:
                continue
            except Exception as exc:
                result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            status = result.get("status")
            if status == "skipped":
                continue
            if status != "succeeded" and failure is None:
                failure = (str(payload["node_id"]), str(result.get("error", "")))
                abort.set()
                for other in futures:
                    if other is not future:
                        other.cancel()
            elif not abort.is_set() and _stopped(home, task_id):
                abort.set()
                for other in futures:
                    if other is not future:
                        other.cancel()
    return failure


def _run_parallel(
    home: Path, task_id: str, dag: ResearchDag, store: DagStore, completed: set[str]
) -> dict[str, Any]:
    """分层并行执行：同一 wave 内互不依赖（P6）。"""
    for wave in parallel_waves(dag):
        pending = [node for node in wave if node.id not in completed]
        if not pending:
            continue
        stopped = _stop_envelope(home, task_id, store)
        if stopped is not None:
            return stopped
        payloads = []
        for node in pending:
            inputs = _resolve_inputs(store, task_id, node)
            if inputs is None:
                store.set_run_state(task_id, "failed")
                return {
                    "status": "FAILED",
                    "message": f"node {node.id}: upstream artifacts missing",
                }
            payloads.append(
                {
                    "home": str(home),
                    "task_id": task_id,
                    "node_id": node.id,
                    "op": node.op,
                    "params": node.params,
                    "inputs": inputs,
                    "data_class": dag.data_class,
                }
            )
        failure = _execute_parallel_wave(home, task_id, payloads)
        if failure is not None:
            if _now_state(home, task_id) in {"cancelled", "paused"}:
                stopped = _stop_envelope(home, task_id, store)
                if stopped is not None:
                    return stopped
            failed_node, error_msg = failure
            store.set_run_state(task_id, "failed")
            return {
                "status": "FAILED",
                "message": f"node {failed_node} failed: {error_msg}",
                "nodes": store.node_rows(task_id),
            }
        if _now_state(home, task_id) in {"cancelled", "failed", "paused"}:
            stopped = _stop_envelope(home, task_id, store)
            if stopped is not None:
                return stopped
        checkpoint_node = next(
            (node.id for node in wave if node.id in dag.checkpoints), None
        )
        if checkpoint_node is not None:
            store.set_run_state(task_id, "paused")
            return {
                "status": "PAUSED",
                "message": f"checkpoint:{checkpoint_node}",
                "nodes": store.node_rows(task_id),
                "artifacts": store.list_artifacts(task_id),
            }
        stopped = _stop_envelope(home, task_id, store)
        if stopped is not None:
            return stopped
    stopped = _stop_envelope(home, task_id, store)
    if stopped is not None:
        return stopped
    store.set_run_state(task_id, "succeeded")
    return {
        "status": "SUCCEEDED",
        "nodes": store.node_rows(task_id),
        "artifacts": store.list_artifacts(task_id),
    }


def _task_recorded_dag_hash(home: Path, task_id: str) -> str | None:
    db = Path(home) / "tasks.sqlite"
    if not task_id or not db.is_file():
        return None
    try:
        with closing(sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=30)) as conn:
            has_tasks = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
            ).fetchone()
            if has_tasks is None:
                return None
            row = conn.execute(
                "SELECT params_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or not row[0]:
        return None
    try:
        payload = json.loads(str(row[0]))
    except ValueError:
        return None
    raw_dag = payload.get("dag") if isinstance(payload, dict) else None
    if not isinstance(raw_dag, dict):
        return None
    try:
        return ResearchDag.model_validate(raw_dag).plan_hash()
    except (DagValidationError, ValueError):
        return None


def _check_code_approval_binding(
    home: Path,
    task_id: str,
    current_hash: str,
    previous_run: dict[str, Any] | None,
    has_approval: bool,
) -> str | None:
    if not has_approval:
        return None
    if (
        previous_run is not None
        and str(previous_run.get("dag_hash") or "") != current_hash
    ):
        return "code approval does not match modified DAG hash"
    recorded_hash = _task_recorded_dag_hash(home, task_id)
    if recorded_hash is not None and recorded_hash != current_hash:
        return "code approval does not match persisted task DAG hash"
    return None


def run_dag(params: dict[str, Any]) -> dict[str, Any]:  # noqa: C901 — 线性 DAG 编排状态机
    """在工作流内线性执行 DAG；返回 ``SUCCEEDED`` / ``PAUSED`` / ``FAILED`` 信封。"""
    home = Path(str(params["home"]))
    task_id = str(params["task_id"])
    try:
        dag = ResearchDag.model_validate(params["dag"])
        dag.validate_dag()
    except (DagValidationError, ValueError) as exc:
        return {"status": "FAILED", "message": f"invalid dag: {exc}"}

    store = DagStore(home)
    try:
        current_hash = dag.plan_hash()
        previous_run = store.get_run(task_id)
        has_approval = _has_code_approval(home, task_id)
        mismatch = _check_code_approval_binding(
            home, task_id, current_hash, previous_run, has_approval
        )
        if mismatch is not None:
            store.set_run_state(task_id, "failed")
            return {"status": "FAILED", "message": mismatch}
        store.ensure_run(task_id, current_hash, dag.data_class)
        # 过期缓存先驱逐并回收仅被缓存引用的无主产物。
        if _prune_cache_rows(home):
            store.gc(keep_days=0, dry_run=False)
        completed = set(_completed_nodes(home, task_id))
        from bacmap.research.config import load_research_config

        if load_research_config(home).approval.code_review == "always" and not (
            has_approval
        ):
            code_node = _first_code_node(dag)
            if code_node:
                store.set_run_state(task_id, "awaiting_approval")
                return {
                    "status": "AWAITING_APPROVAL",
                    "message": f"code_approval:{code_node}",
                    "nodes": store.node_rows(task_id),
                }
        from bacmap.tasks.engine._progress import record_step

        if dag.execution.mode == "parallel":
            return _run_parallel(home, task_id, dag, store, completed)

        for node in dag.linear_order():
            if node.id in completed:
                continue
            stopped = _stop_envelope(home, task_id, store)
            if stopped is not None:
                return stopped
            record_step(home, task_id, f"dag:{node.id}")
            inputs = _resolve_inputs(store, task_id, node)
            if inputs is None:
                message = f"node {node.id}: upstream artifacts missing"
                store.set_run_state(task_id, "failed")
                return {"status": "FAILED", "message": message}
            result = _step_dag_operator(
                {
                    "home": str(home),
                    "task_id": task_id,
                    "node_id": node.id,
                    "op": node.op,
                    "params": node.params,
                    "inputs": inputs,
                    "data_class": dag.data_class,
                }
            )
            if result.get("status") != "succeeded":
                if _now_state(home, task_id) in {"cancelled", "paused"}:
                    stopped = _stop_envelope(home, task_id, store)
                    if stopped is not None:
                        return stopped
                store.set_run_state(task_id, "failed")
                return {
                    "status": "FAILED",
                    "message": f"node {node.id} failed: {result.get('error', '')}",
                    "nodes": store.node_rows(task_id),
                }
            if node.id in dag.checkpoints:
                stopped = _stop_envelope(home, task_id, store)
                if stopped is not None:
                    return stopped
                store.set_run_state(task_id, "paused")
                return {
                    "status": "PAUSED",
                    "message": f"checkpoint:{node.id}",
                    "nodes": store.node_rows(task_id),
                    "artifacts": store.list_artifacts(task_id),
                }
        stopped = _stop_envelope(home, task_id, store)
        if stopped is not None:
            return stopped
        store.set_run_state(task_id, "succeeded")
        return {
            "status": "SUCCEEDED",
            "nodes": store.node_rows(task_id),
            "artifacts": store.list_artifacts(task_id),
        }
    except Exception as exc:  # 编排失败必须以 FAILED 收场
        logger.exception("dag orchestration failed for %s", task_id)
        store.set_run_state(task_id, "failed")
        return {"status": "FAILED", "message": f"dag orchestration failed: {exc}"}
    finally:
        store.close()
