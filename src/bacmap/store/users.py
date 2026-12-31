"""本地账号、会话与 API 令牌（v1.10.x，用户账号系统）。

存储位于 ``data/bacmap.sqlite``（与 specimens/isolates 同库，迁移 4）。设计约束：

- 密码只保存 scrypt 派生值（stdlib，无新依赖），格式
  ``scrypt$n$r$p$salt_hex$hash_hex``；校验用常量时间比较。
- 浏览器会话保存**服务端**哈希，cookie 中只有随机令牌——禁用用户/改角色后
  可在下一次请求立即失效（旧的无状态令牌做不到）。
- API 令牌同样只存 SHA-256 哈希，明文只在创建时返回一次。
- 禁止删除/停用最后一个可用管理员（避免把自己锁在系统外）。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.schema import ensure_data_schema

SESSION_TTL_S = 12 * 3600
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")

class Role(StrEnum):
    ADMIN = "admin"
    ANALYST = "analyst"
    RESEARCHER = "researcher"
    USER = "user"


@dataclass(frozen=True)
class User:
    user_id: str
    username: str
    role: Role
    display_name: str
    disabled: bool
    created_at: str
    updated_at: str

    @property
    def label(self) -> str:
        return self.display_name or self.username


@dataclass(frozen=True)
class _AuthSnapshot:
    """authenticate 时读到的凭据版本快照（password hash + 单调 updated_at）。"""

    password_hash: str
    updated_at: str


USERS_DDL = """
CREATE TABLE IF NOT EXISTS users (
    user_id      TEXT PRIMARY KEY,
    username     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('admin','analyst','researcher','user')),
    display_name TEXT NOT NULL DEFAULT '',
    disabled     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
)
"""

SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS web_sessions (
    session_hash TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    client_ip    TEXT NOT NULL DEFAULT '',
    user_agent   TEXT NOT NULL DEFAULT ''
)
"""

API_TOKENS_DDL = """
CREATE TABLE IF NOT EXISTS api_tokens (
    token_hash   TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    name         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT '',
    expires_at   TEXT NOT NULL DEFAULT '',
    revoked_at   TEXT NOT NULL DEFAULT ''
)
"""

# 迁移语句在 store/schema.py 的 data_migrations() 中登记（版本 4）。
ACCOUNT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON web_sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_tokens_user ON api_tokens(user_id)",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _next_stamp(previous: str | None = None) -> str:
    """生成严格大于 previous 的 ISO 时间戳，作为 credentials/state fencing 版本。"""
    now = datetime.now(UTC)
    if previous:
        try:
            old = datetime.fromisoformat(previous)
            if old.tzinfo is None:
                old = old.replace(tzinfo=UTC)
            if now <= old:
                now = old + timedelta(microseconds=1)
        except ValueError:
            pass
    return now.isoformat()


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )


