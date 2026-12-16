"""测序数据（library）级元数据（v1.10.52）。

一个菌株可有多份测序数据；mNGS library 只挂 specimen。library_id 对应
``samples.tsv`` 的 ``sample`` 列；本表只存附加元数据，不替代 samples.tsv。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.store.schema import ensure_data_schema

_LIBRARY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def validate_library_id(library_id: str) -> bool:
    """测序数据编号白名单（拒绝空串、. / .. 与路径分隔符）。"""
    return bool(library_id) and library_id not in (".", "..") and bool(
        _LIBRARY_ID_RE.match(library_id)
    )


DDL_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS library_metadata (
        library_id TEXT PRIMARY KEY,
        specimen_id TEXT,
        isolate_id  TEXT,
        data_json   TEXT NOT NULL DEFAULT '{}',
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_library_meta_specimen"
    " ON library_metadata(specimen_id)",
    "CREATE INDEX IF NOT EXISTS idx_library_meta_isolate"
    " ON library_metadata(isolate_id)",
)


class LibraryMetadataService:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        ensure_data_schema(self.db_path)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> LibraryMetadataService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get(self, library_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM library_metadata WHERE library_id = ?", (library_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(str(row["data_json"] or "{}"))
        except ValueError:
            data = {}
        return {
            "library_id": str(row["library_id"]),
            "specimen_id": str(row["specimen_id"] or ""),
            "isolate_id": str(row["isolate_id"] or ""),
            "data": data if isinstance(data, dict) else {},
        }

    def upsert(
        self,
        library_id: str,
        data: dict[str, Any],
        *,
        specimen_id: str | None = None,
        isolate_id: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """写入 library 元数据。

        ``specimen_id``/``isolate_id`` 为 ``None`` 表示"未提供"：新行存 NULL，
        既有行保留原链接；显式空串才清除链接。library 必须已在 samples.tsv
        登记，链接必须与 samples.tsv 一致且指向已存在的实体。
        """
        if not validate_library_id(library_id):
            raise ValueError(f"invalid library id: {library_id!r}")
        from bacmap.store.catalog import library_exists, library_links

        home = (
            self.db_path.parent.parent
            if self.db_path.parent.name == "data"
            else self.db_path.parent
        )
        if not library_exists(home, library_id):
            raise KeyError(f"no such library: {library_id}")
        links = library_links(home, library_id)
        existing = self.get(library_id)
        resolved_specimen = (
            str((existing or {}).get("specimen_id") or "")
            if specimen_id is None
            else specimen_id
        )
        resolved_isolate = (
            str((existing or {}).get("isolate_id") or "")
            if isolate_id is None
            else isolate_id
        )
        if resolved_specimen:
            if not links["specimen_id"]:
                raise ValueError(f"library {library_id} is not linked to a specimen")
            if resolved_specimen != links["specimen_id"]:
                raise ValueError(
                    f"library {library_id} belongs to specimen {links['specimen_id']},"
                    f" not {resolved_specimen}"
                )
            if (
                self._conn.execute(
                    "SELECT 1 FROM specimens WHERE specimen_id = ?",
                    (resolved_specimen,),
                ).fetchone()
                is None
            ):
                raise KeyError(f"no such specimen: {resolved_specimen}")
        if resolved_isolate:
            if not links["isolate_id"]:
                raise ValueError(f"library {library_id} is not linked to an isolate")
            if resolved_isolate != links["isolate_id"]:
                raise ValueError(
                    f"library {library_id} belongs to isolate {links['isolate_id']},"
                    f" not {resolved_isolate}"
                )
            if (
                self._conn.execute(
                    "SELECT 1 FROM isolates WHERE isolate_id = ?",
                    (resolved_isolate,),
                ).fetchone()
                is None
            ):
                raise KeyError(f"no such isolate: {resolved_isolate}")
        merged = (
            dict(data)
            if replace
            else {**((existing or {}).get("data") or {}), **data}
        )
        now = datetime.now(UTC).isoformat()
        self._conn.execute(
            "INSERT INTO library_metadata"
            " (library_id, specimen_id, isolate_id, data_json, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(library_id) DO UPDATE SET"
            " specimen_id=excluded.specimen_id, isolate_id=excluded.isolate_id,"
            " data_json=excluded.data_json, updated_at=excluded.updated_at",
            (
                library_id,
                resolved_specimen or None,
                resolved_isolate or None,
                json.dumps(merged, ensure_ascii=False),
                now,
                now,
            ),
        )
        return {
            "library_id": library_id,
            "specimen_id": resolved_specimen,
            "isolate_id": resolved_isolate,
            "data": merged,
        }

    def delete(self, library_id: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM library_metadata WHERE library_id = ?", (library_id,)
        )
        return cur.rowcount > 0
