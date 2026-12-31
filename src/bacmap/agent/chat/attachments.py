"""Chat-scoped CSV/TSV attachments and rendered figure files.

Files live under ``<BACMAP_HOME>/uploads/chat/<session_id>/`` and are only
reachable through session-owner routes. The model never receives a raw path:
it sees ``attachment:<id>`` and the tool layer resolves it to the stored file.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import weakref
from collections.abc import Iterable
from pathlib import Path

from bacmap.agent.chat.types import ChatAttachment

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_SESSION_ATTACHMENTS = 20
MAX_SESSION_ATTACHMENT_BYTES = 100 * 1024 * 1024
_ALLOWED_SUFFIXES = {".csv", ".tsv"}
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class _LockHolder:
    """Weak-referenceable wrapper around ``threading.Lock``."""

    def __init__(self) -> None:
        self.lock = threading.Lock()


_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: weakref.WeakValueDictionary[tuple[str, str], _LockHolder] = (
    weakref.WeakValueDictionary()
)


def _session_lock(home: Path, session_id: str) -> _LockHolder:
    try:
        home_key = str(home.resolve())
    except OSError:
        home_key = str(home)
    key = (home_key, session_id)
    with _SESSION_LOCKS_GUARD:
        holder = _SESSION_LOCKS.get(key)
        if holder is None:
            holder = _LockHolder()
            _SESSION_LOCKS[key] = holder
        return holder


def _atomic_write_bytes(target: Path, data: bytes, *, mode: int = 0o600) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        with contextlib.suppress(OSError):
            tmp_path.chmod(mode)
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _atomic_copy_regular_file(
    source: Path, target: Path, *, max_bytes: int, mode: int = 0o600
) -> bool:
    """Copy a regular non-symlink file atomically using O_NOFOLLOW + fstat."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        src_fd = os.open(source, flags)
    except OSError:
        return False
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
            os.close(src_fd)
            return False
    except OSError:
        os.close(src_fd)
        return False
    dst_fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(src_fd, "rb") as src, os.fdopen(dst_fd, "wb") as dst:
            written = 0
            while True:
                chunk = src.read(64 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise OSError("figure exceeds size limit during copy")
                dst.write(chunk)
            dst.flush()
        if written <= 0:
            raise OSError("empty figure")
        with contextlib.suppress(OSError):
            tmp_path.chmod(mode)
        os.replace(tmp_path, target)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        return False
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


class ChatAttachmentError(ValueError):
    """Invalid attachment upload (extension, size, id, session)."""


def _safe_name(name: str) -> str:
    raw = name or ""
    if "\x00" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ChatAttachmentError("attachment filename contains invalid control characters")
    base = Path(raw).name.strip()
    if not base:
        raise ChatAttachmentError("attachment needs a filename")
    if len(base.encode("utf-8")) > 255:
        raise ChatAttachmentError("attachment filename too long (max 255 bytes)")
    suffix = Path(base).suffix.lower()
    if suffix not in _ALLOWED_SUFFIXES:
        raise ChatAttachmentError("only .csv/.tsv attachments are supported")
    return base


class ChatAttachmentStore:
    def __init__(
        self,
        home: Path | str,
        *,
        allowed_figure_roots: Iterable[Path | str] | None = None,
    ) -> None:
        self._home = Path(home)
        self._root = self._home / "uploads" / "chat"
        self._allowed_figure_roots: tuple[Path, ...] | None = (
            tuple(Path(p).resolve() for p in allowed_figure_roots)
            if allowed_figure_roots is not None
            else None
        )

    def _effective_figure_roots(self) -> tuple[Path, ...]:
        if self._allowed_figure_roots is not None:
            return self._allowed_figure_roots
        roots: list[Path] = [Path(tempfile.gettempdir()).resolve()]
        extra = os.environ.get("BACMAP_GAXIS_OUTPUT_DIR", "").strip()
        if extra:
            roots.append(Path(extra).expanduser().resolve())
        return tuple(dict.fromkeys(roots))

    @staticmethod
    def _has_symlink_within_root(source: Path, root: Path) -> bool:
        if ".." in source.parts:
            return True
        raw = source if source.is_absolute() else (Path.cwd() / source)
        try:
            rel = raw.relative_to(root)
        except ValueError:
            return True
        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return True
        return False

    def session_dir(self, session_id: str) -> Path:
        if not _SAFE_ID.fullmatch(session_id):
            raise ChatAttachmentError("invalid session id")
        return self._root / session_id

    def _session_usage(self, session_id: str) -> tuple[int, int]:
        attachments_root = self.session_dir(session_id) / "attachments"
        if not attachments_root.is_dir():
            return 0, 0
        count = 0
        total_bytes = 0
        for child in attachments_root.iterdir():
            if not child.is_dir():
                continue
            count += 1
            for item in child.iterdir():
                if item.is_file() and item.name != "meta.json":
                    with contextlib.suppress(OSError):
                        total_bytes += item.stat().st_size
        return count, total_bytes

    def save(self, session_id: str, filename: str, data: bytes) -> ChatAttachment:
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ChatAttachmentError("attachment too large (max 20 MB)")
        name = _safe_name(filename)
        session_root = self.session_dir(session_id)
        holder = _session_lock(self._home, session_id)
        with holder.lock:
            existing_count, existing_bytes = self._session_usage(session_id)
            if existing_count >= MAX_SESSION_ATTACHMENTS:
                raise ChatAttachmentError(
                    f"session attachment limit reached (max {MAX_SESSION_ATTACHMENTS} files)"
                )
            if existing_bytes + len(data) > MAX_SESSION_ATTACHMENT_BYTES:
                raise ChatAttachmentError(
                    "session attachment total size limit exceeded (max 100 MB)"
                )
            attachment_id = "att_" + secrets.token_hex(8)
            directory = session_root / "attachments" / attachment_id
            directory.mkdir(parents=True, mode=0o700)
            try:
                target = directory / name
                _atomic_write_bytes(target, data, mode=0o600)
                meta = {"attachment_id": attachment_id, "filename": name, "bytes": len(data)}
                meta_path = directory / "meta.json"
                _atomic_write_bytes(
                    meta_path, json.dumps(meta).encode("utf-8"), mode=0o600
                )
            except Exception:
                shutil.rmtree(directory, ignore_errors=True)
                raise
            resolved_path = str(target.resolve())
        return ChatAttachment(
            attachment_id=attachment_id,
            filename=name,
            path=resolved_path,
            bytes=len(data),
        )

    def get(self, session_id: str, attachment_id: str) -> ChatAttachment | None:
        if not _SAFE_ID.fullmatch(attachment_id):
            return None
        session_root = self.session_dir(session_id)
        attachments_root = session_root / "attachments"
        directory = attachments_root / attachment_id
        meta_path = directory / "meta.json"
        if (
            session_root.is_symlink()
            or attachments_root.is_symlink()
            or directory.is_symlink()
            or meta_path.is_symlink()
            or not meta_path.is_file()
        ):
            return None
        try:
            root_resolved = self._root.resolve()
            dir_resolved = directory.resolve(strict=True)
        except OSError:
            return None
        if not dir_resolved.is_relative_to(root_resolved):
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            name = _safe_name(str(meta.get("filename", "")))
        except (OSError, ValueError, ChatAttachmentError):
            return None
        target = directory / name
        if target.is_symlink() or not target.is_file():
            return None
        try:
            target_resolved = target.resolve(strict=True)
            size = target_resolved.stat().st_size
        except OSError:
            return None
        if not target_resolved.is_relative_to(dir_resolved):
            return None
        return ChatAttachment(
            attachment_id=attachment_id,
            filename=name,
            path=str(target_resolved),
            bytes=size,
        )

    def save_figure(
        self, session_id: str, figure_id: str, outputs: list[dict[str, object]]
    ) -> dict[str, str]:
        """Copy a generic gaxis render below the session so its route is owner-scoped."""
        if not _SAFE_ID.fullmatch(figure_id):
            return {}
        session_root = self.session_dir(session_id)
        directory = session_root / "figures"
        if session_root.is_symlink() or directory.is_symlink():
            return {}
        home_root = self._home.resolve()
        blocked_roots = tuple(
            (home_root / name).resolve()
            for name in ("uploads", "results", "research", "data")
        )
        allowed_roots = self._effective_figure_roots()
        max_figure_bytes = 50 * 1024 * 1024
        saved: dict[str, str] = {}
        for item in outputs:
            fmt = str(item.get("format", "")).lower()
            raw = str(item.get("path", ""))
            if fmt not in {"png", "pdf"} or not raw or "\x00" in raw:
                continue
            source = Path(raw)
            if (
                source.is_symlink()
                or not source.is_file()
                or source.suffix.lower() != f".{fmt}"
            ):
                continue
            try:
                resolved = source.resolve(strict=True)
                size = resolved.stat().st_size
            except OSError:
                continue
            if size <= 0 or size > max_figure_bytes:
                continue
            if any(resolved.is_relative_to(root) for root in blocked_roots):
                continue
            matched_root = next(
                (root for root in allowed_roots if resolved.is_relative_to(root)),
                None,
            )
            if matched_root is None or self._has_symlink_within_root(source, matched_root):
                continue
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with contextlib.suppress(OSError):
                directory.chmod(0o700)
            target = directory / f"{figure_id}.{fmt}"
            if target.is_symlink():
                continue
            if not _atomic_copy_regular_file(
                resolved, target, max_bytes=max_figure_bytes, mode=0o600
            ):
                continue
            saved[fmt] = str(target.resolve())
        return saved

    def figure_path(self, session_id: str, figure_id: str, kind: str) -> Path | None:
        if kind not in {"png", "pdf"} or not _SAFE_ID.fullmatch(figure_id):
            return None
        session_root = self.session_dir(session_id)
        figures_dir = session_root / "figures"
        target = figures_dir / f"{figure_id}.{kind}"
        if (
            session_root.is_symlink()
            or figures_dir.is_symlink()
            or target.is_symlink()
            or not target.is_file()
        ):
            return None
        try:
            root_resolved = self._root.resolve()
            dir_resolved = figures_dir.resolve(strict=True)
            target_resolved = target.resolve(strict=True)
        except OSError:
            return None
        if not dir_resolved.is_relative_to(root_resolved) or not target_resolved.is_relative_to(
            dir_resolved
        ):
            return None
        return target_resolved

    def delete_session(self, session_id: str) -> None:
        shutil.rmtree(self.session_dir(session_id), ignore_errors=True)
