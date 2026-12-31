"""数据目录辅助（v1.10.x）：samples.tsv → library/isolate/specimen/owner 解析。

结果索引（``gom.sqlite::strain_genotype_index``）只存分析结果；身份层级与归属
在 ``data/bacmap.sqlite``。本模块把两侧的只读映射集中在一处，避免 Web/任务层
各写一套路径解析（ADR-02：store 不依赖 interfaces/workflow）。

单一解析规则：
- samples.tsv 按文件快照构建一次索引（library → isolate/specimen），所有读取
  API 共享同一快照与重复检测；重复 library ID、TSV 与 isolates 的 specimen
  冲突一律 fail-closed（抛 :class:`IdentityConflictError`，它是 ``ValueError``）。
- 归属只读 data DB（specimen.owner > isolate.owner），不把结果索引当作独立
  归属来源；结果索引只是可重建投影。
- 未登记 library 与完全无上层链接的遗留行一致地回退 ``isolate=library_id``。
"""

from __future__ import annotations

import csv
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


class IdentityConflictError(ValueError):
    """身份快照损坏或 TSV/DB 链接互相冲突（读取/认领必须 fail-closed）。"""


def samples_tsv(home: Path | str) -> Path:
    return Path(home) / "workflows" / "bacmap" / "config" / "samples.tsv"


def _read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return [
            {str(k): str(v or "") for k, v in row.items() if k is not None}
            for row in csv.DictReader(fh, delimiter="\t")
        ]


@dataclass(frozen=True)
class _CatalogSnapshot:
    rows: tuple[dict[str, str], ...]
    links: dict[str, tuple[str, str]]
    duplicates: frozenset[str]
    specimen_indices: dict[str, tuple[int, ...]]
    isolate_specimens: dict[str, tuple[str, ...]]


_EMPTY_SNAPSHOT = _CatalogSnapshot(
    rows=(),
    links={},
    duplicates=frozenset(),
    specimen_indices={},
    isolate_specimens={},
)


@lru_cache(maxsize=8)
def _snapshot_cached(
    path_s: str,
    mtime_ns: int,
    ctime_ns: int,
    size: int,
    device: int,
    inode: int,
) -> _CatalogSnapshot:
    """按文件身份（mtime/ctime/size/inode/device）缓存 samples.tsv 只读快照。

    内容变更后即便 mtime/size 被保留，ctime_ns 或 inode 也会变化，避免命中
    陈旧身份快照；调用方只拿到复制后的 dict，不能污染缓存对象。
    """
    del mtime_ns, ctime_ns, size, device, inode  # key 仅用于 lru_cache 失效
    try:
        rows = _read_rows(Path(path_s))
    except (UnicodeError, csv.Error):
        return _EMPTY_SNAPSHOT
    counts: dict[str, int] = {}
    for row in rows:
        sample = row.get("sample", "")
        if sample:
            counts[sample] = counts.get(sample, 0) + 1
    duplicates = frozenset(sample for sample, n in counts.items() if n > 1)
    links: dict[str, tuple[str, str]] = {}
    specimen_indices: dict[str, list[int]] = {}
    isolate_specimens: dict[str, set[str]] = {}
    for index, row in enumerate(rows):
        sample = row.get("sample", "")
        isolate, specimen = _identity_from_row(row)
        if sample and sample not in duplicates:
            links[sample] = (isolate, specimen)
        if specimen:
            specimen_indices.setdefault(specimen, []).append(index)
        if isolate and specimen:
            isolate_specimens.setdefault(isolate, set()).add(specimen)
    return _CatalogSnapshot(
        rows=tuple(rows),
        links=links,
        duplicates=duplicates,
        specimen_indices={
            specimen: tuple(indices)
            for specimen, indices in specimen_indices.items()
        },
        isolate_specimens={
            isolate: tuple(sorted(specimens))
            for isolate, specimens in isolate_specimens.items()
        },
    )


