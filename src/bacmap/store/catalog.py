"""数据目录辅助（v1.10.x）：samples.tsv → library/isolate/specimen/owner 解析。

结果索引（``gom.sqlite::strain_genotype_index``）只存分析结果；身份层级与归属
在 ``data/bacmap.sqlite``。本模块把两侧的只读映射集中在一处，避免 Web/任务层
各写一套路径解析（ADR-02：store 不依赖 interfaces/workflow）。
"""

from __future__ import annotations

import csv
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from functools import lru_cache
from pathlib import Path


def samples_tsv(home: Path | str) -> Path:
    return Path(home) / "workflows" / "bacmap" / "config" / "samples.tsv"


def list_libraries(home: Path | str) -> list[dict[str, str]]:
    """读取 samples.tsv（列名→值）；缺失/损坏返回 []。"""
    path = samples_tsv(home)
    if not path.is_file():
        return []
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            return [
                {str(k): str(v or "") for k, v in row.items()}
                for row in csv.DictReader(fh, delimiter="\t")
            ]
    except (OSError, csv.Error):
        return []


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


@lru_cache(maxsize=4)
def _identity_map(path_s: str, mtime_ns: int, size: int) -> dict[str, tuple[str, str]]:
    """samples.tsv 的 sample → (isolate, specimen) 快照。

    以 mtime/size 作 key：登记后文件变化自动失效；ingest 逐样本调用时不再
    每次重读整张 10 万行 TSV（否则整体退化为 O(N²)）。
    """
    out: dict[str, tuple[str, str]] = {}
    try:
        with Path(path_s).open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                sample = str(row.get("sample") or "")
                if sample:
                    out[sample] = _identity_from_row(
                        {str(k): str(v or "") for k, v in row.items()}
                    )
    except (OSError, csv.Error):
        return {}
    return out


def _cached_identity(home: Path | str) -> dict[str, tuple[str, str]]:
    path = samples_tsv(home)
    try:
        stat = path.stat()
    except OSError:
        return {}
    return _identity_map(str(path), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=4)
def _libraries_cached(
    path_s: str, mtime_ns: int, size: int
) -> tuple[dict[str, str], ...]:
    try:
        with Path(path_s).open(encoding="utf-8", newline="") as fh:
            return tuple(
                {str(k): str(v or "") for k, v in row.items()}
                for row in csv.DictReader(fh, delimiter="\t")
            )
    except (OSError, csv.Error):
        return ()


def cached_libraries(home: Path | str) -> list[dict[str, str]]:
    """samples.tsv 的只读快照（按 mtime/size 失效），供页面列表复用。"""
    path = samples_tsv(home)
    try:
        stat = path.stat()
    except OSError:
        return []
    return list(_libraries_cached(str(path), stat.st_mtime_ns, stat.st_size))


def library_exists(home: Path | str, library_id: str) -> bool:
    """samples.tsv 是否登记了该测序数据（不触发数据迁移/写入）。"""
    return any(row.get("sample") == library_id for row in cached_libraries(home))


def library_links(home: Path | str, library_id: str) -> dict[str, str]:
    """samples.tsv 的 library → {specimen_id, isolate_id}。

    mNGS 行可以没有 isolate（只挂 specimen）；完全没有上层链接的遗留行
    回退 isolate=library_id，保持旧行为。
    """
    for row in cached_libraries(home):
        if row.get("sample") != library_id:
            continue
        isolate, specimen = _identity_from_row(row)
        return {"specimen_id": specimen, "isolate_id": isolate}
    return {"specimen_id": "", "isolate_id": ""}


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


def _apply_data_owners(
    result: dict[str, dict[str, str]],
    isolate_ids: set[str],
    data_db: Path,
) -> None:
    with closing(
        sqlite3.connect(f"file:{data_db}?mode=ro", uri=True, timeout=10)
    ) as conn:
        isolate_rows = _load_isolate_rows(conn, sorted(isolate_ids))
        specimen_ids = {
            info["specimen_id"] for info in result.values() if info["specimen_id"]
        }
        for info in result.values():
            isolate_row = isolate_rows.get(info["isolate_id"])
            if isolate_row is None:
                continue
            isolate_specimen, isolate_owner = isolate_row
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

    归属优先级：specimen.owner_user_id > isolate.owner_user_id > 结果索引归属。
    旧库/未登记样本只有空值，调用方按"无主"处理（普通用户不可见）。
    sqlite 读取错误直接向上抛出，不静默伪装成"无主"。
    """
    ids = list(dict.fromkeys(str(s) for s in sample_ids if s))
    if not ids:
        return {}
    identity_map = _cached_identity(home)
    result: dict[str, dict[str, str]] = {}
    isolate_ids: set[str] = set()
    for sample_id in ids:
        isolate_id, specimen_id = identity_map.get(sample_id, (sample_id, ""))
        result[sample_id] = {
            "isolate_id": isolate_id,
            "specimen_id": specimen_id,
            "owner_user_id": "",
        }
        if isolate_id:
            isolate_ids.add(isolate_id)

    data_db = Path(home) / "data" / "bacmap.sqlite"
    if data_db.is_file():
        _apply_data_owners(result, isolate_ids, data_db)

    missing_owner = [
        sample_id for sample_id, info in result.items() if not info["owner_user_id"]
    ]
    gom_db = Path(home) / "gom.sqlite"
    if missing_owner and gom_db.is_file():
        with closing(
            sqlite3.connect(f"file:{gom_db}?mode=ro", uri=True, timeout=10)
        ) as conn:
            index_owners = _load_owner_column(
                conn, "strain_genotype_index", "strain_id", missing_owner
            )
        for sample_id, owner in index_owners.items():
            if sample_id in result:
                result[sample_id]["owner_user_id"] = owner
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


def owner_for_isolate(home: Path | str, isolate_id: str) -> str:
    db = Path(home) / "data" / "bacmap.sqlite"
    if not db.is_file():
        return ""
    with closing(
        sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    ) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT i.owner_user_id, i.specimen_id, s.owner_user_id AS specimen_owner"
            " FROM isolates i LEFT JOIN specimens s ON s.specimen_id = i.specimen_id"
            " WHERE i.isolate_id = ?",
            (isolate_id,),
        ).fetchone()
    if row is None:
        return ""
    return str(row["specimen_owner"] or row["owner_user_id"] or "")


def identity_index(home: Path | str) -> dict[str, dict[str, str]]:
    """samples.tsv 的 library → 身份映射（一次性，供列表补列）。"""
    out: dict[str, dict[str, str]] = {}
    for row in list_libraries(home):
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
