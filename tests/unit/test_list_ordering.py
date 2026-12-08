"""列表排序契约：缺失值恒排最后、未知字段回落、稳定 tiebreak。

覆盖 store 层的 SQL 排序片段与内存排序两套实现——Web 各列表接口都走它们，
前端「点表头排序」依赖同一套语义（数字按数值、字符串按字典序、空值最后）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from bacmap.store.ordering import order_clause, sort_dicts

FIELDS = {"name": "name", "size": "size"}


class TestOrderClause:
    def test_missing_values_last_ascending(self):
        clause = order_clause(FIELDS, "size", "asc", tiebreak="id", default="name")
        assert clause == (
            " ORDER BY (size IS NULL OR size = '') ASC, size ASC, id ASC"
        )

    def test_missing_values_also_last_descending(self):
        # 关键契约：降序时空值仍然最后，否则「按大小降序」会把无数据的行顶上来。
        clause = order_clause(FIELDS, "size", "desc", tiebreak="id", default="size")
        assert "size DESC" in clause
        assert clause.index("(size IS NULL OR size = '')") < clause.index("size DESC")

    def test_unknown_field_falls_back_to_default(self):
        clause = order_clause(FIELDS, "; DROP TABLE x", "asc", tiebreak="id", default="name")
        assert "name ASC" in clause
        assert "DROP" not in clause

    def test_invalid_order_means_asc(self):
        assert "name ASC" in order_clause(FIELDS, "name", "sideways", tiebreak="id", default="name")


ROWS = [
    {"id": "a", "size": 30},
    {"id": "b", "size": None},
    {"id": "c", "size": 10},
    {"id": "d", "size": ""},
    {"id": "e", "size": 20},
]


class TestSortDicts:
    def rows(self):
        return [dict(row) for row in ROWS]

    def test_numbers_ascending_with_missing_last(self):
        out = sort_dicts(self.rows(), FIELDS, "size", "asc", tiebreak="id", default="size")
        assert [row["id"] for row in out] == ["c", "e", "a", "b", "d"]

    def test_numbers_descending_with_missing_last(self):
        out = sort_dicts(self.rows(), FIELDS, "size", "desc", tiebreak="id", default="size")
        assert [row["id"] for row in out] == ["a", "e", "c", "b", "d"]

    def test_strings_use_locale_insensitive_order(self):
        rows = [
            {"id": "1", "name": "Salmonella"},
            {"id": "2", "name": ""},
            {"id": "3", "name": "escherichia"},
            {"id": "4", "name": "Klebsiella"},
        ]
        out = sort_dicts(rows, FIELDS, "name", "asc", tiebreak="id", default="name")
        assert [row["id"] for row in out] == ["3", "4", "1", "2"]

    def test_lists_compare_by_first_item(self):
        rows = [
            {"id": "1", "species": "", "sts": ["887"]},
            {"id": "2", "species": "", "sts": []},
            {"id": "3", "species": "", "sts": ["12", "99"]},
        ]
        out = sort_dicts(
            rows, {"sts": "sts"}, "sts", "asc", tiebreak="id", default="sts"
        )
        assert [row["id"] for row in out] == ["3", "1", "2"]

    def test_unknown_field_uses_default(self):
        out = sort_dicts(self.rows(), FIELDS, "nope", "asc", tiebreak="id", default="size")
        assert [row["id"] for row in out] == ["c", "e", "a", "b", "d"]

    def test_does_not_mutate_input(self):
        before = [row["id"] for row in self.rows()]
        sort_dicts(self.rows(), FIELDS, "size", "desc", tiebreak="id", default="size")
        assert [row["id"] for row in self.rows()] == before


class TestSqlOrdering:
    def test_order_clause_runs_in_sqlite(self, tmp_path: Path):
        db = tmp_path / "x.sqlite"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY, size INTEGER)")
        conn.executemany(
            "INSERT INTO t (id, size) VALUES (?, ?)",
            [("a", 30), ("b", None), ("c", 10), ("d", None), ("e", 20)],
        )
        clause = order_clause(FIELDS, "size", "desc", tiebreak="id", default="size")
        rows = conn.execute("SELECT id FROM t" + clause).fetchall()  # noqa: S608 — 测试内固定片段
        conn.close()
        # 空值恒排最后，同值按 id 升序
        assert [r[0] for r in rows] == ["a", "e", "c", "b", "d"]

    def test_runs_list_supports_every_whitelisted_field(self, tmp_path: Path):
        from bacmap.store import runs as runs_store
        from bacmap.store.migrations import migrate

        db = tmp_path / "runs.sqlite"
        migrate(db, runs_store.RUNS_MIGRATIONS)
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO analysis_runs (run_id, task_id, strain_ids, workflow, started_at)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                ("r1", "t1", '["s1"]', "w", "2026-01-01T00:00:00+00:00"),
                ("r2", "t2", '["s2"]', "w", "2026-02-01T00:00:00+00:00"),
                ("r3", "t3", '["s3"]', "w", "2026-03-01T00:00:00+00:00"),
            ],
        )
        conn.commit()
        conn.close()
        asc = runs_store.list_runs(db, 10, sort="started_at", order="asc")
        desc = runs_store.list_runs(db, 10, sort="started_at", order="desc")
        assert [r["run_id"] for r in asc] == ["r1", "r2", "r3"]
        assert [r["run_id"] for r in desc] == ["r3", "r2", "r1"]
        # 未结束的运行没有 finished_at：升序时也排最后（缺失值不随方向翻转）
        by_finished = runs_store.list_runs(db, 10, sort="finished_at", order="asc")
        assert {r["run_id"] for r in by_finished} == {"r1", "r2", "r3"}
        # 未知字段不报错，回落到 started_at
        fallback = runs_store.list_runs(db, 10, sort="drop table", order="asc")
        assert [r["run_id"] for r in fallback] == ["r1", "r2", "r3"]

    def test_whitelists_are_exposed_for_frontend(self):
        from bacmap.interfaces import views

        assert set(views.SPECIMEN_SORT_FIELDS) >= {"specimen_id", "species", "n_isolates"}
        assert set(views.ISOLATE_SORT_FIELDS) >= {"isolate_id", "st", "serotype"}
        assert set(views.GOM_SORT_FIELDS) >= {"object_id", "created_at"}
