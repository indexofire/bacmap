"""SQLite schema 迁移（ADR-13：``PRAGMA user_version`` + 编号迁移）。

每个库声明一组编号连续（自 1 起）的迁移；``migrate`` 在单个 ``BEGIN IMMEDIATE``
事务中按序执行所有高于当前 ``user_version`` 的迁移并推进版本号：

- 幂等：重复调用无副作用（版本已最新即直接返回）；
- 并发安全：IMMEDIATE 事务串行化多进程同时启动的迁移；
- 先备份：已有数据的库在执行迁移前用 SQLite backup API 复制为
  ``<db>.bak-v<当前版本>``，迁移失败整体回滚、旧库不变；
- 拒绝降级：库版本高于代码已知最高版本时抛错（防止旧代码写新库）。

基线迁移（版本 1）使用 ``CREATE TABLE IF NOT EXISTS``，因此早于迁移机制
创建的库（``user_version = 0`` 但表已存在）可无损纳管。
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from bacmap.store._sqlite import sqlite_session


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]


class MigrationError(RuntimeError):
    """迁移声明非法或库版本与代码不兼容。"""


def _validate(migrations: Sequence[Migration]) -> int:
    expected = 1
    for m in migrations:
        if m.version != expected:
            raise MigrationError(
                f"migrations must be numbered consecutively from 1: got {m.version} "
                f"where {expected} was expected ({m.name})"
            )
        expected += 1
    return expected - 1


def schema_version(db_path: Path) -> int:
    path = Path(db_path)
    if not path.is_file():
        return 0
    with sqlite_session(
        path, read_only=True, wal=False, foreign_keys=False, row_factory=False
    ) as conn:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _has_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()
    return int(row[0]) > 0


def _backup(db_path: Path, current: int) -> Path:
    """在持有写锁（调用方已 BEGIN IMMEDIATE）时备份当前已提交快照。

    备份经独立只读连接完成，避免主连接上的写事务与 backup 互等；
    先以不宽于源库权限的模式预建唯一临时文件名再 ``os.replace``，并发启动
    不会互相覆盖半截备份，也不会把 0600 敏感库扩权成全局可读。
    """
    target = db_path.with_name(f"{db_path.name}.bak-v{current}")
    tmp = target.with_name(
        f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    )
    src_mode = stat.S_IMODE(db_path.stat().st_mode)
    backup_mode = (src_mode & 0o666) | 0o600
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, backup_mode)
        os.close(fd)
        with (
            sqlite_session(
                db_path,
                read_only=True,
                wal=False,
                foreign_keys=False,
                row_factory=False,
            ) as src,
            sqlite_session(
                tmp, wal=False, foreign_keys=False, row_factory=False
            ) as dst,
        ):
            src.backup(dst)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def _validate_current_version(db_path: Path, current: int, latest: int) -> None:
    if current < 0:
        raise MigrationError(
            f"{db_path.name} schema version {current} is invalid (negative); "
            "refusing to migrate a corrupted version marker"
        )
    if current > latest:
        raise MigrationError(
            f"{db_path.name} schema version {current} is newer than this bacmap "
            f"(knows up to {latest}); refusing to open"
        )


def migrate(db_path: Path, migrations: Sequence[Migration]) -> int:
    """把 ``db_path`` 迁移到最新版本，返回迁移后的版本号。"""
    latest = _validate(migrations)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_session(
        db_path,
        wal=False,
        foreign_keys=False,
        isolation_level=None,
        row_factory=False,
    ) as conn:
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        _validate_current_version(db_path, current, latest)
        if current == latest:
            return current
        # 先取写锁再复核版本/做备份：多进程同时启动时只有第一个进程执行
        # 备份与迁移，其余进程等锁释放后看到最新版本直接返回。
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            _validate_current_version(db_path, current, latest)
            if current == latest:
                conn.execute("COMMIT")
                return current
            if _has_tables(conn):
                _backup(db_path, current)
            for m in migrations[current:]:
                for stmt in m.statements:
                    conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {latest:d}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return latest
