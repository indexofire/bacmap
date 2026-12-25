"""DAG 执行状态的持久化：运行、节点、内容寻址产物（P1）。

产物以规范化 JSON 落盘（``$BACMAP_HOME/artifacts/<aa>/<sha256>.json``），
``artifact_id = sha256:<hex>``。同一内容重复写入是幂等的——缓存与重放都依赖
这一点。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bacmap.research.store import RESEARCH_MIGRATIONS, research_db_path
from bacmap.store.migrations import migrate


class ArtifactCorruptionError(ValueError):
    """Content-addressed artifact failed path/hash/JSON integrity verification."""


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {value}")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write via a same-directory temp file + os.replace so readers never see a partial file."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)


class DagStore:
    """DAG 运行状态与产物库（单连接，显式提交）。"""

    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)
        self.db = research_db_path(home)
        migrate(self.db, RESEARCH_MIGRATIONS)
        self.artifacts_dir = self.home / "artifacts"
        self._conn = sqlite3.connect(str(self.db), timeout=30)
        self._conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> DagStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- run ----------------------------------------------------------

    def ensure_run(self, task_id: str, dag_hash: str, data_class: int) -> None:
        now = _now()
        with self._conn:
            previous = self._conn.execute(
                "SELECT dag_hash FROM dag_runs WHERE task_id = ?", (task_id,)
            ).fetchone()
            if previous is not None and str(previous["dag_hash"]) != dag_hash:
                # A changed DAG must not inherit completed nodes/outputs from the old hash.
                self._conn.execute(
                    "DELETE FROM dag_nodes WHERE task_id = ?", (task_id,)
                )
                # Detach (not delete) old metadata: content-addressed rows may still be
                # referenced by other tasks, but this task must not list them again.
                self._conn.execute(
                    "UPDATE dag_artifacts SET producer_task = '', producer_node = ''"
                    " WHERE producer_task = ?",
                    (task_id,),
                )
            self._conn.execute(
                "INSERT INTO dag_runs"
                " (task_id, dag_hash, state, data_class, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(task_id) DO UPDATE SET dag_hash=excluded.dag_hash,"
                " state=excluded.state, data_class=excluded.data_class,"
                " updated_at=excluded.updated_at",
                (task_id, dag_hash, "running", data_class, now, now),
            )

    def set_run_state(self, task_id: str, state: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE dag_runs SET state = ?, updated_at = ? WHERE task_id = ?",
                (state, _now(), task_id),
            )

    def get_run(self, task_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM dag_runs WHERE task_id = ?", (task_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def artifact_data_class(self, artifact_id: str) -> int | None:
        row = self._conn.execute(
            "SELECT data_class FROM dag_artifacts WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
        return int(row["data_class"]) if row is not None else None

    def artifact_metadata(self, artifact_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM dag_artifacts WHERE artifact_id = ?", (artifact_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    # ---- nodes --------------------------------------------------------

    def completed_nodes(self, task_id: str) -> set[str]:
        rows = self._conn.execute(
            "SELECT node_id FROM dag_nodes WHERE task_id = ? AND state = 'succeeded'",
            (task_id,),
        ).fetchall()
        return {str(row["node_id"]) for row in rows}

    def node_outputs(self, task_id: str, node_id: str) -> dict[str, str]:
        row = self._conn.execute(
            "SELECT outputs_json FROM dag_nodes"
            " WHERE task_id = ? AND node_id = ? AND state = 'succeeded'",
            (task_id, node_id),
        ).fetchone()
        if row is None:
            return {}
        return {str(k): str(v) for k, v in json.loads(row["outputs_json"]).items()}

    def mark_running(self, task_id: str, node_id: str, op: str) -> None:
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO dag_nodes (task_id, node_id, op, state, started_at)"
                " VALUES (?,?,?,'running',?)"
                " ON CONFLICT(task_id, node_id) DO UPDATE SET"
                " state='running', op=excluded.op, cache_hit=0, outputs_json='{}',"
                " error='', started_at=excluded.started_at, finished_at=''",
                (task_id, node_id, op, now),
            )

    def mark_succeeded(
        self, task_id: str, node_id: str, outputs: dict[str, str], *, cache_hit: bool = False
    ) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE dag_nodes SET state='succeeded', outputs_json=?, error='',"
                " cache_hit=?, finished_at=? WHERE task_id=? AND node_id=?",
                (
                    json.dumps(outputs, sort_keys=True),
                    1 if cache_hit else 0,
                    _now(),
                    task_id,
                    node_id,
                ),
            )

    def mark_failed(self, task_id: str, node_id: str, error: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO dag_nodes (task_id, node_id, op, state, error, finished_at)"
                " VALUES (?,?,?,'failed',?,?)"
                " ON CONFLICT(task_id, node_id) DO UPDATE SET"
                " state='failed', cache_hit=0, outputs_json='{}', error=excluded.error,"
                " finished_at=excluded.finished_at",
                (task_id, node_id, "", error[:4000], _now()),
            )

    def node_rows(self, task_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM dag_nodes WHERE task_id = ? ORDER BY rowid", (task_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    # ---- cache（P6） ---------------------------------------------------

    def cache_get(self, key: str) -> dict[str, str] | None:
        row = self._conn.execute(
            "SELECT outputs_json FROM dag_cache WHERE cache_key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        with self._conn:
            self._conn.execute(
                "UPDATE dag_cache SET hits = hits + 1, last_hit_at = ? WHERE cache_key = ?",
                (_now(), key),
            )
        return {str(k): str(v) for k, v in json.loads(row["outputs_json"]).items()}

    def cache_put(self, key: str, op: str, outputs: dict[str, str]) -> None:
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO dag_cache (cache_key, op, outputs_json, created_at, last_hit_at)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(cache_key) DO UPDATE SET outputs_json=excluded.outputs_json",
                (key, op, json.dumps(outputs, sort_keys=True), now, now),
            )

    def cache_delete(self, key: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM dag_cache WHERE cache_key = ?", (key,))

    # ---- artifacts ----------------------------------------------------

    def put_artifact(
        self,
        *,
        type_: str,
        value: Any,
        task_id: str,
        node_id: str,
        data_class: int = 2,
    ) -> str:
        payload = json.dumps(
            {"type": type_, "value": value},
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
        digest = hashlib.sha256(payload).hexdigest()
        artifact_id = f"sha256:{digest}"
        path = self.artifacts_dir / digest[:2] / f"{digest}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        existing: bytes | None = None
        try:
            file_stat = path.lstat()
            if stat.S_ISREG(file_stat.st_mode):
                existing = path.read_bytes()
        except OSError:
            # Missing/unreadable/corrupt cached file is rewritten atomically below.
            existing = None
        if existing != payload:
            # Atomic replace also repairs a crash-truncated/corrupt cached file.
            _atomic_write_bytes(path, payload)
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO dag_artifacts (artifact_id, type, sha256, path,"
                " producer_task, producer_node, data_class, size_bytes, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(artifact_id) DO UPDATE SET"
                " data_class = CASE"
                "   WHEN excluded.data_class > dag_artifacts.data_class"
                "   THEN excluded.data_class ELSE dag_artifacts.data_class END,"
                " producer_task = CASE"
                "   WHEN dag_artifacts.producer_task = ''"
                "     OR EXISTS ("
                "       SELECT 1 FROM dag_nodes n"
                "       WHERE n.task_id = dag_artifacts.producer_task"
                "         AND n.node_id = dag_artifacts.producer_node"
                "         AND n.state IN ('failed', 'cancelled')"
                "     )"
                "   THEN excluded.producer_task ELSE dag_artifacts.producer_task END,"
                " producer_node = CASE"
                "   WHEN dag_artifacts.producer_task = ''"
                "     OR EXISTS ("
                "       SELECT 1 FROM dag_nodes n"
                "       WHERE n.task_id = dag_artifacts.producer_task"
                "         AND n.node_id = dag_artifacts.producer_node"
                "         AND n.state IN ('failed', 'cancelled')"
                "     )"
                "   THEN excluded.producer_node ELSE dag_artifacts.producer_node END,"
                " created_at = CASE"
                "   WHEN dag_artifacts.producer_task = ''"
                "     OR EXISTS ("
                "       SELECT 1 FROM dag_nodes n"
                "       WHERE n.task_id = dag_artifacts.producer_task"
                "         AND n.node_id = dag_artifacts.producer_node"
                "         AND n.state IN ('failed', 'cancelled')"
                "     )"
                "   THEN excluded.created_at ELSE dag_artifacts.created_at END",
                (
                    artifact_id,
                    type_,
                    digest,
                    str(path.relative_to(self.home)),
                    task_id,
                    node_id,
                    data_class,
                    len(payload),
                    now,
                ),
            )
        return artifact_id

    def _verified_artifact_path(self, relative_path: str) -> Path:
        """Resolve a stored artifact path without escaping ``artifacts/`` or symlinks."""
        raw = Path(relative_path)
        if raw.is_absolute() or not raw.parts or ".." in raw.parts:
            raise ArtifactCorruptionError(
                f"artifact path escapes the artifact store: {relative_path!r}"
            )
        current = self.home
        for part in raw.parts:
            current = current / part
            try:
                entry = current.lstat()
            except OSError as exc:
                raise ArtifactCorruptionError(
                    f"artifact file is missing or unreadable: {relative_path!r}"
                ) from exc
            if stat.S_ISLNK(entry.st_mode):
                raise ArtifactCorruptionError(
                    f"artifact path traverses a symlink: {relative_path!r}"
                )
        try:
            resolved = current.resolve(strict=True)
        except OSError as exc:
            raise ArtifactCorruptionError(
                f"artifact path cannot be resolved: {relative_path!r}"
            ) from exc
        artifacts_root = self.artifacts_dir.resolve()
        if not resolved.is_relative_to(artifacts_root):
            raise ArtifactCorruptionError(
                f"artifact path escapes artifacts directory: {relative_path!r}"
            )
        if not stat.S_ISREG(current.lstat().st_mode):
            raise ArtifactCorruptionError(
                f"artifact path is not a regular file: {relative_path!r}"
            )
        return current

    @staticmethod
    def _read_regular_file(path: Path) -> bytes:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise ArtifactCorruptionError(f"artifact file cannot be opened: {path}") from exc
        try:
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode):
                raise ArtifactCorruptionError(f"artifact is not a regular file: {path}")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                return handle.read()
        finally:
            if fd >= 0:
                os.close(fd)

    def load_artifact(self, artifact_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT path, sha256 FROM dag_artifacts WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such artifact: {artifact_id}")
        path = self._verified_artifact_path(str(row["path"]))
        data = self._read_regular_file(path)
        digest = hashlib.sha256(data).hexdigest()
        expected = str(row["sha256"])
        if digest != expected or artifact_id != f"sha256:{digest}":
            raise ArtifactCorruptionError(
                f"artifact content hash mismatch for {artifact_id}:"
                f" expected {expected}, got {digest}"
            )
        try:
            loaded = json.loads(
                data.decode("utf-8"), parse_constant=_reject_json_constant
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise ArtifactCorruptionError(
                f"artifact {artifact_id} is not valid strict JSON: {exc}"
            ) from exc
        if not isinstance(loaded, dict):
            raise ArtifactCorruptionError(
                f"artifact {artifact_id} payload is not a JSON object"
            )
        return dict(loaded)

    def gc(self, *, keep_days: int = 0, dry_run: bool = True) -> dict[str, Any]:
        """删除无引用的产物（节点输出 + Text.claims 证据之外）。"""
        def _collect_targets() -> list[dict[str, Any]]:
            referenced: set[str] = set()
            for row in self._conn.execute("SELECT outputs_json FROM dag_nodes"):
                referenced |= {str(v) for v in json.loads(row["outputs_json"]).values()}
            for row in self._conn.execute("SELECT outputs_json FROM dag_cache"):
                referenced |= {
                    str(v) for v in json.loads(row["outputs_json"] or "{}").values()
                }
            for row in self._conn.execute(
                "SELECT a.artifact_id FROM dag_artifacts a "
                "JOIN dag_nodes n "
                "  ON n.task_id = a.producer_task AND n.node_id = a.producer_node "
                "WHERE n.state = 'running'"
            ):
                referenced.add(str(row["artifact_id"]))
            for row in self._conn.execute(
                "SELECT artifact_id FROM dag_artifacts WHERE type = 'Text'"
            ):
                try:
                    payload = self.load_artifact(str(row["artifact_id"]))
                except (KeyError, OSError, ValueError):
                    continue
                for claim in (payload.get("value") or {}).get("claims", []):
                    referenced |= {str(item) for item in claim.get("evidence", [])}

            cutoff = datetime.now(UTC) - timedelta(days=max(0, keep_days))
            rows = self._conn.execute("SELECT * FROM dag_artifacts").fetchall()
            return [
                dict(row)
                for row in rows
                if str(row["artifact_id"]) not in referenced
                and str(row["created_at"]) < cutoff.isoformat()
            ]

        if dry_run:
            targets = _collect_targets()
            return {
                "dry_run": True,
                "artifacts": len(targets),
                "bytes": sum(int(row["size_bytes"]) for row in targets),
                "ids": [row["artifact_id"] for row in targets],
            }

        unlink_paths: list[Path] = []
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            targets = _collect_targets()
            for row in targets:
                self._conn.execute(
                    "DELETE FROM dag_artifacts WHERE artifact_id = ?",
                    (row["artifact_id"],),
                )
                try:
                    unlink_paths.append(self._verified_artifact_path(str(row["path"])))
                except ArtifactCorruptionError:
                    continue
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        for path in unlink_paths:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        return {
            "dry_run": False,
            "artifacts": len(targets),
            "bytes": sum(int(row["size_bytes"]) for row in targets),
            "ids": [row["artifact_id"] for row in targets],
        }

    def list_artifacts(self, task_id: str) -> list[dict[str, Any]]:
        """任务可见产物：成功节点引用的 + 当前运行中节点刚产出的（含缓存复用）。

        缓存命中时产物由别的任务产出，但仍须能从当前任务列出/导出。失败/旧
        DAG 节点留下的 outputs_json 或生产索引不得再暴露给任务。
        """
        node_rows = self._conn.execute(
            "SELECT node_id, state, outputs_json FROM dag_nodes WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        used: set[str] = set()
        running_nodes: set[str] = set()
        for row in node_rows:
            state = str(row["state"])
            if state == "succeeded":
                outputs = json.loads(row["outputs_json"] or "{}")
                used |= {str(v) for v in outputs.values()}
            elif state == "running":
                running_nodes.add(str(row["node_id"]))
        if not node_rows:
            # Direct store writes (and legacy pre-node artifacts) keep producer fallback.
            rows = self._conn.execute(
                "SELECT * FROM dag_artifacts WHERE producer_task = ? ORDER BY rowid",
                (task_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        if running_nodes:
            for artifact_row in self._conn.execute(
                "SELECT artifact_id, producer_node FROM dag_artifacts WHERE producer_task = ?",
                (task_id,),
            ):
                if str(artifact_row["producer_node"]) in running_nodes:
                    used.add(str(artifact_row["artifact_id"]))
        if not used:
            return []
        placeholders = ",".join("?" * len(used))
        rows = self._conn.execute(
            f"SELECT * FROM dag_artifacts WHERE artifact_id IN ({placeholders})"  # noqa: S608
            " ORDER BY rowid",
            tuple(sorted(used)),
        ).fetchall()
        return [dict(row) for row in rows]
