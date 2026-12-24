"""Installed console themes (third-party, local-only).

A theme package is a zip containing exactly ``theme.json`` and ``theme.css``
(optionally inside one top-level directory).  Themes are installed globally by
an administrator into ``$BACMAP_HOME/themes/<id>/``; ordinary users can select
them, not install them.  No database migration is required.

The CSS is validated separately in :mod:`bacmap.application.theme_css`; the
built-in themes remain compiled into the Vue bundle.
"""

from __future__ import annotations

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

    def list(self) -> list[ThemeInfo]:
        if not self.root.is_dir():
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
                validate_theme_css(
                    (child / "theme.css").read_text(encoding="utf-8"), manifest.id
                )
            except (OSError, ValidationFailed):
                _logger.warning("skipping invalid theme CSS: %s", child, exc_info=True)
                continue
            items.append(_manifest_info(manifest))
        items.sort(key=lambda item: (item.order, item.id))
        return items

    def get(self, theme_id: str) -> ThemeInfo | None:
        path = self.root / _validate_id(theme_id)
        if not path.is_dir():
            return None
        try:
            return _manifest_info(self._read_manifest(path))
        except (ValidationFailed, OSError, ValidationError, UnicodeDecodeError):
            return None

    def css_path(self, theme_id: str) -> Path:
        path = self._theme_dir(theme_id) / "theme.css"
        if not path.is_file():
            raise NotFound(f"theme not found: {theme_id}")
        return path

    def read_css(self, theme_id: str) -> str:
        try:
            css = self.css_path(theme_id).read_text(encoding="utf-8")
        except OSError as exc:
            raise NotFound(f"theme not found: {theme_id}") from exc
        # Re-validate on read so a manually placed file cannot bypass install
        # validation (the API route also uses this path).
        validate_theme_css(css, _validate_id(theme_id))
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

        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / manifest.id
        if target.exists():
            raise Conflict(f"theme already installed: {manifest.id}")
        temp = self.root / f".install-{uuid.uuid4().hex}"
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
            raise ValidationFailed(f"cannot install theme: {exc}") from exc
        return _manifest_info(manifest)

    def delete(self, theme_id: str) -> None:
        path = self._theme_dir(theme_id)
        if not path.is_dir():
            raise NotFound(f"theme not found: {theme_id}")
        shutil.rmtree(path)

    def _read_manifest(self, directory: Path) -> ThemeManifest:
        path = directory / "theme.json"
        if not path.is_file():
            raise ValidationFailed(f"theme.json missing in {directory.name}")
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValidationFailed("theme.json is too large")
        return ThemeManifest.model_validate_json(path.read_text(encoding="utf-8"))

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
