"""Chat-scoped CSV/TSV attachments and rendered figure files.

Files live under ``<BACMAP_HOME>/uploads/chat/<session_id>/`` and are only
reachable through session-owner routes. The model never receives a raw path:
it sees ``attachment:<id>`` and the tool layer resolves it to the stored file.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import shutil
from pathlib import Path

from bacmap.agent.chat.types import ChatAttachment

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_SESSION_ATTACHMENTS = 20
MAX_SESSION_ATTACHMENT_BYTES = 100 * 1024 * 1024
_ALLOWED_SUFFIXES = {".csv", ".tsv"}
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class ChatAttachmentError(ValueError):
    """Invalid attachment upload (extension, size, id, session)."""


def _safe_name(name: str) -> str:
    base = Path(name or "").name.strip()
    if not base:
        raise ChatAttachmentError("attachment needs a filename")
    suffix = Path(base).suffix.lower()
    if suffix not in _ALLOWED_SUFFIXES:
        raise ChatAttachmentError("only .csv/.tsv attachments are supported")
    return base


class ChatAttachmentStore:
    def __init__(self, home: Path | str) -> None:
        self._root = Path(home) / "uploads" / "chat"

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
        directory = self.session_dir(session_id) / "attachments" / attachment_id
        directory.mkdir(parents=True, mode=0o700)
        target = directory / name
        target.write_bytes(data)
        with contextlib.suppress(OSError):
            target.chmod(0o600)
        meta = {"attachment_id": attachment_id, "filename": name, "bytes": len(data)}
        (directory / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return ChatAttachment(
            attachment_id=attachment_id,
            filename=name,
            path=str(target.resolve()),
            bytes=len(data),
        )

    def get(self, session_id: str, attachment_id: str) -> ChatAttachment | None:
        if not _SAFE_ID.fullmatch(attachment_id):
            return None
        directory = self.session_dir(session_id) / "attachments" / attachment_id
        meta_path = directory / "meta.json"
        if not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            name = _safe_name(str(meta.get("filename", "")))
        except (OSError, ValueError, ChatAttachmentError):
            return None
        target = directory / name
        if not target.is_file():
            return None
        return ChatAttachment(
            attachment_id=attachment_id,
            filename=name,
            path=str(target.resolve()),
            bytes=target.stat().st_size,
        )

    def save_figure(
        self, session_id: str, figure_id: str, outputs: list[dict[str, object]]
    ) -> dict[str, str]:
        """Copy a generic gaxis render below the session so its route is owner-scoped."""
        if not _SAFE_ID.fullmatch(figure_id):
            return {}
        directory = self.session_dir(session_id) / "figures"
        directory.mkdir(parents=True, exist_ok=True)
        saved: dict[str, str] = {}
        for item in outputs:
            fmt = str(item.get("format", "")).lower()
            raw = str(item.get("path", ""))
            if fmt not in {"png", "pdf"} or not raw:
                continue
            source = Path(raw)
            if not source.is_file() or source.suffix.lower() != f".{fmt}":
                continue
            target = directory / f"{figure_id}.{fmt}"
            shutil.copy2(source, target)
            with contextlib.suppress(OSError):
                target.chmod(0o600)
            saved[fmt] = str(target.resolve())
        return saved

    def figure_path(self, session_id: str, figure_id: str, kind: str) -> Path | None:
        if kind not in {"png", "pdf"} or not _SAFE_ID.fullmatch(figure_id):
            return None
        target = self.session_dir(session_id) / "figures" / f"{figure_id}.{kind}"
        return target if target.is_file() else None

    def delete_session(self, session_id: str) -> None:
        shutil.rmtree(self.session_dir(session_id), ignore_errors=True)