def _snapshot(home: Path | str) -> _CatalogSnapshot:
    path = samples_tsv(home)
    try:
        stat = path.stat()
    except OSError:
        return _EMPTY_SNAPSHOT
    try:
        return _snapshot_cached(
            str(path),
            stat.st_mtime_ns,
            stat.st_ctime_ns,
            stat.st_size,
            int(stat.st_dev),
            int(stat.st_ino),
        )
    except OSError:
        return _EMPTY_SNAPSHOT


def _require_unique(snapshot: _CatalogSnapshot) -> None:
    if snapshot.duplicates:
        ids = ", ".join(sorted(snapshot.duplicates)[:5])
        raise IdentityConflictError(
            f"samples.tsv contains duplicate library id(s): {ids}"
        )


def list_libraries(home: Path | str) -> list[dict[str, str]]:
    """读取 samples.tsv（列名→值，返回可安全修改的副本）；缺失/损坏返回 []。"""
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    return [dict(row) for row in snapshot.rows]


def _identity_from_row(row: dict[str, str]) -> tuple[str, str]:
    """单行 samples.tsv → (isolate_id, specimen_id)。

    仅当 isolate 与 specimen 都为空（完全无上层链接的遗留行）时才回退
    isolate=library_id；mNGS 等 specimen-only 行保持 isolate_id=""，不得伪造。
    """
    sample = str(row.get("sample") or "")
    isolate = str(row.get("isolate") or "")
    specimen = str(row.get("specimen") or "")
    if not isolate and not specimen:
        isolate = sample
    return isolate, specimen


def cached_libraries(home: Path | str) -> list[dict[str, str]]:
    """samples.tsv 的只读快照副本（按文件身份失效），供页面列表复用。"""
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    return [dict(row) for row in snapshot.rows]


def libraries_for_specimen(home: Path | str, specimen_id: str) -> list[dict[str, str]]:
    """某个 specimen 下的测序数据行（快照索引 O(1) 查找，按 sample 排序）。"""
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    indices = snapshot.specimen_indices.get(specimen_id, ())
    rows = [dict(snapshot.rows[index]) for index in indices]
    rows.sort(key=lambda item: str(item.get("sample") or ""))
    return rows


def library_exists(home: Path | str, library_id: str) -> bool:
    """samples.tsv 是否登记了该测序数据（不触发数据迁移/写入）。"""
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    return bool(library_id) and library_id in snapshot.links


def library_links(home: Path | str, library_id: str) -> dict[str, str]:
    """samples.tsv 的 library → {specimen_id, isolate_id}。

    与 :func:`library_identities` 共用同一快照规则：已登记行按 isolate/specimen
    列解析（mNGS 行可无 isolate；完全无链接的遗留行回退 isolate=library_id）；
    未登记/空 ID 同样回退 isolate=library_id（空 ID 保持空）。
    """
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    if not library_id:
        return {"specimen_id": "", "isolate_id": ""}
    return _links_for_snapshot(snapshot, library_id)


def _links_for_snapshot(
    snapshot: _CatalogSnapshot, library_id: str
) -> dict[str, str]:
    isolate, specimen = snapshot.links.get(library_id, (library_id, ""))
    return {"specimen_id": specimen, "isolate_id": isolate}


