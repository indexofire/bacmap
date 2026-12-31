"""Installed console themes (third-party, local-only).

A theme package is a zip containing exactly ``theme.json`` and ``theme.css``
(optionally inside one top-level directory).  Themes are installed globally by
an administrator into ``$BACMAP_HOME/themes/<id>/``; ordinary users can select
them, not install them.  No database migration is required.

The CSS is validated separately in :mod:`bacmap.application.theme_css`; the
built-in themes remain compiled into the Vue bundle.
"""

from __future__ import annotations

import errno
import io
import json
import logging
import os
import re
import shutil
import stat
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from bacmap.application.errors import Conflict, NotFound, ValidationFailed
from bacmap.application.theme_css import MAX_CSS_BYTES, validate_theme_css

_logger = logging.getLogger(__name__)

BUILTIN_THEME_IDS = frozenset({"dark", "light", "gray", "mist", "system"})
THEME_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
MAX_PACKAGE_BYTES = 2 * 1024 * 1024
MAX_MANIFEST_BYTES = 32 * 1024


class ThemeManifest(BaseModel):
    """``theme.json`` schema (``bacmap.theme/1``)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: Literal["bacmap.theme/1"] = Field(alias="schema")
    id: str = Field(pattern=THEME_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=240)
    author: str = Field(default="", max_length=80)
    version: str = Field(default="1.0.0", max_length=40)
    color_scheme: str = Field(default="dark", pattern="^(dark|light)$")
    order: int = Field(default=100, ge=0, le=10_000)
    swatch: str = Field(default="#5e6ad2", pattern="^#[0-9a-fA-F]{3,8}$")


@dataclass(frozen=True)
class ThemeInfo:
    """Public list entry for an installed theme."""

    id: str
    name: str
    description: str
    author: str
    version: str
    color_scheme: str
    order: int
    swatch: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "author": self.author,
            "version": self.version,
            "colorScheme": self.color_scheme,
            "order": self.order,
            "swatch": self.swatch,
            "builtin": False,
        }


def _validate_id(theme_id: str) -> str:
    text = (theme_id or "").strip()
    if not THEME_ID_RE.fullmatch(text):
        raise ValidationFailed(f"invalid theme id: {theme_id!r}")
    if text in BUILTIN_THEME_IDS:
        raise ValidationFailed(f"theme id is reserved: {text!r}")
    return text


def _manifest_info(manifest: ThemeManifest) -> ThemeInfo:
    return ThemeInfo(
        id=manifest.id,
        name=manifest.name,
        description=manifest.description,
        author=manifest.author,
        version=manifest.version,
        color_scheme=manifest.color_scheme,
        order=manifest.order,
        swatch=manifest.swatch,
    )


class ThemeService:
    """Filesystem-backed global theme registry."""

    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)
        self.root = self.home / "themes"

    def _theme_dir(self, theme_id: str) -> Path:
        return self.root / _validate_id(theme_id)

    def _confined_theme_dir(self, theme_id: str) -> Path | None:
        validated = _validate_id(theme_id)
        if self.root.is_symlink() or not self.root.is_dir():
            return None
        path = self.root / validated
        if path.is_symlink() or not path.is_dir():
            return None
        try:
            if not path.resolve().is_relative_to(self.root.resolve()):
                return None
        except OSError:
            return None
        return path

    @staticmethod
    def _read_bounded_regular(path: Path, root: Path, limit: int, label: str) -> str:
        if path.is_symlink():
            raise FileNotFoundError(f"refusing symlinked {label}: {path}")
        root_resolved = root.resolve()
        if not path.resolve().is_relative_to(root_resolved):
            raise FileNotFoundError(f"{label} escapes theme directory: {path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(f"{label} is not a regular file: {path}")
            if st.st_size > limit:
                raise ValidationFailed(f"{label} is too large (max {limit} bytes)")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                raw = handle.read(limit + 1)
        finally:
            if fd >= 0:
                os.close(fd)
        if len(raw) > limit:
            raise ValidationFailed(f"{label} is too large (max {limit} bytes)")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationFailed(f"{label} must be UTF-8") from exc

    def list(self) -> list[ThemeInfo]:
        if self.root.is_symlink() or not self.root.is_dir():
            return []
        items: list[ThemeInfo] = []
        try:
            children = sorted(self.root.iterdir())
        except OSError:
            return []
        for child in children:
            if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
                continue
            try:
                manifest = self._read_manifest(child)
            except (ValidationFailed, OSError, ValidationError, UnicodeDecodeError):
                _logger.warning("skipping invalid theme directory %s", child, exc_info=True)
                continue
            if manifest.id != child.name:
                _logger.warning("skipping theme with mismatched id: %s", child)
                continue
            try:
                css = self._read_bounded_regular(
                    child / "theme.css", child, MAX_CSS_BYTES, "theme.css"
                )
                validate_theme_css(css, manifest.id)
            except (OSError, ValidationFailed, UnicodeDecodeError):
                _logger.warning("skipping invalid theme CSS: %s", child, exc_info=True)
                continue
            items.append(_manifest_info(manifest))
        items.sort(key=lambda item: (item.order, item.id))
        return items

    def _ensure_confined_root(self) -> Path:
        if self.root.is_symlink():
            raise ValidationFailed(f"refusing symlinked themes directory: {self.root}")
        try:
            home_resolved = self.home.resolve()
            root_resolved = self.root.resolve()
        except OSError as exc:
            raise ValidationFailed(f"cannot resolve themes directory: {exc}") from exc
        if not root_resolved.is_relative_to(home_resolved):
            raise ValidationFailed(f"themes directory escapes home: {self.root}")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValidationFailed(f"cannot create themes directory: {exc}") from exc
        if self.root.is_symlink() or not self.root.is_dir():
            raise ValidationFailed(f"refusing non-directory themes root: {self.root}")
        try:
            if not self.root.resolve().is_relative_to(home_resolved):
                raise ValidationFailed(f"themes directory escapes home: {self.root}")
        except OSError as exc:
            raise ValidationFailed(f"cannot resolve themes directory: {exc}") from exc
        return self.root

    def get(self, theme_id: str) -> ThemeInfo | None:
        validated = _validate_id(theme_id)
        path = self._confined_theme_dir(validated)
        if path is None:
            return None
        try:
            manifest = self._read_manifest(path)
        except (ValidationFailed, OSError, ValidationError, UnicodeDecodeError):
            return None
        if manifest.id != validated:
            return None
        try:
            css = self._read_bounded_regular(
                path / "theme.css", path, MAX_CSS_BYTES, "theme.css"
            )
            validate_theme_css(css, manifest.id)
        except (OSError, ValidationFailed, UnicodeDecodeError):
            return None
        return _manifest_info(manifest)

    def css_path(self, theme_id: str) -> Path:
        directory = self._confined_theme_dir(theme_id)
        if directory is None:
            raise NotFound(f"theme not found: {theme_id}")
        path = directory / "theme.css"
        try:
            if (
                path.is_symlink()
                or not path.is_file()
                or not path.resolve().is_relative_to(directory.resolve())
            ):
                raise NotFound(f"theme not found: {theme_id}")
        except OSError as exc:
            raise NotFound(f"theme not found: {theme_id}") from exc
        return path

    def read_css(self, theme_id: str) -> str:
        validated = _validate_id(theme_id)
        path = self.css_path(validated)
        try:
            css = self._read_bounded_regular(
                path, path.parent, MAX_CSS_BYTES, "theme.css"
            )
        except OSError as exc:
            raise NotFound(f"theme not found: {theme_id}") from exc
        # Re-validate on read so a manually placed file cannot bypass install
        # validation (the API route also uses this path).
        validate_theme_css(css, validated)
        return css

    def install(self, package: bytes) -> ThemeInfo:
        if not package:
            raise ValidationFailed("theme package is empty")
        if len(package) > MAX_PACKAGE_BYTES:
            raise ValidationFailed("theme package is too large (max 2 MiB)")
        try:
            archive = zipfile.ZipFile(io.BytesIO(package))
        except zipfile.BadZipFile as exc:
            raise ValidationFailed("theme package must be a zip file") from exc
        with archive:
            files = self._package_files(archive)
            manifest_bytes = self._read_bounded(
                archive, files["theme.json"], MAX_MANIFEST_BYTES, "theme.json"
            )
            css_bytes = self._read_bounded(
                archive, files["theme.css"], MAX_CSS_BYTES, "theme.css"
            )
        try:
            manifest = ThemeManifest.model_validate_json(manifest_bytes)
        except (ValidationError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValidationFailed(f"invalid theme.json: {exc}") from exc
        _validate_id(manifest.id)
        try:
            css = css_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationFailed("theme.css must be UTF-8") from exc
        validate_theme_css(css, manifest.id)

        root = self._ensure_confined_root()
        target = root / manifest.id
        if target.exists() or target.is_symlink():
            raise Conflict(f"theme already installed: {manifest.id}")
        temp = root / f".install-{uuid.uuid4().hex}"
        try:
            temp.mkdir()
            (temp / "theme.json").write_text(
                manifest.model_dump_json(by_alias=True, indent=2) + "\n",
                encoding="utf-8",
            )
            (temp / "theme.css").write_text(css, encoding="utf-8")
            os.rename(temp, target)
        except OSError as exc:
            shutil.rmtree(temp, ignore_errors=True)
            if (
                exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR)
                or target.exists()
                or target.is_symlink()
            ):
                raise Conflict(f"theme already installed: {manifest.id}") from exc
            raise ValidationFailed(f"cannot install theme: {exc}") from exc
        return _manifest_info(manifest)

    def delete(self, theme_id: str) -> None:
        path = self._confined_theme_dir(theme_id)
        if path is None:
            raise NotFound(f"theme not found: {theme_id}")
        shutil.rmtree(path)

    def _read_manifest(self, directory: Path) -> ThemeManifest:
        path = directory / "theme.json"
        try:
            raw = self._read_bounded_regular(
                path, directory, MAX_MANIFEST_BYTES, "theme.json"
            )
        except OSError as exc:
            raise ValidationFailed(f"theme.json missing in {directory.name}") from exc
        return ThemeManifest.model_validate_json(raw)

    @staticmethod
    def _read_bounded(
        archive: zipfile.ZipFile, name: str, limit: int, label: str
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        try:
            with archive.open(name, "r") as handle:
                while True:
                    to_read = min(65536, limit - total + 1)
                    chunk = handle.read(to_read)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise ValidationFailed(
                            f"{label} is too large (max {limit} bytes)"
                        )
                    chunks.append(chunk)
        except ValidationFailed:
            raise
        except (KeyError, RuntimeError, zipfile.BadZipFile, zlib.error) as exc:
            raise ValidationFailed(f"cannot read theme package: {exc}") from exc
        return b"".join(chunks)

    @staticmethod
    def _package_files(archive: zipfile.ZipFile) -> dict[str, str]:
        """Return ``{'theme.json': name, 'theme.css': name}`` for a package.

        The two files must be at the archive root or share exactly one top-level
        directory.  Extra files and traversal paths are rejected.
        """
        names = [info.filename for info in archive.infolist() if not info.is_dir()]
        if not names:
            raise ValidationFailed("theme package is empty")
        if len(names) != 2:
            raise ValidationFailed(
                "theme package must contain exactly theme.json and theme.css"
            )
        for name in names:
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or name.startswith("/") or "\\" in name:
                raise ValidationFailed(f"unsafe theme package entry: {name!r}")
            info = archive.getinfo(name)
            if info.flag_bits & 0x1:
                raise ValidationFailed(f"encrypted theme package entry: {name!r}")
            file_type = stat.S_IFMT(info.external_attr >> 16)
            if file_type not in (0, stat.S_IFREG):
                raise ValidationFailed(f"non-regular theme package entry: {name!r}")
            limit = MAX_MANIFEST_BYTES if name.endswith("theme.json") else MAX_CSS_BYTES
            if info.file_size > limit:
                raise ValidationFailed(f"theme package entry is too large: {name!r}")
        prefixes = {name.rsplit("/", 1)[0] if "/" in name else "" for name in names}
        if len(prefixes) != 1:
            raise ValidationFailed("theme.json and theme.css must share one directory")
        prefix = next(iter(prefixes))
        expected = {
            "theme.json": f"{prefix}/theme.json" if prefix else "theme.json",
            "theme.css": f"{prefix}/theme.css" if prefix else "theme.css",
        }
        if set(names) != set(expected.values()):
            raise ValidationFailed(
                "theme package must contain exactly theme.json and theme.css"
            )
        return expected
