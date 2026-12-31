"""测序数据（library）级元数据（v1.10.52）。

一个菌株可有多份测序数据；mNGS library 只挂 specimen。library_id 对应
``samples.tsv`` 的 ``sample`` 列；本表只存附加元数据，不替代 samples.tsv。

``specimen_id``/``isolate_id`` 是 samples.tsv 链接的冗余缓存：读取/写入都
以 catalog 的当前链接为准；部分更新遇到旧缓存时自动刷新，不再被过期缓存
阻塞（且不会接受与当前链接冲突的显式值）。
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.schema import ensure_data_schema

_LIBRARY_ID_RE = re.compile(r"\A[A-Za-z0-9._-]{1,128}\Z")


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
        self._conn = connect_sqlite(
            self.db_path,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            isolation_level=None,
            row_factory=True,
        )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> LibraryMetadataService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _home(self) -> Path:
        return (
            self.db_path.parent.parent
            if self.db_path.parent.name == "data"
            else self.db_path.parent
        )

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
        specimen_id = str(row["specimen_id"] or "")
        isolate_id = str(row["isolate_id"] or "")
        # 读取时把非空的陈旧缓存对齐当前 samples.tsv 链接（空值视为显式清除）。
        if specimen_id or isolate_id:
            from bacmap.store.catalog import library_exists, library_links

            home = self._home()
            if library_exists(home, library_id):
                links = library_links(home, library_id)
                if specimen_id and specimen_id != links["specimen_id"]:
                    specimen_id = links["specimen_id"]
                if isolate_id and isolate_id != links["isolate_id"]:
                    isolate_id = links["isolate_id"]
        return {
            "library_id": str(row["library_id"]),
            "specimen_id": specimen_id,
            "isolate_id": isolate_id,
            "data": data if isinstance(data, dict) else {},
        }

    @staticmethod
    def _resolved_link(
        provided: str | None,
        existing_value: str,
        current_link: str,
        *,
        has_existing: bool,
    ) -> str:
        """None=未提供（新行取当前链接、陈旧缓存刷新）；显式空串=清除。"""
        if provided is not None:
            return str(provided or "")
        if not has_existing:
            return current_link
        if existing_value and existing_value != current_link:
            return current_link
        return existing_value

    def _validate_link(
        self,
        library_id: str,
        *,
        kind: str,
        entity_id: str,
        current_link: str,
        table: str,
    ) -> None:
        if not entity_id:
            return
        if not current_link:
            raise ValueError(f"library {library_id} is not linked to a {kind}")
        if entity_id != current_link:
            raise ValueError(
                f"library {library_id} belongs to {kind} {current_link}, "
                f"not {entity_id}"
            )
        row = self._conn.execute(
            f"SELECT 1 FROM {table} WHERE {kind}_id = ?",  # noqa: S608 — 白名单字面量
            (entity_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such {kind}: {entity_id}")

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

        ``specimen_id``/``isolate_id`` 为 ``None`` 表示"未提供"：已有缓存与当前
        samples.tsv 链接不一致时自动刷新为当前链接（显式空串仍清除链接）。
        library 必须已在 samples.tsv 登记，链接必须与 samples.tsv 一致且指向
        已存在的实体。
        """
        if not validate_library_id(library_id):
            raise ValueError(f"invalid library id: {library_id!r}")
        from bacmap.store.catalog import library_exists, library_links

        home = self._home()
        if not library_exists(home, library_id):
            raise KeyError(f"no such library: {library_id}")
        links = library_links(home, library_id)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.get(library_id)
            existing_specimen = str((existing or {}).get("specimen_id") or "")
            existing_isolate = str((existing or {}).get("isolate_id") or "")
            resolved_specimen = self._resolved_link(
                specimen_id,
                existing_specimen,
                links["specimen_id"],
                has_existing=existing is not None,
            )
            resolved_isolate = self._resolved_link(
                isolate_id,
                existing_isolate,
                links["isolate_id"],
                has_existing=existing is not None,
            )
            self._validate_link(
                library_id,
                kind="specimen",
                entity_id=resolved_specimen,
                current_link=links["specimen_id"],
                table="specimens",
            )
            self._validate_link(
                library_id,
                kind="isolate",
                entity_id=resolved_isolate,
                current_link=links["isolate_id"],
                table="isolates",
            )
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
                    json.dumps(merged, ensure_ascii=False, allow_nan=False),
                    now,
                    now,
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        return {
            "library_id": library_id,
            "specimen_id": resolved_specimen,
            "isolate_id": resolved_isolate,
            "data": merged,
        }

    def sync_links(self, library_id: str | None = None) -> int:
        """把已有元数据行的冗余链接刷新为当前 samples.tsv 身份（供关联/回填后修复）。"""
        from bacmap.store.catalog import identity_index

        home = self._home()
        index = identity_index(home)
        now = datetime.now(UTC).isoformat()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if library_id is None:
                rows = self._conn.execute(
                    "SELECT library_id FROM library_metadata ORDER BY library_id"
                ).fetchall()
                ids = [str(row["library_id"]) for row in rows]
            else:
                ids = [library_id]
            updated = 0
            for item in ids:
                entry = index.get(item)
                if entry is not None:
                    new_specimen = entry["specimen_id"] or None
                    new_isolate = entry["isolate_id"] or None
                else:
                    new_specimen = None
                    new_isolate = None
                cur = self._conn.execute(
                    "UPDATE library_metadata"
                    " SET specimen_id = ?, isolate_id = ?, updated_at = ?"
                    " WHERE library_id = ?"
                    " AND (specimen_id IS NOT ? OR isolate_id IS NOT ?)",
                    (new_specimen, new_isolate, now, item, new_specimen, new_isolate),
                )
                updated += int(cur.rowcount)
            self._conn.execute("COMMIT")
            return updated
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def delete(self, library_id: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM library_metadata WHERE library_id = ?", (library_id,)
        )
        return cur.rowcount > 0
