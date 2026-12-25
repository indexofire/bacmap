"""本地文献知识库（引用门后端，ADR-07/V11⑥；文献查询员的导入暂存载体）。

GBrain 等外部知识后端为可选件（ADR-13）；本模块是内建默认实现：
SQLite + FTS5 全文检索；条目先入暂存（approved_by 为空），
人审 approve 后才成为引用门（citation gate）认可的可引用来源。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.schema import ensure_knowledge_schema

# schema 的唯一来源（迁移按文件汇总，见 store/schema.py）
# 触发器含分号但各自是单条语句：迁移逐条 execute（executescript 会提前提交事务）
DDL_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS knowledge_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL DEFAULT 'literature',
        title TEXT NOT NULL,
        authors TEXT,
        year INTEGER,
        source TEXT,
        identifier TEXT,
        content TEXT,
        imported_by TEXT,
        imported_at TEXT NOT NULL,
        approved_by TEXT,
        task_id TEXT
    )""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
        title, authors, content, identifier,
        content='knowledge_entries', content_rowid='id'
    )""",
    """CREATE TRIGGER IF NOT EXISTS knowledge_fts_ai AFTER INSERT ON knowledge_entries BEGIN
        INSERT INTO knowledge_fts(rowid, title, authors, content, identifier)
        VALUES (new.id, new.title, new.authors, new.content, new.identifier);
    END""",
    """CREATE TRIGGER IF NOT EXISTS knowledge_fts_ad AFTER DELETE ON knowledge_entries BEGIN
        INSERT INTO knowledge_fts(knowledge_fts, rowid, title, authors, content, identifier)
        VALUES ('delete', old.id, old.title, old.authors, old.content, old.identifier);
    END""",
    """CREATE TRIGGER IF NOT EXISTS knowledge_fts_au AFTER UPDATE ON knowledge_entries BEGIN
        INSERT INTO knowledge_fts(knowledge_fts, rowid, title, authors, content, identifier)
        VALUES ('delete', old.id, old.title, old.authors, old.content, old.identifier);
        INSERT INTO knowledge_fts(rowid, title, authors, content, identifier)
        VALUES (new.id, new.title, new.authors, new.content, new.identifier);
    END""",
)


_FTS_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_PMID_NORM_RE = re.compile(r"(?i)^pmid[:\s]*(\d{6,9})$")

