"""Installed third-party themes: package validation and local registry."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from bacmap.application.errors import Conflict, NotFound, ValidationFailed
from bacmap.application.theme_css import validate_theme_css
from bacmap.application.themes import ThemeService


def _manifest(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "schema": "bacmap.theme/1",
        "id": "ocean",
        "name": "Ocean",
        "description": "Deep sea",
        "author": "test",
        "version": "1.0.0",
        "color_scheme": "dark",
        "order": 10,
        "swatch": "#005577",
    }
    data.update(overrides)
    return data


def _package(css: str | None = None, manifest: dict[str, object] | None = None) -> bytes:
    css = css or ':root[data-theme="ocean"] { --bg: #001122; color-scheme: dark; }'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("theme.json", json.dumps(manifest or _manifest()))
        archive.writestr("theme.css", css)
    return buf.getvalue()


def test_install_list_read_delete(tmp_path: Path) -> None:
    service = ThemeService(tmp_path)
    info = service.install(_package())
    assert info.id == "ocean"
    assert info.color_scheme == "dark"
    assert [item.id for item in service.list()] == ["ocean"]
    assert "data-theme" in service.read_css("ocean")
    service.delete("ocean")
    assert service.list() == []
    with pytest.raises(NotFound):
        service.read_css("ocean")


def test_duplicate_install_is_conflict(tmp_path: Path) -> None:
    service = ThemeService(tmp_path)
    service.install(_package())
    with pytest.raises(Conflict):
        service.install(_package())


def test_reserved_and_invalid_ids_rejected(tmp_path: Path) -> None:
    service = ThemeService(tmp_path)
    with pytest.raises(ValidationFailed):
        service.install(_package(manifest=_manifest(id="dark")))
    with pytest.raises(ValidationFailed):
        service.install(_package(manifest=_manifest(id="../escape")))


def test_unscoped_selector_rejected() -> None:
    with pytest.raises(ValidationFailed):
        validate_theme_css("body { color: red; }", "ocean")
    with pytest.raises(ValidationFailed):
        validate_theme_css(':not([data-theme="ocean"]) { color: red; }', "ocean")


def test_data_url_in_quoted_url_is_allowed() -> None:
    validate_theme_css(
        ':root[data-theme="ocean"] { '
        'background: url("data:image/svg+xml;base64,PHN2Zy8+"); }',
        "ocean",
    )


def test_external_resources_rejected() -> None:
    for css in (
        ':root[data-theme="ocean"] { background: url(https://example.test/x.png); }',
        '@import url(https://example.test/x.css);',
        ':root[data-theme="ocean"] { color: expression(alert(1)); }',
        ':root[data-theme="ocean"] { background: image-set("https://example.test/x.png"); }',
    ):
        with pytest.raises(ValidationFailed):
            validate_theme_css(css, "ocean")


def test_package_with_extra_file_rejected(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("theme.json", json.dumps(_manifest()))
        archive.writestr("theme.css", ':root[data-theme="ocean"] { color: red; }')
        archive.writestr("payload.sh", "echo nope")
    with pytest.raises(ValidationFailed):
        ThemeService(tmp_path).install(buf.getvalue())
