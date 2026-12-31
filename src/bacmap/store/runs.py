"""运行记录（ADR-18 / §4.6）：证据链 `(strain_id, run_id)` 的 run_id 侧。

每次工作流执行生成一条不可修改的 AnalysisRun：完整解析后参数及哈希、
参考数据库清单、工具实测版本、输入文件 SHA256、随机种子、起止时间。
存两份：analysis_runs 表（SQLite，INSERT-ONLY）+ 运行目录 run_manifest.json
（带自身 SHA256，两者内容一致）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import Migration, migrate

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS analysis_runs (
    run_id          TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL DEFAULT '',
    strain_ids      TEXT NOT NULL DEFAULT '[]',
    workflow        TEXT NOT NULL,
    workflow_commit TEXT NOT NULL DEFAULT '',
    workflow_dirty  INTEGER NOT NULL DEFAULT 0,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    ingested_at     TEXT,
    resolved_config TEXT NOT NULL DEFAULT '{}',
    config_sha256   TEXT NOT NULL DEFAULT '',
    ref_databases   TEXT NOT NULL DEFAULT '[]',
    tool_versions   TEXT NOT NULL DEFAULT '{}',
    env_lock_sha256 TEXT NOT NULL DEFAULT '',
    input_files     TEXT NOT NULL DEFAULT '{}',
    seeds           TEXT NOT NULL DEFAULT '{}',
    nondeterministic_steps TEXT NOT NULL DEFAULT '[]',
    host            TEXT NOT NULL DEFAULT '{}',
    baseline_version TEXT,
    manifest_sha256 TEXT NOT NULL DEFAULT ''
)
"""

# runs.sqlite 的 schema 迁移（ADR-13，v1.5.2）；只追加。
_PURGE_DDL = """
CREATE TABLE IF NOT EXISTS run_artifact_purges (
    purge_id   TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    purged_at  TEXT NOT NULL,
    actor      TEXT NOT NULL DEFAULT '',
    files      INTEGER NOT NULL DEFAULT 0,
    bytes      INTEGER NOT NULL DEFAULT 0,
    note       TEXT NOT NULL DEFAULT ''
)
"""

RUNS_MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline: analysis_runs", (_SCHEMA_SQL,)),
    Migration(
        2,
        "run artifact purges: append-only audit (records stay immutable)",
        (_PURGE_DDL,),
    ),
    Migration(
        3,
        "reanalysis provenance: base run + selected stages",
        (
            "ALTER TABLE analysis_runs ADD COLUMN base_run_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE analysis_runs ADD COLUMN reanalysis_steps TEXT NOT NULL DEFAULT '[]'",
        ),
    ),
)

# 这些状态的任务仍在写/即将写结果，禁止清理产物。
_ACTIVE_TASK_STATES = {"pending", "running", "paused", "awaiting_approval"}



class RefDatabase(BaseModel):
    name: str
    version: str
    checksum: str