def _chunks(values: list[str], size: int = 500) -> Iterator[list[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _default_identity(sample_id: str) -> dict[str, str]:
    return {"isolate_id": sample_id, "specimen_id": "", "owner_user_id": ""}


def _load_isolate_rows(
    conn: sqlite3.Connection, isolate_ids: list[str]
) -> dict[str, tuple[str, str]]:
    rows_out: dict[str, tuple[str, str]] = {}
    for chunk in _chunks(isolate_ids):
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT isolate_id, specimen_id, owner_user_id FROM isolates"  # noqa: S608 — IN 占位符数量由列表长度决定，值全部参数化
            f" WHERE isolate_id IN ({marks})",
            tuple(chunk),
        ).fetchall()
        for row in rows:
            rows_out[str(row[0])] = (
                str(row[1] or ""),
                str(row[2] or ""),
            )
    return rows_out


def _load_owner_column(
    conn: sqlite3.Connection,
    table: str,
    key_column: str,
    values: list[str],
) -> dict[str, str]:
    owners: dict[str, str] = {}
    for chunk in _chunks(values):
        marks = ",".join("?" for _ in chunk)
        # table/key_column 仅来自本模块内部常量；IN 占位符数量由列表长度决定。
        rows = conn.execute(
            f"SELECT {key_column}, owner_user_id FROM {table}"  # noqa: S608
            f" WHERE {key_column} IN ({marks})",
            tuple(chunk),
        ).fetchall()
        for row in rows:
            owner = str(row[1] or "")
            if owner:
                owners[str(row[0])] = owner
    return owners


@contextmanager
def _ro_snapshot(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a read-only SQLite connection pinned to a single MVCC read snapshot."""
    from bacmap.store._sqlite import connect_sqlite

    conn = connect_sqlite(
        db_path,
        timeout=10.0,
        wal=False,
        foreign_keys=False,
        row_factory=True,
        read_only=True,
    )
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def _apply_data_owners(
    result: dict[str, dict[str, str]],
    isolate_ids: set[str],
    data_db: Path,
) -> None:
    with _ro_snapshot(data_db) as conn:
        isolate_rows = _load_isolate_rows(conn, sorted(isolate_ids))
        specimen_ids = {
            info["specimen_id"] for info in result.values() if info["specimen_id"]
        }
        for info in result.values():
            isolate_row = isolate_rows.get(info["isolate_id"])
            if isolate_row is None:
                continue
            isolate_specimen, isolate_owner = isolate_row
            if (
                info["specimen_id"]
                and isolate_specimen
                and info["specimen_id"] != isolate_specimen
            ):
                raise IdentityConflictError(
                    f"conflicting specimen link for isolate {info['isolate_id']!r}: "
                    f"samples.tsv={info['specimen_id']!r}, "
                    f"isolates={isolate_specimen!r}"
                )
            if not info["specimen_id"]:
                info["specimen_id"] = isolate_specimen
            if isolate_owner:
                info["owner_user_id"] = isolate_owner
            if info["specimen_id"]:
                specimen_ids.add(info["specimen_id"])
        specimen_owners = _load_owner_column(
            conn, "specimens", "specimen_id", sorted(specimen_ids)
        )
        for info in result.values():
            spec_owner = specimen_owners.get(info["specimen_id"], "")
            if spec_owner:
                info["owner_user_id"] = spec_owner


def library_identities(
    home: Path | str, sample_ids: list[str] | tuple[str, ...]
) -> dict[str, dict[str, str]]:
    """批量版 :func:`library_identity`：每个 sqlite 文件至多打开一次。

    归属优先级：specimen.owner_user_id > isolate.owner_user_id；只以
    data/bacmap.sqlite 为归属真源，不回退读取结果索引（索引是派生投影）。
    旧库/未登记样本只有空值，调用方按"无主"处理（普通用户不可见）。
    sqlite 读取错误/身份冲突直接向上抛出，不静默伪装成"无主"。
    """
    ids = list(dict.fromkeys(str(s) for s in sample_ids if s))
    if not ids:
        return {}
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    result: dict[str, dict[str, str]] = {}
    isolate_ids: set[str] = set()
    for sample_id in ids:
        links = _links_for_snapshot(snapshot, sample_id)
        isolate_id = links["isolate_id"]
        specimen_id = links["specimen_id"]
        if isolate_id:
            tsv_specimen = _isolate_tsv_specimen(snapshot, isolate_id)
            if specimen_id and tsv_specimen and specimen_id != tsv_specimen:
                raise IdentityConflictError(
                    f"conflicting specimen link for isolate {isolate_id!r}: "
                    f"library={specimen_id!r}, samples.tsv={tsv_specimen!r}"
                )
            if not specimen_id and tsv_specimen:
                specimen_id = tsv_specimen
            isolate_ids.add(isolate_id)
        result[sample_id] = {
            "isolate_id": isolate_id,
            "specimen_id": specimen_id,
            "owner_user_id": "",
        }

    data_db = Path(home) / "data" / "bacmap.sqlite"
    if data_db.is_file():
        _apply_data_owners(result, isolate_ids, data_db)
    return result


def library_identity(home: Path | str, sample_id: str) -> dict[str, str]:
    """单条 library 的身份/归属：{isolate_id, specimen_id, owner_user_id}。

    归属优先级：specimen.owner_user_id > isolate.owner_user_id。
    旧库/未登记样本只有空值，调用方按"无主"处理（普通用户不可见）。
    """
    if not sample_id:
        return _default_identity(sample_id)
    return library_identities(home, [sample_id]).get(
        sample_id, _default_identity(sample_id)
    )


def sample_owner(home: Path | str, sample_id: str) -> str:
    return library_identity(home, sample_id)["owner_user_id"]


def sample_owners(
    home: Path | str, sample_ids: list[str] | tuple[str, ...]
) -> dict[str, str]:
    """批量查询样本归属（单次连接/查询，供列表页逐行授权复用）。"""
    return {
        sample_id: info["owner_user_id"]
        for sample_id, info in library_identities(home, sample_ids).items()
    }


def _isolate_tsv_specimen(snapshot: _CatalogSnapshot, isolate_id: str) -> str:
    specimens = snapshot.isolate_specimens.get(isolate_id, ())
    if len(specimens) > 1:
        raise IdentityConflictError(
            f"isolate {isolate_id!r} is linked to multiple specimens in "
            f"samples.tsv: {', '.join(specimens)}"
        )
    return specimens[0] if specimens else ""


def isolate_tsv_specimen(home: Path | str, isolate_id: str) -> str:
    """samples.tsv 中某菌株映射到的唯一样本 ID；冲突时抛 IdentityConflictError。"""
    if not isolate_id:
        return ""
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    return _isolate_tsv_specimen(snapshot, isolate_id)


def specimen_tsv_isolates(home: Path | str, specimen_id: str) -> tuple[str, ...]:
    """samples.tsv 中映射到某样本的全部非空 isolate_id（去重排序）。"""
    if not specimen_id:
        return ()
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    isolates = {
        _identity_from_row(snapshot.rows[idx])[0]
        for idx in snapshot.specimen_indices.get(specimen_id, ())
    }
    return tuple(sorted(iso for iso in isolates if iso))


def owner_for_isolate(home: Path | str, isolate_id: str) -> str:
    """菌株有效归属（specimen.owner > isolate.owner），与 catalog 同一规则。"""
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    tsv_specimen = _isolate_tsv_specimen(snapshot, isolate_id)
    db = Path(home) / "data" / "bacmap.sqlite"
    if not db.is_file():
        return ""
    with _ro_snapshot(db) as conn:
        row = conn.execute(
            "SELECT owner_user_id, specimen_id FROM isolates WHERE isolate_id = ?",
            (isolate_id,),
        ).fetchone()
        db_specimen = str(row["specimen_id"] or "") if row is not None else ""
        if tsv_specimen and db_specimen and tsv_specimen != db_specimen:
            raise IdentityConflictError(
                f"conflicting specimen link for isolate {isolate_id!r}: "
                f"samples.tsv={tsv_specimen!r}, isolates={db_specimen!r}"
            )
        effective_specimen = tsv_specimen or db_specimen
        specimen_owner = ""
        if effective_specimen:
            specimen = conn.execute(
                "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
                (effective_specimen,),
            ).fetchone()
            if specimen is not None:
                specimen_owner = str(specimen["owner_user_id"] or "")
        isolate_owner = (
            str(row["owner_user_id"] or "") if row is not None else ""
        )
    return specimen_owner or isolate_owner or ""


def identity_index(home: Path | str) -> dict[str, dict[str, str]]:
    """samples.tsv 的 library → 身份映射（一次性，供列表补列）。"""
    snapshot = _snapshot(home)
    _require_unique(snapshot)
    out: dict[str, dict[str, str]] = {}
    for row in snapshot.rows:
        sample = str(row.get("sample") or "")
        if not sample:
            continue
        isolate_id, specimen_id = _identity_from_row(row)
        out[sample] = {
            "isolate_id": isolate_id,
            "specimen_id": specimen_id,
            "species": str(row.get("species") or ""),
        }
    return out
