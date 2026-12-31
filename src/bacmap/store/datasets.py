"""外部数据登记（A 方案：零拷贝只读挂载 + SHA256 证据链，ADR-11/ADR-18）。

设计要点：
- **不复制**原始数据：登记其身份（源路径、逐文件 SHA256、清单哈希、大小、来源
  描述符 dev/inode/mtime），沙箱以只读 bind-mount 原始路径（ADR-11"数据只读挂载"）。
- **按需物化**（materialize）留作可选（默认关），仅当用户要求可移植/防删除时使用。
- 哈希用 SHA256（与 file_artifacts / ADR-18 input_files / ref_databases 一致），
  用于完整性、去重与证据链；它是"指纹"不是"定位器"——原始数据删除后无法据此找回。
- 目录不能整体哈希 → 逐文件 SHA256 + 清单哈希（manifest_sha256）；同内容按清单哈希去重。

完整性边界（v1.10.92 audit）：
- 只接受常规文件/目录；FIFO、设备、socket 在哈希前拒绝，目录内符号链接一律拒绝。
- 去重命中时必须重新扫描候选登记的 ``resolved_path`` 并与 manifest 比对；陈旧/
  缺失路径不会被复用，也不会被另一路径的哈希"洗白"。
- ``data_class`` 是 D0–D4 封闭集合，并在 IMMEDIATE 事务内只做单调升级（D4 不降级），
  不再用 ``INSERT OR REPLACE`` 丢弃原登记审计字段。
- schema 只由 gom.sqlite 的迁移清单创建；本模块不在迁移之外执行建表 DDL。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite

_CHUNK = 8 * 1024 * 1024
_CLASS_RANK = {"D0": 0, "D1": 1, "D2": 2, "D3": 3, "D4": 4}
# 同内核粗粒度时钟滴答（约 1–4 ms）内原地等长改写可能共享相同 mtime_ns/ctime_ns；
# 仅当目标最近修改时间早于当前时刻至少 50 ms 时才允许跨路径复用无锁预校验指纹。
_RACY_STAT_WINDOW_NS = 50_000_000
_DatasetFingerprint = tuple[tuple[str, int, int, int, int, int], ...]

# 仅作为 GOM 迁移 1 的基线 DDL 来源引用；DatasetRegistry 自身绝不执行这些 DDL。
_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS datasets (
        dataset_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        source_path TEXT NOT NULL,
        resolved_path TEXT NOT NULL,
        entries_json TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL,
        total_size INTEGER NOT NULL,
        mtime TEXT NOT NULL,
        device INTEGER NOT NULL,
        inode INTEGER NOT NULL,
        data_class TEXT NOT NULL,
        registered_by TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        status TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_datasets_manifest ON datasets(manifest_sha256)",
    "CREATE INDEX IF NOT EXISTS idx_datasets_resolved ON datasets(resolved_path)",
]


def _hash_regular_file(path: Path) -> tuple[str, os.stat_result]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"cannot open regular dataset file {path}: {exc}") from exc
    fh = None
    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise ValueError(f"dataset file is not regular: {path}")
        fh = os.fdopen(fd, "rb")
        fd = -1
        h = hashlib.sha256()
        bytes_read = 0
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
            bytes_read += len(chunk)
        st_after = os.fstat(fh.fileno())
        if bytes_read != int(st_before.st_size) or (
            int(st_before.st_dev),
            int(st_before.st_ino),
            int(st_before.st_size),
            int(st_before.st_mtime_ns),
            int(st_before.st_ctime_ns),
        ) != (
            int(st_after.st_dev),
            int(st_after.st_ino),
            int(st_after.st_size),
            int(st_after.st_mtime_ns),
            int(st_after.st_ctime_ns),
        ):
            raise ValueError(f"dataset file changed while hashing: {path}")
        return h.hexdigest(), st_after
    finally:
        if fh is not None:
            fh.close()
        elif fd >= 0:
            os.close(fd)


def _sha256_file(path: Path) -> str:
    digest, _ = _hash_regular_file(path)
    return digest


def _manifest_sha256(entries: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for e in sorted(entries, key=lambda x: x["relpath"]):
        h.update(f"{e['relpath']}\t{e['size']}\t{e['sha256']}\n".encode())
    return h.hexdigest()


def _validate_data_class(data_class: str) -> str:
    if not isinstance(data_class, str) or data_class not in _CLASS_RANK:
        allowed = ", ".join(_CLASS_RANK)
        raise ValueError(
            f"invalid data_class {data_class!r}; expected one of {allowed}"
        )
    return data_class


def _collect_regular_files(root: Path, kind: str) -> list[tuple[Path, str]]:
    """返回 (绝对路径, 相对根路径) 的常规文件列表；拒绝特殊文件与符号链接。"""
    try:
        root_stat = os.lstat(root)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"cannot inspect dataset path {root}: {exc}") from exc
    if kind == "file":
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISREG(root_stat.st_mode):
            raise ValueError(f"dataset path is not a regular file: {root}")
        return [(root, root.name)]
    if kind != "dir":
        raise ValueError(f"unsupported dataset kind: {kind!r}")
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError(f"dataset path is not a directory: {root}")
    files: list[tuple[Path, str]] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError(f"cannot scan dataset path {current}: {exc}") from exc
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"cannot inspect dataset entry {entry.path}: {exc}") from exc
            mode = st.st_mode
            path = Path(entry.path)
            if stat.S_ISLNK(mode):
                raise ValueError(
                    f"symbolic link is not allowed in dataset directory: {entry.path}"
                )
            if stat.S_ISDIR(mode):
                stack.append(path)
            elif stat.S_ISREG(mode):
                files.append((path, str(path.relative_to(root))))
            else:
                raise ValueError(
                    f"special file is not allowed in dataset directory: {entry.path}"
                )
    files.sort(key=lambda item: item[1])
    return files


def _dataset_fingerprint(root: Path, kind: str) -> _DatasetFingerprint:
    """无符号链接跟随的 lstat 结构指纹，覆盖文件或目录树内全部目录与常规文件。"""
    root_stat = os.lstat(root)
    if kind == "file":
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISREG(root_stat.st_mode):
            raise ValueError(f"dataset path is not a regular file: {root}")
        return (
            (
                ".",
                int(root_stat.st_dev),
                int(root_stat.st_ino),
                int(root_stat.st_mtime_ns),
                int(root_stat.st_ctime_ns),
                int(root_stat.st_size),
            ),
        )
    if kind != "dir":
        raise ValueError(f"unsupported dataset kind: {kind!r}")
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError(f"dataset path is not a directory: {root}")
    items: list[tuple[str, int, int, int, int, int]] = [
        (
            ".",
            int(root_stat.st_dev),
            int(root_stat.st_ino),
            int(root_stat.st_mtime_ns),
            int(root_stat.st_ctime_ns),
            int(root_stat.st_size),
        )
    ]
    stack = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as iterator:
            entries = list(iterator)
        for entry in entries:
            st = entry.stat(follow_symlinks=False)
            mode = st.st_mode
            path = Path(entry.path)
            if stat.S_ISLNK(mode):
                raise ValueError(
                    f"symbolic link is not allowed in dataset directory: {entry.path}"
                )
            rel = str(path.relative_to(root))
            if stat.S_ISDIR(mode):
                stack.append(path)
                items.append(
                    (
                        f"d:{rel}",
                        int(st.st_dev),
                        int(st.st_ino),
                        int(st.st_mtime_ns),
                        int(st.st_ctime_ns),
                        int(st.st_size),
                    )
                )
            elif stat.S_ISREG(mode):
                items.append(
                    (
                        f"f:{rel}",
                        int(st.st_dev),
                        int(st.st_ino),
                        int(st.st_mtime_ns),
                        int(st.st_ctime_ns),
                        int(st.st_size),
                    )
                )
            else:
                raise ValueError(
                    f"special file is not allowed in dataset directory: {entry.path}"
                )
    items.sort(key=lambda item: item[0])
    return tuple(items)


def _fingerprint_is_settled(fp: _DatasetFingerprint, now_ns: int) -> bool:
    """检查指纹内所有条目均早于粗粒度时钟抖动窗口，排除同滴答等长原地篡改。"""
    return all(
        now_ns - max(mtime_ns, ctime_ns) >= _RACY_STAT_WINDOW_NS
        for _, _, _, mtime_ns, ctime_ns, _ in fp
    )


def _fingerprint_regular_stats(fp: _DatasetFingerprint, kind: str) -> tuple[int, int]:
    """返回指纹内常规文件的 ``(文件数, 总字节数)``。"""
    if kind == "file":
        return (1, fp[0][5]) if fp else (0, 0)
    count = 0
    total = 0
    for tag, _, _, _, _, size in fp:
        if tag.startswith("f:"):
            count += 1
            total += size
    return count, total


def _hash_dataset(
    root: Path, kind: str
) -> tuple[list[dict[str, Any]], str, int]:
    files = _collect_regular_files(root, kind)
    if not files:
        raise ValueError(f"dataset path has no files: {root}")
    entries: list[dict[str, Any]] = []
    for path, rel in files:
        digest, st = _hash_regular_file(path)
        entries.append(
            {
                "relpath": rel,
                "size": int(st.st_size),
                "sha256": digest,
                "type": "regular",
                "device": int(st.st_dev),
                "inode": int(st.st_ino),
                "mtime_ns": int(st.st_mtime_ns),
            }
        )
    manifest = _manifest_sha256(entries)
    total = sum(int(e["size"]) for e in entries)
    return entries, manifest, total


@dataclass(frozen=True)
class Dataset:
    dataset_id: str
    kind: str  # "file" | "dir"
    source_path: str
    resolved_path: str
    entries: list[dict[str, Any]] = field(default_factory=list)
    manifest_sha256: str = ""
    total_size: int = 0
    mtime: str = ""
    device: int = 0
    inode: int = 0
    data_class: str = "D3"
    registered_by: str = ""
    registered_at: str = ""
    status: str = "registered"  # registered | missing | changed

    @property
    def mount_guest(self) -> str:
        """沙箱内挂载点（容器后端）：目录挂到 /input/<id>，单文件挂到 /input/<id>/<name>。"""
        base = f"/input/{self.dataset_id}"
        return base if self.kind == "dir" else f"{base}/{Path(self.resolved_path).name}"


class DatasetRegistry:
    """数据集登记表（存 GOM 库，与 GOM 同库便于只读工具读取）。"""

    def __init__(self, db_path: Path | str) -> None:
        from bacmap.store.genome_object_service import ensure_gom_schema

        self.db_path = Path(db_path)
        ensure_gom_schema(db_path)  # 与 GOM 共用 gom.sqlite 的按文件迁移清单
        self._conn = connect_sqlite(
            self.db_path,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            isolation_level=None,
            row_factory=True,
        )
        # 只读结构探针：表缺失/损坏必须在打开时 fail-closed，绝不在迁移外重建空表。
        try:
            self._conn.execute("SELECT 1 FROM datasets LIMIT 0").fetchone()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> DatasetRegistry:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def _precheck_candidates(
        self,
        *,
        manifest: str,
        kind: str,
        resolved: Path,
        total: int,
        src_fp_after: _DatasetFingerprint,
    ) -> tuple[dict[str, _DatasetFingerprint], dict[str, _DatasetFingerprint]]:
        """先在无锁状态下哈希校验既有候选，避免持 BEGIN IMMEDIATE 锁期间做重 I/O。"""
        pre_candidates = self._conn.execute(
            "SELECT * FROM datasets WHERE manifest_sha256 = ? AND kind = ?"
            " ORDER BY registered_at ASC, dataset_id ASC",
            (manifest, kind),
        ).fetchall()
        verified_ids: dict[str, _DatasetFingerprint] = {}
        invalid_ids: dict[str, _DatasetFingerprint] = {}
        for row in pre_candidates:
            ds_cand = self._row(row)
            cand_path = Path(ds_cand.resolved_path)
            # 幂等重登记同一路径：已刚刚完成全量哈希，无需再二次重读重算。
            if cand_path == resolved and ds_cand.total_size == total:
                verified_ids[ds_cand.dataset_id] = src_fp_after
                break
            try:
                fp_before = _dataset_fingerprint(cand_path, ds_cand.kind)
            except (OSError, ValueError):
                continue
            file_count, fp_total = _fingerprint_regular_stats(fp_before, ds_cand.kind)
            if file_count == 0 or fp_total != ds_cand.total_size:
                if _fingerprint_is_settled(fp_before, time.time_ns()):
                    invalid_ids[ds_cand.dataset_id] = fp_before
                continue
            is_valid = self._candidate_valid(row)
            try:
                fp_after = _dataset_fingerprint(cand_path, ds_cand.kind)
            except (OSError, ValueError):
                continue
            if fp_before == fp_after and _fingerprint_is_settled(
                fp_after, time.time_ns()
            ):
                if is_valid:
                    verified_ids[ds_cand.dataset_id] = fp_after
                    break
                invalid_ids[ds_cand.dataset_id] = fp_after
        return verified_ids, invalid_ids

    # ------------------------------------------------------------------ 登记
    def register(
        self, source_path: str | Path, *, registered_by: str, data_class: str = "D3"
    ) -> Dataset:
        """登记一份本地数据（零拷贝）：算逐文件 SHA256 + 清单哈希后入库。"""
        data_class = _validate_data_class(data_class)
        src = Path(source_path).expanduser()
        if not src.exists():
            raise FileNotFoundError(f"dataset path not found: {src}")
        resolved = src.resolve()
        try:
            root_stat = resolved.stat()
        except OSError as exc:
            raise FileNotFoundError(f"dataset path not found: {src}") from exc
        if stat.S_ISDIR(root_stat.st_mode):
            kind = "dir"
        elif stat.S_ISREG(root_stat.st_mode):
            kind = "file"
        else:
            raise ValueError(
                f"dataset path must be a regular file or directory: {resolved}"
            )
        src_fp_before = _dataset_fingerprint(resolved, kind)
        entries, manifest, total = _hash_dataset(resolved, kind)
        src_fp_after = _dataset_fingerprint(resolved, kind)
        if src_fp_before != src_fp_after:
            raise ValueError(f"dataset changed during hashing: {resolved}")
        verified_ids, invalid_ids = self._precheck_candidates(
            manifest=manifest,
            kind=kind,
            resolved=resolved,
            total=total,
            src_fp_after=src_fp_after,
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            result = self._register_locked(
                src=src,
                resolved=resolved,
                kind=kind,
                entries=entries,
                manifest=manifest,
                total=total,
                registered_by=registered_by,
                data_class=data_class,
                verified_ids=verified_ids,
                invalid_ids=invalid_ids,
                src_fp=src_fp_after,
            )
            self._conn.execute("COMMIT")
            return result
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _candidate_valid(self, row: sqlite3.Row) -> bool:
        ds = self._row(row)
        cand_path = Path(ds.resolved_path)
        try:
            fp = _dataset_fingerprint(cand_path, ds.kind)
            file_count, fp_total = _fingerprint_regular_stats(fp, ds.kind)
            if file_count == 0 or fp_total != ds.total_size:
                return False
            _, manifest, total = _hash_dataset(cand_path, ds.kind)
        except (OSError, ValueError):
            return False
        return manifest == ds.manifest_sha256 and total == ds.total_size

    @staticmethod
    def _verify_root_for_insert(
        resolved: Path,
        kind: str,
        src_fp: _DatasetFingerprint | None,
    ) -> os.stat_result:
        try:
            current_fp = _dataset_fingerprint(resolved, kind)
            st = os.lstat(resolved)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError(
                f"dataset path changed during registration: {resolved}: {exc}"
            ) from exc
        if src_fp is not None and current_fp != src_fp:
            raise ValueError(f"dataset changed during registration: {resolved}")
        if (
            stat.S_ISLNK(st.st_mode)
            or (kind == "dir" and not stat.S_ISDIR(st.st_mode))
            or (kind == "file" and not stat.S_ISREG(st.st_mode))
        ):
            raise ValueError(
                f"dataset path changed type during registration: {resolved}"
            )
        return st

    def _register_locked(
        self,
        *,
        src: Path,
        resolved: Path,
        kind: str,
        entries: list[dict[str, Any]],
        manifest: str,
        total: int,
        registered_by: str,
        data_class: str,
        verified_ids: dict[str, _DatasetFingerprint] | None = None,
        invalid_ids: dict[str, _DatasetFingerprint] | None = None,
        src_fp: _DatasetFingerprint | None = None,
    ) -> Dataset:
        candidates = self._conn.execute(
            "SELECT * FROM datasets WHERE manifest_sha256 = ? AND kind = ?"
            " ORDER BY registered_at ASC, dataset_id ASC",
            (manifest, kind),
        ).fetchall()
        for row in candidates:
            cand_id = str(row["dataset_id"])
            cand_path = Path(str(row["resolved_path"]))
            fp = verified_ids.get(cand_id) if verified_ids else None
            valid = False
            if fp is not None:
                try:
                    valid = _dataset_fingerprint(cand_path, kind) == fp
                except (OSError, ValueError):
                    valid = False
            if not valid:
                invalid_fp = invalid_ids.get(cand_id) if invalid_ids else None
                if invalid_fp is not None:
                    try:
                        if _dataset_fingerprint(cand_path, kind) == invalid_fp:
                            continue
                    except (OSError, ValueError):
                        continue
                valid = self._candidate_valid(row)
            if not valid:
                continue
            found = self._row(row)
            # 内容去重不能降低数据级别（ADR-16）：未知旧值按最高级别保守处理。
            old_rank = _CLASS_RANK.get(found.data_class, len(_CLASS_RANK))
            if _CLASS_RANK[data_class] > old_rank:
                self._conn.execute(
                    "UPDATE datasets SET data_class = ? WHERE dataset_id = ?",
                    (data_class, found.dataset_id),
                )
            if found.status != "registered":
                self._conn.execute(
                    "UPDATE datasets SET status = 'registered' WHERE dataset_id = ?",
                    (found.dataset_id,),
                )
            updated = self.get(found.dataset_id)
            if updated is None:  # pragma: no cover — 事务内刚更新即读不回
                raise RuntimeError(
                    f"dataset {found.dataset_id} vanished after update"
                )
            return updated

        st = self._verify_root_for_insert(resolved, kind, src_fp)
        base_id = f"ds-{kind}-{manifest[:16]}"
        dataset_id = base_id
        if self.get(dataset_id) is not None:
            path_hash = hashlib.sha256(str(resolved).encode()).hexdigest()[:8]
            dataset_id = f"{base_id}-{path_hash}"
            suffix = 2
            while self.get(dataset_id) is not None:
                dataset_id = f"{base_id}-{path_hash}-{suffix}"
                suffix += 1
        self._conn.execute(
            """INSERT INTO datasets
               (dataset_id, kind, source_path, resolved_path, entries_json, manifest_sha256,
                total_size, mtime, device, inode, data_class, registered_by, registered_at, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                dataset_id,
                kind,
                str(src),
                str(resolved),
                json.dumps(entries, ensure_ascii=False),
                manifest,
                total,
                datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                int(st.st_dev),
                int(st.st_ino),
                data_class,
                registered_by,
                datetime.now(UTC).isoformat(),
                "registered",
            ),
        )
        inserted = self.get(dataset_id)
        if inserted is None:  # pragma: no cover — 刚插入即读不回，库损坏
            raise RuntimeError(f"dataset {dataset_id} vanished after insert")
        return inserted

    # ------------------------------------------------------------------ 读取
    def get(self, dataset_id: str) -> Dataset | None:
        row = self._conn.execute(
            "SELECT * FROM datasets WHERE dataset_id = ?", (dataset_id,)
        ).fetchone()
        return self._row(row) if row else None

    def list_all(self) -> list[Dataset]:
        rows = self._conn.execute(
            "SELECT * FROM datasets ORDER BY registered_at DESC"
        ).fetchall()
        return [self._row(r) for r in rows]

    @staticmethod
    def _check_dataset(ds: Dataset) -> tuple[bool, str]:
        root = Path(ds.resolved_path)
        try:
            _, manifest, total = _hash_dataset(root, ds.kind)
        except FileNotFoundError:
            return False, "missing"
        except (OSError, ValueError):
            return False, "changed"
        ok = manifest == ds.manifest_sha256 and total == ds.total_size
        return ok, ("registered" if ok else "changed")

    def check(self, dataset_id: str) -> tuple[bool, str]:
        """只读重算清单并比对（不改写数据库），返回 ``(ok, status)``。"""
        ds = self.get(dataset_id)
        if ds is None:
            return False, "missing"
        return self._check_dataset(ds)

    def verify(self, dataset_id: str) -> bool:
        """重算清单并比对；路径缺失/内容变化时更新 status，返回是否与登记一致。"""
        ds = self.get(dataset_id)
        if ds is None:
            return False
        ok, status = self._check_dataset(ds)
        if ds.status != status:
            self._set_status(dataset_id, status)
        return ok

    def _set_status(self, dataset_id: str, status: str) -> None:
        self._conn.execute(
            "UPDATE datasets SET status = ? WHERE dataset_id = ?", (status, dataset_id)
        )

    def mount_map(self, dataset_id: str) -> dict[str, str]:
        """宿主路径 → 容器内挂载点（供 SandboxSpec.readonly_mounts）。

        挂载前强制 verify：内容变化/缺失/符号链接替换一律拒绝启动。
        """
        ds = self.get(dataset_id)
        if ds is None:
            raise KeyError(f"unknown dataset: {dataset_id}")
        ok, status = self._check_dataset(ds)
        if ds.status != status:
            self._set_status(dataset_id, status)
        if not ok or status != "registered":
            raise ValueError(
                f"dataset {dataset_id} is {status}; refusing to mount unverified data"
            )
        return {ds.resolved_path: ds.mount_guest}

    def _row(self, row: sqlite3.Row) -> Dataset:
        return Dataset(
            dataset_id=row["dataset_id"],
            kind=row["kind"],
            source_path=row["source_path"],
            resolved_path=row["resolved_path"],
            entries=json.loads(row["entries_json"]),
            manifest_sha256=row["manifest_sha256"],
            total_size=int(row["total_size"]),
            mtime=row["mtime"],
            device=int(row["device"]),
            inode=int(row["inode"]),
            data_class=row["data_class"],
            registered_by=row["registered_by"],
            registered_at=row["registered_at"],
            status=row["status"],
        )