class AnalysisRun(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    run_id: str = Field(default_factory=lambda: uuid4().hex)
    task_id: str = ""
    strain_ids: list[str] = []
    workflow: str
    workflow_commit: str = ""
    workflow_dirty: bool = False
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    ingested_at: datetime | None = None
    resolved_config: dict[str, Any] = {}
    config_sha256: str = ""
    ref_databases: list[RefDatabase] = []
    tool_versions: dict[str, str] = {}
    env_lock_sha256: str = ""
    input_files: dict[str, str] = {}
    seeds: dict[str, int] = {}
    nondeterministic_steps: list[str] = []
    host: dict[str, Any] = {}
    baseline_version: str | None = None
    base_run_id: str = ""
    reanalysis_steps: list[str] = []
    manifest_sha256: str = ""


def _connect_rw(
    db_path: Path,
    *,
    isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED",
) -> sqlite3.Connection:
    return connect_sqlite(
        db_path,
        timeout=30.0,
        wal=True,
        foreign_keys=True,
        isolation_level=isolation_level,
        row_factory=False,
    )


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    return connect_sqlite(
        db_path,
        timeout=30.0,
        wal=False,
        foreign_keys=False,
        row_factory=False,
        read_only=True,
    )


def file_sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(chunk):
            h.update(block)
    return h.hexdigest()


def probe_tool_versions(tools: list[str], timeout: int = 20) -> dict[str, str]:
    """运行时实测版本（ADR-18）：优先 JSON 内嵌版本是第 5 步工具适配器的事，
    这里是回退通道——逐工具调 --version 取首个非空行。"""
    versions: dict[str, str] = {}
    for tool in tools:
        try:
            proc = subprocess.run(
                [tool, "--version"], capture_output=True, text=True, timeout=timeout
            )
            out = (proc.stdout or proc.stderr).strip().splitlines()
            versions[tool] = out[0].strip() if out else f"exit={proc.returncode}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            versions[tool] = f"unavailable: {type(exc).__name__}"
    return versions


def _workflow_git(workflow_dir: Path) -> tuple[str, bool]:
    """工作流目录的 Git commit 与 dirty 标记（ADR-18）；非 git 仓库 → ("", False)。"""
    try:
        head = subprocess.run(
            ["git", "-C", str(workflow_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if head.returncode != 0:
            return "", False
        status = subprocess.run(
            ["git", "-C", str(workflow_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return head.stdout.strip(), bool(status.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return "", False


def resolve_config(workflow_dir: Path, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """合并 config.yaml、config.local.yaml 与覆盖项后的完整参数（递归深合并）。"""
    from bacmap.core.pipeline.resources import deep_merge

    cfg: dict[str, Any] = {}
    for name in ("config.yaml", "config.local.yaml"):
        cfg_path = workflow_dir / "config" / name
        if not cfg_path.is_file():
            continue
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            cfg = deep_merge(cfg, loaded)
    if overrides:
        cfg = deep_merge(cfg, overrides)
    return cfg


def load_ref_databases(refs_dir: Path) -> list[RefDatabase]:
    """读取部署期登记的外部工具数据库（ADR-20 → AnalysisRun.ref_databases）。

    manifest 形如 ``$BACMAP_HOME/refs/manifest.json``::

        {"databases": [{"name": "gspec:card", "version": "3.2.6", "checksum": "..."}]}

    接受裸列表或带 ``databases`` 键的对象；文件缺失/条目非法时返回 ``[]``
    （不猜测、不做昂贵的目录全量哈希——校验值由部署方在登记时写入）。
    """
    manifest = refs_dir / "manifest.json"
    if not manifest.is_file():
        return []
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("databases") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return []
    out: list[RefDatabase] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        version = entry.get("version")
        if not name or version is None:
            continue
        out.append(
            RefDatabase(
                name=str(name),
                version=str(version),
                checksum=str(entry.get("checksum", "")),
            )
        )
    return out


def _resolve_tool_selection(
    resolved: dict[str, Any], workflow_dir: Path
) -> Path | None:
    """Locate the optional tool_selection overlay for the run record.

    Mirrors the Snakefile precedence: explicit ``tool_selection`` (or legacy
    ``db_selection``) config → new/legacy env vars → new/legacy config file.
    """
    raw = str(
        resolved.get("tool_selection") or resolved.get("db_selection") or ""
    ).strip()
    project_root = Path(
        str(resolved.get("project_root") or workflow_dir.parents[1])
    ).expanduser()
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else project_root / path
    for env_name in ("BACMAP_TOOL_SELECTION", "BACMAP_DB_SELECTION"):
        env_value = os.environ.get(env_name, "").strip()
        if env_value:
            return Path(env_value).expanduser()
    for name in ("tool_selection.yaml", "db_selection.yaml"):
        candidate = project_root / "config" / name
        if candidate.is_file():
            return candidate
    return None


def _coerce_seed(value: Any, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            num = float(text)
        except ValueError:
            return default
        return int(num) if math.isfinite(num) else default
    return default


def create_run(
    workflow: str,
    workflow_dir: Path,
    strain_ids: list[str],
    overrides: dict[str, Any] | None = None,
    input_files: list[Path] | None = None,
    db_path: Path | None = None,
    task_id: str = "",
    refs_dir: Path | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    base_run_id: str = "",
    reanalysis_steps: list[str] | None = None,
    baseline_version: str | None = None,
) -> AnalysisRun:
    """登记一次运行记录。

    ``started_at`` / ``finished_at`` 由调用方传入**真实执行区间**（v1.10.25）。
    运行记录在管线结束后才登记，历史上两个字段都由 ``default_factory`` 取
    "登记此刻"，导致每轮运行耗时恒为几十毫秒；缺省值保留，供离线构造/测试。
    """
    from bacmap.config import BACMAP_HOME, REFS_DIR, env_lock_path
    from bacmap.core.tool_selection import file_hash, is_legacy_path

    resolved = resolve_config(workflow_dir, overrides)
    selection_path = _resolve_tool_selection(resolved, workflow_dir)
    if selection_path is not None and selection_path.is_file():
        resolved["tool_selection_effective"] = str(selection_path)
        resolved["tool_selection_sha256"] = file_hash(selection_path)
        if is_legacy_path(selection_path):
            resolved["tool_selection_legacy"] = True

    # 随机种子（ADR-18）：iqtree 固定种子为基线，config.yaml 的 seeds 段可覆盖/扩展。
    iqtree_seed = _coerce_seed(resolved.get("iqtree_seed"), 42)
    seeds: dict[str, int] = {"iqtree": iqtree_seed if iqtree_seed is not None else 42}
    configured_seeds = resolved.get("seeds")
    if isinstance(configured_seeds, dict):
        for k, v in configured_seeds.items():
            parsed_seed = _coerce_seed(v)
            if parsed_seed is not None:
                seeds[str(k)] = parsed_seed

    # 无法固定随机性的步骤由 config.yaml 显式声明（ADR-18），不猜测。
    nondeterministic = [
        str(s)
        for s in (resolved.get("nondeterministic_steps") or [])
        if s is not None and str(s).strip()
    ]
    commit, dirty = _workflow_git(workflow_dir)
    run = AnalysisRun(
        task_id=task_id,
        strain_ids=strain_ids,
        workflow=workflow,
        workflow_commit=commit,
        workflow_dirty=dirty,
        started_at=started_at or datetime.now(UTC),
        finished_at=finished_at,
        resolved_config=resolved,
        config_sha256=hashlib.sha256(
            json.dumps(resolved, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest(),
        tool_versions=probe_tool_versions(
            [
                "snakemake",
                "fastp",
                "spades.py",
                "blastn",
                "gspec",
                "gmlst",
                "bakta",
                "amrfinder",
                "quast.py",
                "iqtree",
            ]
        ),
        input_files={str(p): file_sha256(p) for p in (input_files or []) if Path(p).is_file()},
        seeds=seeds,
        nondeterministic_steps=nondeterministic,
        ref_databases=load_ref_databases(refs_dir or REFS_DIR),
        host={"hostname": _hostname()},
        baseline_version=baseline_version,
        base_run_id=base_run_id,
        reanalysis_steps=list(reanalysis_steps or []),
    )
    lock = env_lock_path()
    if lock is not None:
        run.env_lock_sha256 = file_sha256(lock)
    # 运行对象保留候选哈希（便于显式 write_manifest 调用），但数据库在
    # finalize_run 封存前不落 manifest_sha256：避免"库里有哈希、磁盘无 manifest"
    # 的崩溃中间态被误认为完整封存。
    run.manifest_sha256 = compute_manifest_sha256(run)

    target = Path(db_path or (BACMAP_HOME / "runs.sqlite"))
    migrate(target, RUNS_MIGRATIONS)
    with closing(_connect_rw(target)) as conn, conn:
        conn.execute(
            "INSERT INTO analysis_runs (run_id, task_id, strain_ids, workflow, workflow_commit,"
            " workflow_dirty, started_at, finished_at, resolved_config, config_sha256,"
            " ref_databases, tool_versions, env_lock_sha256, input_files, seeds,"
            " nondeterministic_steps, host, manifest_sha256, base_run_id, reanalysis_steps,"
            " baseline_version)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run.run_id, run.task_id, json.dumps(run.strain_ids), run.workflow,
                run.workflow_commit, int(run.workflow_dirty),
                run.started_at.isoformat(),
                run.finished_at.isoformat() if run.finished_at else None,
                json.dumps(run.resolved_config, ensure_ascii=False),
                run.config_sha256, json.dumps([r.model_dump() for r in run.ref_databases]),
                json.dumps(run.tool_versions), run.env_lock_sha256,
                json.dumps(run.input_files), json.dumps(run.seeds),
                json.dumps(run.nondeterministic_steps), json.dumps(run.host),
                "", run.base_run_id, json.dumps(run.reanalysis_steps),
                run.baseline_version,
            ),
        )
    return run


def finish_run(
    run: AnalysisRun, db_path: Path | None = None, runs_root: Path | None = None
) -> None:
    """补齐结束时间，但不绕过封存：已封存记录保持原 finished_at/manifest。

    在单个 ``BEGIN IMMEDIATE`` 事务内原子读取并更新未封存记录的 ``finished_at``，
    防止与并发 ``finalize_run`` 竞态导致内存态与数据库漂移；历史库中若已有哈希
    但无 ``finished_at``，则转交 ``finalize_run`` 同步封存。
    """
    from bacmap.config import BACMAP_HOME

    target = Path(db_path or (BACMAP_HOME / "runs.sqlite"))
    migrate(target, RUNS_MIGRATIONS)
    needs_finalize = False
    with closing(_connect_rw(target, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT finished_at, manifest_sha256 FROM analysis_runs WHERE run_id = ?",
                (run.run_id,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return
            existing_finished = row[0]
            existing_hash = str(row[1] or "")
            if existing_finished:
                conn.execute("COMMIT")
                run.finished_at = datetime.fromisoformat(str(existing_finished))
                run.manifest_sha256 = existing_hash
                return
            if existing_hash:
                conn.execute("COMMIT")
                needs_finalize = True
            else:
                finished_at = datetime.now(UTC)
                conn.execute(
                    "UPDATE analysis_runs SET finished_at = ?"
                    " WHERE run_id = ? AND finished_at IS NULL AND manifest_sha256 = ''",
                    (finished_at.isoformat(), run.run_id),
                )
                conn.execute("COMMIT")
                run.finished_at = finished_at
                return
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    if needs_finalize:
        sealed = finalize_run(
            run.run_id, target, Path(runs_root or target.parent / "runs")
        )
        if sealed is not None:
            run.finished_at = sealed.finished_at
            run.manifest_sha256 = sealed.manifest_sha256


def mark_ingested(run_id: str, db_path: Path) -> None:
    """标记运行记录已入库 GOM（ADR-18 的 ``ingested_at``）；幂等，不覆盖首次时间。

    ``ingested_at`` 属于可变生命周期字段，不进入 manifest 封存载荷；因此入库后
    无需改写 run_manifest.json 或 manifest_sha256，数据库行与 manifest 仍一致。
    """
    with closing(_connect_rw(db_path)) as conn, conn:
        conn.execute(
            "UPDATE analysis_runs SET ingested_at = ?"
            " WHERE run_id = ? AND ingested_at IS NULL",
            (datetime.now(UTC).isoformat(), run_id),
        )


# 列表排序白名单（字段名 → SQL 列）；不在白名单里的值回落到 started_at。
RUN_SORT_FIELDS = {
    "run_id": "run_id",
    "task_id": "task_id",
    "workflow": "workflow",
    "started_at": "started_at",
    "finished_at": "finished_at",
    "baseline_version": "baseline_version",
}


def list_runs(
    db_path: Path,
    limit: int = 50,
    *,
    offset: int = 0,
    sort: str = "started_at",
    order: str = "desc",
) -> list[dict[str, Any]]:
    """运行记录摘要行（默认按开始时间倒序；``sort``/``order`` 可换列）。"""
    from bacmap.store.ordering import order_clause

    migrate(Path(db_path), RUNS_MIGRATIONS)
    clause = order_clause(
        RUN_SORT_FIELDS, sort, order, tiebreak="run_id", default="started_at"
    )
    conn = _connect_rw(db_path)
    conn.row_factory = sqlite3.Row
    # 排序列只来自白名单常量（RUN_SORT_FIELDS），值一律 ? 绑定。
    sql = (
        "SELECT run_id, task_id, strain_ids, workflow, workflow_commit, started_at,"  # noqa: S608
        " finished_at, baseline_version FROM analysis_runs"
        f"{clause} LIMIT ? OFFSET ?"
    )
    try:
        rows = conn.execute(sql, (max(1, min(limit, 500)), max(0, offset))).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["strain_ids"] = json.loads(item.get("strain_ids") or "[]")
        out.append(item)
    return out


def count_runs(db_path: Path) -> int:
    """运行记录总数（分页用）。"""
    migrate(Path(db_path), RUNS_MIGRATIONS)
    with closing(_connect_rw(db_path)) as conn:
        row = conn.execute("SELECT COUNT(*) FROM analysis_runs").fetchone()
    return int(row[0]) if row else 0


_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _is_safe_id(value: str) -> bool:
    return bool(_TASK_ID_RE.fullmatch(value)) and value not in {".", ".."}


def _task_state(home: Path, task_id: str) -> str:
    """读取任务状态；任务库/任务行缺失或不可读一律 fail-closed 抛 ValueError。"""
    db = home / "tasks.sqlite"
    if not db.exists():
        raise ValueError(
            f"cannot read task state for {task_id} from {db}:"
            " tasks database is missing; refusing to purge artifacts"
        )
    try:
        with closing(_connect_ro(db)) as conn:
            row = conn.execute(
                "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
    except sqlite3.Error as exc:
        # "没有任务行" 与 "任务库读不出来" 必须区分：两者都不能放行删除
        # 可能仍在运行的产物（fail closed）。
        raise ValueError(
            f"cannot read task state for {task_id} from {db}: {exc};"
            " refusing to purge artifacts"
        ) from exc
    if row is None:
        raise ValueError(
            f"cannot read task state for {task_id} from {db}:"
            " task row is missing; refusing to purge artifacts"
        )
    return str(row[0])


def _ensure_task_exclusive(db_path: Path, run_id: str, task_id: str) -> None:
    """同一 task_id 只允许一条运行记录，防止共享产物目录被误删。"""
    with closing(_connect_rw(db_path)) as conn:
        rows = conn.execute(
            "SELECT run_id FROM analysis_runs WHERE task_id = ?", (task_id,)
        ).fetchall()
    run_ids = [str(r[0]) for r in rows]
    if run_ids != [run_id]:
        raise ValueError(
            f"task_id {task_id!r} is shared by {len(run_ids)} run record(s)"
            f" ({', '.join(run_ids[:5])}); refusing to purge shared artifacts"
        )


def _gom_run_dir_references(home: Path, run_dir: Path) -> list[str]:
    """GOM file_artifacts 中指向 run_dir 的引用（存在则拒绝清理）。"""
    gom_db = home / "gom.sqlite"
    if not gom_db.is_file():
        return []
    run_resolved = run_dir.resolve()
    try:
        with closing(_connect_ro(gom_db)) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'file_artifacts'"
            ).fetchone()
            if has_table is None:
                return []
            rows = conn.execute(
                "SELECT artifact_id, object_id, version, file_path FROM file_artifacts"
            ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(
            f"cannot inspect GOM file_artifacts for {run_dir}: {exc};"
            " refusing to purge artifacts"
        ) from exc
    refs: list[str] = []
    for artifact_id, object_id, version, raw_path in rows:
        path = Path(str(raw_path or ""))
        if not str(path):
            continue
        if not path.is_absolute():
            path = home / path
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            continue
        if resolved == run_resolved or run_resolved in resolved.parents:
            refs.append(
                f"gom_artifact:{artifact_id}({object_id} v{version})"
            )
    return refs


def _walk_json_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _walk_json_strings(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_json_strings(item)


def _path_matches_prefix(text: str, prefix: str) -> bool:
    if not prefix:
        return False
    norm = prefix.rstrip("/\\")
    if not norm:
        return False
    return text == norm or text.startswith(norm + "/") or text.startswith(norm + os.sep)


def _baseline_run_dir_references(
    home: Path, run_id: str, run_dir: Path
) -> list[str]:
    """baseline 候选/已发布 manifest 对 run_id 或 run_dir 的引用（存在则拒绝）。"""
    db = home / "baseline.sqlite"
    if not db.is_file():
        return []
    run_abs = str(run_dir.resolve())
    try:
        run_rel = str(run_dir.resolve().relative_to(home.resolve()))
    except (OSError, ValueError):
        run_rel = ""
    refs: list[str] = []
    try:
        with closing(_connect_ro(db)) as conn:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            sources: list[tuple[str, Any]] = []
            if "baseline_candidates" in tables:
                for task_id, raw in conn.execute(
                    "SELECT task_id, manifest_json FROM baseline_candidates"
                ):
                    sources.append((f"baseline_candidate:{task_id}", raw))
            if "baseline_releases" in tables:
                for version, raw in conn.execute(
                    "SELECT version, manifest_json FROM baseline_releases"
                ):
                    sources.append((f"baseline_release:{version}", raw))
    except sqlite3.Error as exc:
        raise ValueError(
            f"cannot inspect baseline references for {run_dir}: {exc};"
            " refusing to purge artifacts"
        ) from exc
    for label, raw in sources:
        try:
            payload = json.loads(str(raw or "{}"))
        except (TypeError, ValueError):
            payload = {"raw": str(raw or "")}
        for text in _walk_json_strings(payload):
            if text == run_id:
                refs.append(label)
                break
            if _path_matches_prefix(text, run_abs) or _path_matches_prefix(text, run_rel):
                refs.append(label)
                break
    return refs


def _snv_run_dir_references(
    home: Path, run_id: str, run_dir: Path
) -> list[str]:
    """SNV 索引中仍指向 run_dir 的 .skf 文件引用（存在则拒绝清理）。"""
    snv_db = home / "data" / "snv.sqlite"
    if not snv_db.is_file():
        return []
    run_resolved = run_dir.resolve()
    try:
        with closing(_connect_ro(snv_db)) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'snv_profiles'"
            ).fetchone()
            if has_table is None:
                return []
            rows = conn.execute(
                "SELECT sample_id, run_id, skf_path, gate_status FROM snv_profiles"
            ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(
            f"cannot inspect snv references for {run_dir}: {exc};"
            " refusing to purge artifacts"
        ) from exc
    refs: list[str] = []
    for sample_id, row_run_id, raw_path, gate_status in rows:
        raw_text = str(raw_path or "").strip()
        if not raw_text:
            continue
        if str(gate_status or "") != "ok" and str(row_run_id or "") != run_id:
            continue
        path = Path(raw_text)
        if not path.is_absolute():
            path = home / path
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            continue
        if resolved == run_resolved or run_resolved in resolved.parents:
            refs.append(f"snv_profile:{sample_id}")
    return refs


def _run_dir_references(home: Path, run_id: str, run_dir: Path) -> list[str]:
    refs = _gom_run_dir_references(home, run_dir)
    refs.extend(_baseline_run_dir_references(home, run_id, run_dir))
    refs.extend(_snv_run_dir_references(home, run_id, run_dir))
    return refs


def _latest_alias_names(home: Path, run_dir: Path) -> list[str]:
    """指向该 run 目录（或其子目录）的 results 扁平别名。"""
    from bacmap.store.results_layout import results_root

    root = results_root(home)
    if not root.is_dir():
        return []
    target = run_dir.resolve()
    names: list[str] = []
    for link in root.iterdir():
        if not link.is_symlink():
            continue
        try:
            resolved = link.resolve()
        except OSError:
            continue
        if resolved == target or target in resolved.parents:
            names.append(link.name)
    return sorted(names)


def _purged_at(db_path: Path, run_id: str) -> str | None:
    if not Path(db_path).is_file():
        return None
    migrate(Path(db_path), RUNS_MIGRATIONS)
    with closing(_connect_rw(db_path)) as conn:
        row = conn.execute(
            "SELECT purged_at FROM run_artifact_purges"
            " WHERE run_id = ? ORDER BY purged_at DESC LIMIT 1",
            (run_id,),
        ).fetchone()
    return str(row[0]) if row else None


def _purge_quarantined(
    *,
    home: Path,
    run_dir: Path,
    db_path: Path,
    run_id: str,
    task_id: str,
    actor: str,
    files: int,
    size: int,
    note: str,
) -> None:
    """两阶段清理：移出可见路径 → 复核引用 → 事务内写审计 → rmtree → 提交审计。

    审计 INSERT 与 rmtree 同处一个未提交的 IMMEDIATE 事务：rmtree 失败时事务
    回滚（不留下"已完成"审计），产物恢复原路径；只有 rmtree 成功才提交审计。
    若进程在两者之间崩溃，quarantine 目录仍在原处供人工恢复。
    """
    quarantine = run_dir.with_name(f".{run_dir.name}.purging-{uuid4().hex}")
    run_dir.rename(quarantine)
    restored = False
    conn: sqlite3.Connection | None = None
    try:
        late_state = _task_state(home, task_id)
        if late_state in _ACTIVE_TASK_STATES:
            quarantine.rename(run_dir)
            restored = True
            raise ValueError(
                f"task {task_id} is {late_state}; wait for it to finish before purging artifacts"
            )
        try:
            _ensure_task_exclusive(db_path, run_id, task_id)
        except ValueError:
            quarantine.rename(run_dir)
            restored = True
            raise
        late_links = _latest_alias_names(home, run_dir)
        if late_links:
            quarantine.rename(run_dir)
            restored = True
            preview = ", ".join(late_links[:5])
            if len(late_links) > 5:
                preview += f", … (+{len(late_links) - 5} more)"
            raise ValueError(
                f"run is the latest result for {len(late_links)} sample(s)"
                f" ({preview}); run a newer analysis before purging artifacts"
            )
        late_refs = _run_dir_references(home, run_id, run_dir)
        if late_refs:
            quarantine.rename(run_dir)
            restored = True
            raise ValueError(
                "run artifacts are still referenced by "
                f"{', '.join(late_refs[:5])}; refusing to purge artifacts"
            )
        migrate(db_path, RUNS_MIGRATIONS)
        conn = _connect_rw(db_path, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO run_artifact_purges"
            " (purge_id, run_id, task_id, purged_at, actor, files, bytes, note)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                uuid4().hex,
                run_id,
                task_id,
                datetime.now(UTC).isoformat(),
                actor,
                files,
                size,
                note,
            ),
        )
        shutil.rmtree(quarantine)
        conn.commit()
        conn.close()
        conn = None
    except BaseException:
        if conn is not None:
            with suppress(sqlite3.Error):
                conn.rollback()
            with suppress(sqlite3.Error):
                conn.close()
        if not restored and quarantine.exists() and not run_dir.exists():
            with suppress(OSError):
                quarantine.rename(run_dir)
        raise


def _confined_run_dir(home: Path, task_id: str) -> Path:
    from bacmap.store.results_layout import run_results_dir

    home_resolved = home.resolve()
    res_dir = home / "results"
    runs_parent = res_dir / "runs"
    if res_dir.is_symlink() or runs_parent.is_symlink():
        raise ValueError(
            f"refusing to purge artifacts through symlinked results directory: {runs_parent}"
        )
    run_dir = run_results_dir(home, task_id)
    if run_dir.is_symlink():
        raise ValueError(f"refusing to purge symlinked run directory: {run_dir}")
    try:
        resolved_run_dir = run_dir.resolve()
        runs_parent_resolved = runs_parent.resolve()
    except OSError as exc:
        raise ValueError(f"cannot resolve run directory {run_dir}: {exc}") from exc
    if (
        resolved_run_dir.parent != runs_parent_resolved
        or not resolved_run_dir.is_relative_to(home_resolved)
    ):
        raise ValueError(f"refusing to purge run directory outside home: {run_dir}")
    return run_dir


def purge_run_artifacts(
    home: Path,
    run_id: str,
    *,
    actor: str = "",
    dry_run: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """清理一次运行的物理产物，保留不可变的运行记录（v1.10.35）。

    仅删除 ``results/runs/<task_id>/``；``analysis_runs`` 行、``run_manifest.json``
    与 GOM 分析对象全部保留。安全规则：

    - 任务仍在 ``pending/running/paused/awaiting_approval`` → 拒绝；
    - 该 run 是任一结果别名（``results/<sample>``）的当前目标 → 拒绝；
    - 重复调用幂等：目录已不存在时返回 ``already_purged``；
    - 删除前把 actor/文件数/字节数写入追加式审计表 ``run_artifact_purges``。

    ``dry_run=True`` 只统计，不删除、不写审计。
    """
    home = Path(home)
    db_path = home / "runs.sqlite"
    run = read_run(run_id, db_path)
    if run is None:
        raise KeyError(run_id)
    task_id = run.task_id
    if not task_id:
        raise ValueError(f"run {run_id!r} has no task_id; there are no artifacts to purge")
    if not _is_safe_id(task_id):
        raise ValueError(f"invalid task id on run {run_id!r}: {task_id!r}")

    _ensure_task_exclusive(db_path, run_id, task_id)

    run_dir = _confined_run_dir(home, task_id)
    latest_links = _latest_alias_names(home, run_dir)
    result: dict[str, Any] = {
        "run_id": run_id,
        "task_id": task_id,
        "purged": False,
        "dry_run": dry_run,
        "files": 0,
        "bytes": 0,
        "latest_links": latest_links,
        "already_purged": False,
        "purged_at": None,
    }

    if not run_dir.is_dir():
        purged_at = _purged_at(db_path, run_id)
        result["already_purged"] = purged_at is not None
        result["purged_at"] = purged_at
        return result

    files = 0
    size = 0
    for path in run_dir.rglob("*"):
        if path.is_file() and not path.is_symlink():
            files += 1
            try:
                size += path.stat().st_size
            except OSError:
                continue
    result["files"] = files
    result["bytes"] = size

    state = _task_state(home, task_id)
    if state in _ACTIVE_TASK_STATES:
        raise ValueError(
            f"task {task_id} is {state}; wait for it to finish before purging artifacts"
        )
    if latest_links:
        preview = ", ".join(latest_links[:5])
        if len(latest_links) > 5:
            preview += f", … (+{len(latest_links) - 5} more)"
        raise ValueError(
            f"run is the latest result for {len(latest_links)} sample(s)"
            f" ({preview}); run a newer analysis before purging artifacts"
        )
    refs = _run_dir_references(home, run_id, run_dir)
    if refs:
        raise ValueError(
            "run artifacts are still referenced by "
            f"{', '.join(refs[:5])}; refusing to purge artifacts"
        )
    if dry_run:
        return result

    try:
        _purge_quarantined(
            home=home,
            run_dir=run_dir,
            db_path=db_path,
            run_id=run_id,
            task_id=task_id,
            actor=actor,
            files=files,
            size=size,
            note=note,
        )
    except FileNotFoundError:
        purged_at = _purged_at(db_path, run_id)
        result["already_purged"] = purged_at is not None
        result["purged_at"] = purged_at
        return result
    result["purged"] = True
    return result


def read_run(run_id: str, db_path: Path) -> AnalysisRun | None:
    """从 analysis_runs 表读回一条运行记录（用于封存 manifest，ADR-18）。"""
    migrate(Path(db_path), RUNS_MIGRATIONS)
    with closing(_connect_rw(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM analysis_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
    if row is None:
        return None
    return _row_to_run(row)


def read_run_by_task(task_id: str, db_path: Path) -> AnalysisRun | None:
    """按 task_id 读回运行记录（研究热点增量匹配用；一次任务通常一条）。"""
    if not task_id or not Path(db_path).is_file():
        return None
    migrate(Path(db_path), RUNS_MIGRATIONS)
    with closing(_connect_rw(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM analysis_runs WHERE task_id = ?"
            " ORDER BY started_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    return _row_to_run(row) if row is not None else None


def _row_to_run(row: sqlite3.Row) -> AnalysisRun:
    return AnalysisRun(
        run_id=row["run_id"],
        task_id=row["task_id"],
        strain_ids=json.loads(row["strain_ids"]),
        workflow=row["workflow"],
        workflow_commit=row["workflow_commit"],
        workflow_dirty=bool(row["workflow_dirty"]),
        started_at=datetime.fromisoformat(row["started_at"]),
        finished_at=datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else None,
        ingested_at=datetime.fromisoformat(row["ingested_at"]) if row["ingested_at"] else None,
        resolved_config=json.loads(row["resolved_config"]),
        config_sha256=row["config_sha256"],
        ref_databases=[RefDatabase(**d) for d in json.loads(row["ref_databases"])],
        tool_versions=json.loads(row["tool_versions"]),
        env_lock_sha256=row["env_lock_sha256"],
        input_files=json.loads(row["input_files"]),
        seeds=json.loads(row["seeds"]),
        nondeterministic_steps=json.loads(row["nondeterministic_steps"]),
        host=json.loads(row["host"]),
        baseline_version=row["baseline_version"],
        base_run_id=row["base_run_id"],
        reanalysis_steps=json.loads(row["reanalysis_steps"] or "[]"),
        manifest_sha256=row["manifest_sha256"],
    )


def finalize_run(run_id: str, db_path: Path, runs_root: Path) -> AnalysisRun | None:
    """封存运行记录：补 finished_at、重算 manifest_sha256、落盘 run_manifest.json。

    表与文件内容一致（ADR-18 §4.6）：在 ``BEGIN IMMEDIATE`` 事务内序列化封存，
    已封存记录保持幂等不变；新封存以 ``WHERE run_id = ? AND manifest_sha256 = ''``
    防止并发覆盖。``ingested_at`` 是可变生命周期字段，不进入封存载荷。
    """
    migrate(Path(db_path), RUNS_MIGRATIONS)
    with closing(_connect_rw(db_path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM analysis_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            run = _row_to_run(row)
            if run.manifest_sha256 and run.finished_at is not None:
                conn.execute("COMMIT")
                run_dir_path = Path(runs_root) / run.run_id
                manifest_path = run_dir_path / "run_manifest.json"
                if run_dir_path.is_symlink() or manifest_path.is_symlink():
                    raise ValueError(
                        f"refusing to operate on symlinked run manifest path: {manifest_path}"
                    )
                if not manifest_path.is_file():
                    write_manifest(run, runs_root)
                return run
            had_hash = bool(run.manifest_sha256)
            if run.finished_at is None:
                run.finished_at = datetime.now(UTC)
            run.manifest_sha256 = compute_manifest_sha256(run)
            write_manifest(run, runs_root)
            if had_hash:
                conn.execute(
                    "UPDATE analysis_runs SET finished_at = ?, manifest_sha256 = ?"
                    " WHERE run_id = ? AND finished_at IS NULL",
                    (run.finished_at.isoformat(), run.manifest_sha256, run.run_id),
                )
            else:
                conn.execute(
                    "UPDATE analysis_runs SET finished_at = ?, manifest_sha256 = ?"
                    " WHERE run_id = ? AND manifest_sha256 = ''",
                    (run.finished_at.isoformat(), run.manifest_sha256, run.run_id),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return run


def set_baseline_version(
    run_id: str, baseline_version: str | None, db_path: Path
) -> bool:
    """在封存前受控写入 ``baseline_version``（已封存记录拒绝修改）。"""
    migrate(Path(db_path), RUNS_MIGRATIONS)
    with closing(_connect_rw(db_path, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT manifest_sha256 FROM analysis_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False
            if str(row[0] or ""):
                conn.execute("ROLLBACK")
                raise ValueError(
                    f"run {run_id!r} is already sealed; baseline_version is immutable"
                )
            conn.execute(
                "UPDATE analysis_runs SET baseline_version = ? WHERE run_id = ?",
                (baseline_version, run_id),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return True


def manifest_payload(run: AnalysisRun) -> dict[str, Any]:
    """manifest 的规范载荷：不可变/封存字段，去掉哈希自身与生命周期字段。

    ``ingested_at`` 在运行封存后由 ``mark_ingested`` 写入，属于可变生命周期
    字段，不纳入封存载荷（否则入库即必然与数据库行漂移）。
    """
    data = run.model_dump(mode="json")
    data.pop("manifest_sha256", None)
    data.pop("ingested_at", None)
    return data


def _canonical_json(payload: dict[str, Any]) -> bytes:
    """RFC 8785 式规范 JSON：键排序、无多余空白、UTF-8 —— 保证可复现哈希。"""
    return json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def compute_manifest_sha256(run: AnalysisRun) -> str:
    """manifest 载荷的规范 JSON 的 SHA256（可被 verify_run_manifest 复算）。"""
    return hashlib.sha256(_canonical_json(manifest_payload(run))).hexdigest()


def write_manifest(run: AnalysisRun, runs_root: Path) -> Path:
    """写 ``runs/<run_id>/run_manifest.json``：原子写入，内容自校验。

    文件带 ``manifest_sha256``；校验时移除该字段、按规范 JSON 复算即可比对
    （``verify_run_manifest``）。写入经临时文件 + ``os.replace``，避免半截文件。
    """
    if not _is_safe_id(run.run_id):
        raise ValueError(f"invalid run_id: {run.run_id!r}")
    runs_root_path = Path(runs_root)
    root = runs_root_path.resolve()
    d = runs_root_path / run.run_id
    if d.is_symlink():
        raise ValueError(f"refusing to write manifest into symlinked run directory: {d}")
    if d.resolve().parent != root:
        raise ValueError(f"run_id escapes runs_root: {run.run_id!r}")
    d.mkdir(parents=True, exist_ok=True)
    path = d / "run_manifest.json"
    if path.is_symlink():
        raise ValueError(f"refusing to overwrite symlinked manifest: {path}")
    payload = manifest_payload(run)
    payload["manifest_sha256"] = run.manifest_sha256
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _verify_db_matches_manifest(
    run_id: str, db_path: Path, payload: dict[str, Any], claimed: str
) -> bool:
    if not db_path.is_file():
        return False
    try:
        with closing(_connect_ro(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM analysis_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return False
    try:
        db_run = _row_to_run(row)
    except (KeyError, TypeError, ValueError):
        return False
    if not db_run.manifest_sha256 or not hmac.compare_digest(
        str(db_run.manifest_sha256), claimed
    ):
        return False
    if db_run.finished_at is None:
        return False
    if payload.get("finished_at") is None:
        return False
    manifest_cmp = {k: v for k, v in payload.items() if k != "ingested_at"}
    db_cmp = manifest_payload(db_run)
    try:
        return _canonical_json(manifest_cmp) == _canonical_json(db_cmp)
    except (TypeError, ValueError):
        return False


def verify_run_manifest(
    run_id: str,
    db_path: Path | None = None,
    runs_root: Path | None = None,
) -> bool:
    """复算 manifest 自校验哈希；可选比对数据库行，缺失/损坏/漂移返回 False。

    支持两种调用方式：
    - ``verify_run_manifest(run_id, db_path, runs_root)``：同时验证文件自哈希、
      数据库行与 manifest 内容一致（含哈希/finished_at/封存状态）；
    - ``verify_run_manifest(run_id, runs_root)``（兼容）：仅验证文件自哈希。
    """
    if runs_root is None:
        if db_path is None:
            return False
        candidate = Path(db_path)
        if candidate.suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
            runs_root = candidate.parent / "runs"
        else:
            runs_root = candidate
            db_path = None
    else:
        db_path = Path(db_path) if db_path is not None else None
    if not _is_safe_id(run_id):
        return False
    runs_root = Path(runs_root)
    root_resolved = runs_root.resolve()
    run_dir_path = runs_root / run_id
    if run_dir_path.is_symlink():
        return False
    path = run_dir_path / "run_manifest.json"
    if path.is_symlink() or not path.is_file():
        return False
    try:
        if path.resolve().parent.parent != root_resolved:
            return False
    except OSError:
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("run_id") != run_id:
        return False
    claimed = payload.pop("manifest_sha256", None)
    if not isinstance(claimed, str):
        return False
    recomputed = hashlib.sha256(_canonical_json(payload)).hexdigest()
    if not hmac.compare_digest(claimed, recomputed):
        return False
    if db_path is not None:
        return _verify_db_matches_manifest(run_id, db_path, payload, claimed)
    return True


def _hostname() -> str:
    import socket

    return socket.gethostname()


# ---------------------------------------------------------------------------
# 运行比较（ADR-18：差异归因 + 不可复现告警）
# ---------------------------------------------------------------------------

_PROVENANCE_DIMS: dict[str, tuple[str, ...]] = {
    "parameters": ("resolved_config", "config_sha256", "seeds"),
    "databases": ("ref_databases",),
    "tools": ("tool_versions", "env_lock_sha256"),
    "inputs": ("input_files",),
    "workflow": ("workflow", "workflow_commit", "workflow_dirty"),
    "baseline": ("baseline_version",),
    "reanalysis": ("base_run_id", "reanalysis_steps"),
    "determinism": ("nondeterministic_steps",),
}


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return value


def compare_runs(a: AnalysisRun, b: AnalysisRun) -> dict[str, Any]:
    """逐字段比较两次运行的来源（参数/数据库/工具/输入/工作流）。

    返回 ``diffs``（每项含 category/field/a/b）与 ``changed_categories``。
    结果层面的比较由调用方（bio_compare_runs）叠加，用于"来源相同但结果不同
    → 标记不可复现"的判定（ADR-18）。
    """
    diffs: list[dict[str, Any]] = []
    changed: set[str] = set()
    for category, fields in _PROVENANCE_DIMS.items():
        for field in fields:
            va, vb = getattr(a, field), getattr(b, field)
            if va != vb:
                diffs.append(
                    {
                        "category": category,
                        "field": field,
                        "a": _jsonable(va),
                        "b": _jsonable(vb),
                    }
                )
                changed.add(category)
    return {
        "run_a": a.run_id,
        "run_b": b.run_id,
        "same_provenance": not diffs,
        "changed_categories": sorted(changed),
        "diffs": diffs,
    }
