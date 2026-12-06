"""Theme API: local package install/list/css/delete and admin gating."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from bacmap.interfaces.web.themes import build_theme_routes


def _package() -> bytes:
    manifest = {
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
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("theme.json", json.dumps(manifest))
        archive.writestr(
            "theme.css",
            ':root[data-theme="ocean"] { --bg: #001122; color-scheme: dark; }',
        )
    return buf.getvalue()


def _client(tmp_path: Path, *, accounts: bool = False) -> TestClient:
    app = FastAPI()
    app.state.web_auth = SimpleNamespace(accounts=accounts, personal=False, enabled=False, mode="disabled")
    app.state.engine = SimpleNamespace(home=tmp_path)
    router = APIRouter(prefix="/api/v1")
    build_theme_routes(router, app.state.engine)
    app.include_router(router)
    return TestClient(app)


def test_theme_api_install_list_css_delete(tmp_path: Path) -> None:
    client = _client(tmp_path)
    response = client.post(
        "/api/v1/themes",
        files={"file": ("ocean.zip", _package(), "application/zip")},
    )
    assert response.status_code == 200, response.text
    assert response.json()["id"] == "ocean"
    assert client.get("/api/v1/themes").json()["items"][0]["id"] == "ocean"
    css = client.get("/api/v1/themes/ocean/theme.css")
    assert css.status_code == 200
    assert "data-theme" in css.text
    assert client.delete("/api/v1/themes/ocean").json() == {"deleted": True}
    assert client.get("/api/v1/themes").json() == {"items": []}


def test_theme_install_requires_admin_in_accounts_mode(tmp_path: Path) -> None:
    client = _client(tmp_path, accounts=True)
    response = client.post(
        "/api/v1/themes",
        files={"file": ("ocean.zip", _package(), "application/zip")},
    )
    assert response.status_code == 401


def test_installed_theme_is_embedded_into_report(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from bacmap.application.themes import ThemeService
    from bacmap.interfaces.web.app import _render_themed_report

    ThemeService(tmp_path).install(_package())
    report = tmp_path / "sample_report.html"
    report.write_text(
        '<html lang="zh-CN"><head></head><body>ok</body></html>', encoding="utf-8"
    )
    response = _render_themed_report(
        tmp_path,
        SimpleNamespace(cookies={}),
        report,
        theme="ocean",
        embed=0,
        headers={},
    )
    assert response is not None
    body = response.body.decode()
    assert 'data-theme="ocean"' in body
    assert 'data-report-theme="ocean"' in body
    assert "--bg: #001122" in body