_FIELDS = (
    "id, kind, title, authors, year, source, identifier, content,"
    " imported_by, imported_at, approved_by, task_id"
)
_FIELDS_E = (
    "e.id, e.kind, e.title, e.authors, e.year, e.source, e.identifier, e.content,"
    " e.imported_by, e.imported_at, e.approved_by, e.task_id"
)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class KnowledgeStore:
    """knowledge.sqlite 的薄服务层（风格对齐 store.strain_metadata）。"""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = db_path
        ensure_knowledge_schema(db_path)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """sqlite3 的 with 块只提交事务不关闭连接——必须显式 close。"""
        conn = connect_sqlite(
            self.db,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            row_factory=True,
        )
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def import_candidate(
        self,
        entry: dict[str, Any],
        imported_by: str,
        task_id: str | None = None,
    ) -> int:
        """入暂存区（未经人审，不算可引用来源）。"""
        if not str(entry.get("title", "")).strip():
            raise ValueError("knowledge entry requires a non-empty title")
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO knowledge_entries"
                " (kind, title, authors, year, source, identifier, content,"
                "  imported_by, imported_at, task_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    str(entry.get("kind", "literature")),
                    str(entry["title"]),
                    entry.get("authors"),
                    entry.get("year"),
                    entry.get("source"),
                    entry.get("identifier"),
                    entry.get("content"),
                    imported_by,
                    now,
                    task_id,
                ),
            )
            return int(cur.lastrowid or 0)

    def approve(self, entry_id: int, approver: str) -> None:
        """人审通过（一次性）：已审核条目不得被后续审核者覆盖（审计链完整性）。"""
        actor = (approver or "").strip()
        if not actor:
            raise ValueError("approver must be non-empty")
        with self._conn() as conn:
            # 条件 UPDATE 是原子判定：并发两次审核只有一个能写入（无 SELECT→UPDATE 竞态）。
            cur = conn.execute(
                "UPDATE knowledge_entries SET approved_by = ?"
                " WHERE id = ? AND (approved_by IS NULL OR trim(approved_by) = '')",
                (actor, entry_id),
            )
            if cur.rowcount:
                return
            row = conn.execute(
                "SELECT approved_by FROM knowledge_entries WHERE id = ?", (entry_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"no knowledge entry {entry_id}")
            raise ValueError(
                f"knowledge entry {entry_id} was already approved by "
                f"{row['approved_by']!r}; approval is immutable"
            )

    def get(self, entry_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_FIELDS} FROM knowledge_entries WHERE id = ?",  # noqa: S608 — _FIELDS 为模块常量
                (entry_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_pending(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT {_FIELDS} FROM knowledge_entries"  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
                " WHERE approved_by IS NULL OR trim(approved_by) = '' ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def rebuild_fts(self) -> None:
        """重建 FTS5 索引（旧库/修复后校验用；幂等）。"""
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO knowledge_fts(knowledge_fts) VALUES('rebuild')"
            )

    def search(
        self, query: str, limit: int = 20, *, approved_only: bool = False
    ) -> list[dict[str, Any]]:
        """全文检索（默认含未审核条目，结果带 approved_by 供调用方判断）。

        ASCII/拉丁词走 FTS5 MATCH 并按 bm25 相关性排序；含 CJK 的查询使用
        参数化 LIKE 子串匹配（当前 unicode61 分词器无法命中中文子串，完整
        trigram 迁移需 schema.py 的编号迁移配合）。任意用户输入安全。
        """
        raw = str(query or "")
        tokens = _FTS_TOKEN_RE.findall(raw)
        if not tokens:
            return []
        capped = max(1, int(limit))
        with self._conn() as conn:
            if _CJK_RE.search(raw):
                cjk_tokens = list(dict.fromkeys(tokens))[:32]
                conditions: list[str] = []
                params: list[Any] = []
                for tok in cjk_tokens:
                    like = f"%{_escape_like(tok)}%"
                    conditions.append(
                        "(e.title LIKE ? ESCAPE '\\'"
                        " OR e.authors LIKE ? ESCAPE '\\'"
                        " OR e.content LIKE ? ESCAPE '\\'"
                        " OR e.identifier LIKE ? ESCAPE '\\')"
                    )
                    params.extend([like, like, like, like])
                approved = (
                    " AND e.approved_by IS NOT NULL AND trim(e.approved_by) != ''"
                    if approved_only
                    else ""
                )
                first = f"%{_escape_like(cjk_tokens[0])}%"
                sql = (
                    f"SELECT {_FIELDS_E} FROM knowledge_entries e"  # noqa: S608
                    f" WHERE {' AND '.join(conditions)}{approved}"
                    " ORDER BY CASE"
                    " WHEN e.title LIKE ? ESCAPE '\\' THEN 0"
                    " WHEN e.authors LIKE ? ESCAPE '\\' THEN 1"
                    " WHEN e.content LIKE ? ESCAPE '\\' THEN 2"
                    " ELSE 3 END, e.id ASC LIMIT ?"
                )
                rows = conn.execute(
                    sql, (*params, first, first, first, capped)
                ).fetchall()
            else:
                match = " ".join(f'"{tok}"' for tok in tokens)
                approved_e = (
                    " AND e.approved_by IS NOT NULL AND trim(e.approved_by) != ''"
                    if approved_only
                    else ""
                )
                rows = conn.execute(
                    f"SELECT {_FIELDS_E} FROM knowledge_entries e"  # noqa: S608
                    " JOIN knowledge_fts ON knowledge_fts.rowid = e.id"
                    " WHERE knowledge_fts MATCH ?"
                    f"{approved_e}"
                    " ORDER BY bm25(knowledge_fts) ASC, e.id ASC LIMIT ?",
                    (match, capped),
                ).fetchall()
        return [dict(r) for r in rows]

    def known_citations(self) -> list[str]:
        """已人审条目的标识符（DOI/PMID/登录号）——引用门的可引用集合。

        PMID 式标识符（"PMID:12345678"）规范化为纯数字，与引用门
        _CITE_RE 的捕获形态（gates.evaluate_citation 提取纯数字）对齐。
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT identifier FROM knowledge_entries"
                " WHERE approved_by IS NOT NULL AND trim(approved_by) != ''"
                " AND identifier IS NOT NULL"
                " AND trim(identifier) != ''"
            ).fetchall()
        out: set[str] = set()
        for r in rows:
            ident = r["identifier"].strip()
            if not ident:  # 纯空白标识符不入可引用集合
                continue
            m = _PMID_NORM_RE.match(ident)
            if m:
                out.add(m.group(1))
            elif ident[:3].lower() == "10.":
                out.add(ident.lower())
            else:
                out.add(ident)
        return sorted(out)