def hash_password(password: str) -> str:
    """生成 scrypt 密码哈希；空/过短密码直接拒绝（调用方负责提示）。"""
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    if len(password) > 256:
        raise ValueError("password is too long")
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt)
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$"
        f"{salt.hex()}${digest.hex()}"
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_hex, digest_hex = encoded.split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def validate_username(username: str) -> str:
    value = username.strip()
    if not _USERNAME_RE.match(value):
        raise ValueError(
            "username must be 3-64 chars, start alphanumeric, and contain only "
            "letters, digits, dot, underscore or hyphen"
        )
    return value.lower()


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        user_id=str(row["user_id"]),
        username=str(row["username"]),
        role=Role(str(row["role"])),
        display_name=str(row["display_name"] or ""),
        disabled=bool(row["disabled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class UserService:
    """账号/会话/令牌的持久化服务（上下文管理器，显式关闭连接）。"""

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
        self._auth_snapshots: dict[str, _AuthSnapshot] = {}

    def close(self) -> None:
        self._auth_snapshots.clear()
        self._conn.close()

    def __enter__(self) -> UserService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _immediate(self) -> Iterator[sqlite3.Connection]:
        """显式写事务：跨 SELECT 的保护检查与 UPDATE 必须是同一原子单元。"""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # ---- 账号 -----------------------------------------------------------------

    def has_users(self) -> bool:
        row = self._conn.execute("SELECT COUNT(*) FROM users").fetchone()
        return bool(row and int(row[0]) > 0)

    def count_admins(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin' AND disabled = 0"
        ).fetchone()
        return int(row[0]) if row else 0

    def get(self, user_id: str) -> User | None:
        row = self._conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return _row_to_user(row) if row else None

    def get_by_username(self, username: str) -> User | None:
        try:
            value = validate_username(username)
        except ValueError:
            return None
        row = self._conn.execute(
            "SELECT * FROM users WHERE username = ?", (value,)
        ).fetchone()
        return _row_to_user(row) if row else None

    def list_users(self) -> list[User]:
        rows = self._conn.execute(
            "SELECT * FROM users ORDER BY username"
        ).fetchall()
        return [_row_to_user(r) for r in rows]

    def create(
        self,
        username: str,
        password: str,
        role: Role | str = Role.USER,
        display_name: str = "",
    ) -> User:
        name = validate_username(username)
        role_value = Role(role).value
        now = _now()
        user_id = "u_" + secrets.token_hex(8)
        try:
            self._conn.execute(
                "INSERT INTO users"
                " (user_id, username, password_hash, role, display_name, disabled,"
                "  created_at, updated_at)"
                " VALUES (?,?,?,?,?,0,?,?)",
                (user_id, name, hash_password(password), role_value,
                 display_name.strip()[:120], now, now),
            )
            self._conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"user already exists: {name}") from exc
        user = self.get(user_id)
        if user is None:  # pragma: no cover — 插入成功却读不到只可能是库损坏
            raise RuntimeError("created user cannot be read back")
        return user

    def set_role(self, user_id: str, role: Role | str) -> User:
        role_value = Role(role).value
        with self._immediate():
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                raise KeyError(user_id)
            user = _row_to_user(row)
            if (
                user.role is Role.ADMIN
                and not user.disabled
                and role_value != Role.ADMIN.value
            ):
                self._guard_last_admin(user)
            new_updated = _next_stamp(user.updated_at)
            cur = self._conn.execute(
                "UPDATE users SET role = ?, updated_at = ? WHERE user_id = ?",
                (role_value, new_updated, user_id),
            )
            if cur.rowcount == 0:
                raise KeyError(user_id)
            self._auth_snapshots.pop(user_id, None)
        return self._require(user_id)

    def set_disabled(self, user_id: str, disabled: bool) -> User:
        with self._immediate():
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                raise KeyError(user_id)
            user = _row_to_user(row)
            if disabled and not user.disabled:
                self._guard_last_admin(user)
            new_updated = _next_stamp(user.updated_at)
            cur = self._conn.execute(
                "UPDATE users SET disabled = ?, updated_at = ? WHERE user_id = ?",
                (1 if disabled else 0, new_updated, user_id),
            )
            if cur.rowcount == 0:
                raise KeyError(user_id)
            if disabled:
                self._revoke_user_sessions_in_tx(user_id)
                self._revoke_user_tokens_in_tx(user_id)
            self._auth_snapshots.pop(user_id, None)
        return self._require(user_id)

    def set_password(self, user_id: str, password: str) -> None:
        encoded = hash_password(password)
        # 改密与旧会话/令牌作废在同一 IMMEDIATE 事务内提交，不留中间态。
        with self._immediate():
            row = self._conn.execute(
                "SELECT updated_at FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                raise KeyError(user_id)
            cur = self._conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE user_id = ?",
                (encoded, _next_stamp(str(row["updated_at"] or "")), user_id),
            )
            if cur.rowcount == 0:
                raise KeyError(user_id)
            self._revoke_user_sessions_in_tx(user_id)
            self._revoke_user_tokens_in_tx(user_id)
            self._auth_snapshots.pop(user_id, None)

    def authenticate(self, username: str, password: str) -> User | None:
        try:
            value = validate_username(username)
        except ValueError:
            verify_password(password, _DUMMY_HASH)
            return None
        try:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ?", (value,)
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            # 未知用户名也跑一次 scrypt，降低按响应时间枚举用户名的可能。
            verify_password(password, _DUMMY_HASH)
            return None
        encoded = str(row["password_hash"] or "")
        if not verify_password(password, encoded):
            return None
        if bool(row["disabled"]):
            return None
        user = _row_to_user(row)
        self._auth_snapshots[user.user_id] = _AuthSnapshot(
            password_hash=encoded,
            updated_at=str(row["updated_at"] or ""),
        )
        return user

    def _check_issuance_in_tx(self, user_id: str) -> sqlite3.Row:
        """在 BEGIN IMMEDIATE 内复核账户状态与登录时的凭据版本快照。

        改密/禁用/启用都会推进 ``updated_at``（单调 fence），因此即使状态在
        authenticate 的慢 scrypt 之后被改回，快照不一致也会拒绝签发新凭据。
        """
        row = self._conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        snapshot = self._auth_snapshots.pop(user_id, None)
        if row is None:
            if snapshot is not None:
                raise ValueError(
                    "account credentials changed during sign-in; please retry"
                )
            raise ValueError("account is not available")
        if snapshot is not None:
            if (
                bool(row["disabled"])
                or str(row["password_hash"] or "") != snapshot.password_hash
                or str(row["updated_at"] or "") != snapshot.updated_at
            ):
                raise ValueError(
                    "account credentials changed during sign-in; please retry"
                )
        elif bool(row["disabled"]):
            raise ValueError("account is not available")
        return row

    def _guard_last_admin(self, user: User) -> None:
        if user.role is Role.ADMIN and self.count_admins() <= 1:
            raise ValueError("cannot disable or demote the last active administrator")

    def _require(self, user_id: str) -> User:
        user = self.get(user_id)
        if user is None:
            raise KeyError(user_id)
        return user

    # ---- 浏览器会话 -------------------------------------------------------------

    @staticmethod
    def _session_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_session(
        self,
        user_id: str,
        *,
        ttl_s: int = SESSION_TTL_S,
        client_ip: str = "",
        user_agent: str = "",
    ) -> str:
        token = secrets.token_urlsafe(32)
        # 与 set_disabled/set_password 的 REPLACE/撤销事务线性化：状态检查与
        # 插入必须在同一 BEGIN IMMEDIATE 写事务中完成。
        with self._immediate():
            self._check_issuance_in_tx(user_id)
            now = datetime.now(UTC)
            self._conn.execute(
                "INSERT INTO web_sessions"
                " (session_hash, user_id, created_at, expires_at, last_seen_at,"
                "  client_ip, user_agent)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    self._session_hash(token),
                    user_id,
                    now.isoformat(),
                    (now + timedelta(seconds=max(60, ttl_s))).isoformat(),
                    now.isoformat(),
                    client_ip[:128],
                    user_agent[:400],
                ),
            )
        return token

    @staticmethod
    def _parse_utc(raw: str) -> datetime:
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt

    def resolve_session(self, token: str) -> tuple[User, str] | None:
        """返回 (user, session_hash)；过期/禁用/不存在返回 None。"""
        if not token:
            return None
        digest = self._session_hash(token)
        row = self._conn.execute(
            "SELECT s.expires_at, s.last_seen_at,"
            "       u.user_id, u.username, u.role, u.display_name,"
            "       u.disabled, u.created_at, u.updated_at"
            "  FROM web_sessions s"
            "  LEFT JOIN users u ON u.user_id = s.user_id"
            " WHERE s.session_hash = ?",
            (digest,),
        ).fetchone()
        if row is None:
            return None
        now = datetime.now(UTC)
        try:
            expires = self._parse_utc(str(row["expires_at"]))
        except ValueError:
            expires = now - timedelta(seconds=1)
        if expires <= now or row["user_id"] is None or bool(row["disabled"]):
            self._conn.execute(
                "DELETE FROM web_sessions WHERE session_hash = ?", (digest,)
            )
            return None
        user = _row_to_user(row)
        # 每 60 秒更新一次 last_seen，避免每个请求都写库；若并发撤销导致 0 行命中则拒绝。
        should_touch = False
        try:
            last = self._parse_utc(str(row["last_seen_at"]))
            should_touch = (now - last).total_seconds() > 60
        except ValueError:
            should_touch = True
        if should_touch:
            cur = self._conn.execute(
                "UPDATE web_sessions SET last_seen_at = ? WHERE session_hash = ?",
                (now.isoformat(), digest),
            )
            if cur.rowcount == 0:
                return None
        return user, digest

    def revoke_session(self, session_hash: str) -> None:
        self._conn.execute(
            "DELETE FROM web_sessions WHERE session_hash = ?", (session_hash,)
        )
        self._conn.commit()

    def _revoke_user_sessions_in_tx(self, user_id: str) -> None:
        self._conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (user_id,))

    def revoke_user_sessions(self, user_id: str) -> None:
        self._conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (user_id,))
        self._conn.commit()

    def purge_expired_sessions(self) -> int:
        now = datetime.now(UTC)
        with self._immediate():
            rows = self._conn.execute(
                "SELECT session_hash, expires_at FROM web_sessions"
            ).fetchall()
            expired: list[str] = []
            for row in rows:
                try:
                    exp = self._parse_utc(str(row["expires_at"] or ""))
                except ValueError:
                    expired.append(str(row["session_hash"]))
                    continue
                if exp <= now:
                    expired.append(str(row["session_hash"]))
            deleted = 0
            for start in range(0, len(expired), 500):
                chunk = expired[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"DELETE FROM web_sessions WHERE session_hash IN ({marks})",  # noqa: S608 — IN 占位符数量由列表长度决定，值参数化
                    tuple(chunk),
                )
                deleted += int(cur.rowcount)
            return deleted

    # ---- API 令牌 ---------------------------------------------------------------

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_api_token(
        self, user_id: str, name: str = "", *, expires_days: int = 0
    ) -> str:
        if (
            isinstance(expires_days, bool)
            or not isinstance(expires_days, int)
            or expires_days < 0
            or expires_days > 3650
        ):
            raise ValueError("expires_days must be between 0 and 3650")
        token = "bm_" + secrets.token_urlsafe(32)
        with self._immediate():
            self._check_issuance_in_tx(user_id)
            now = datetime.now(UTC)
            expires = (
                (now + timedelta(days=expires_days)).isoformat()
                if expires_days > 0
                else ""
            )
            for _ in range(5):
                token_id = "tk_" + secrets.token_hex(12)
                try:
                    self._conn.execute(
                        "INSERT INTO api_tokens"
                        " (token_hash, token_id, user_id, name, created_at, last_used_at,"
                        "  expires_at, revoked_at) VALUES (?,?,?,?,?,?,?, '')",
                        (
                            self._token_hash(token),
                            token_id,
                            user_id,
                            name.strip()[:120],
                            now.isoformat(),
                            "",
                            expires,
                        ),
                    )
                    break
                except sqlite3.IntegrityError:
                    # token_id 碰撞（极低概率）或同一明文重复——重试新 id/明文。
                    token = "bm_" + secrets.token_urlsafe(32)
            else:
                raise RuntimeError("failed to allocate a unique API token id")
        return token

    def resolve_api_token(self, token: str) -> User | None:
        if not token:
            return None
        digest = self._token_hash(token)
        row = self._conn.execute(
            "SELECT t.expires_at, t.revoked_at, t.last_used_at,"
            "       u.user_id, u.username, u.role, u.display_name,"
            "       u.disabled, u.created_at, u.updated_at"
            "  FROM api_tokens t"
            " INNER JOIN users u ON u.user_id = t.user_id"
            " WHERE t.token_hash = ?",
            (digest,),
        ).fetchone()
        if row is None or str(row["revoked_at"] or "") or bool(row["disabled"]):
            return None
        now = datetime.now(UTC)
        expires = str(row["expires_at"] or "")
        if expires:
            try:
                if self._parse_utc(expires) <= now:
                    return None
            except ValueError:
                return None
        user = _row_to_user(row)
        # 首次使用或超过 60 秒才写 last_used_at，避免每次只读请求竞争写锁；
        # 写入附带 revoked_at = '' 守卫，并发撤销后不得改写或放行。
        last_raw = str(row["last_used_at"] or "")
        should_touch = False
        if not last_raw:
            should_touch = True
        else:
            try:
                last = self._parse_utc(last_raw)
                should_touch = (now - last).total_seconds() > 60
            except ValueError:
                should_touch = True
        if should_touch:
            cur = self._conn.execute(
                "UPDATE api_tokens SET last_used_at = ?"
                " WHERE token_hash = ? AND revoked_at = ''",
                (now.isoformat(), digest),
            )
            if cur.rowcount == 0:
                return None
        return user

    def list_api_tokens(self, user_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT token_id, name, created_at, last_used_at, expires_at, revoked_at"
            " FROM api_tokens WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
        return [
            {
                "id": str(r["token_id"]),
                "name": str(r["name"]),
                "created_at": str(r["created_at"]),
                "last_used_at": str(r["last_used_at"]),
                "expires_at": str(r["expires_at"]),
                "revoked": bool(str(r["revoked_at"] or "")),
            }
            for r in rows
        ]

    def revoke_api_token(self, user_id: str, token_id: str) -> bool:
        if not token_id:
            return False
        cur = self._conn.execute(
            "UPDATE api_tokens SET revoked_at = ?"
            " WHERE user_id = ? AND token_id = ? AND revoked_at = ''",
            (_now(), user_id, token_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def _revoke_user_tokens_in_tx(self, user_id: str) -> None:
        self._conn.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE user_id = ? AND revoked_at = ''",
            (_now(), user_id),
        )

    def revoke_user_tokens(self, user_id: str) -> None:
        self._revoke_user_tokens_in_tx(user_id)
        self._conn.commit()

    def revoke_user_credentials(self, user_id: str) -> None:
        """原子撤销指定账号的全部会话与 API 令牌并推进凭据版本栅栏。"""
        with self._immediate():
            row = self._conn.execute(
                "SELECT updated_at FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    "UPDATE users SET updated_at = ? WHERE user_id = ?",
                    (_next_stamp(str(row["updated_at"] or "")), user_id),
                )
            self._revoke_user_sessions_in_tx(user_id)
            self._revoke_user_tokens_in_tx(user_id)
            self._auth_snapshots.pop(user_id, None)


# 未知用户名的等时校验占位（不可用密码登录，仅消耗相近时间）。
_DUMMY_HASH = (
    "scrypt$16384$8$1$00000000000000000000000000000000$"
    + "00" * 32
)
