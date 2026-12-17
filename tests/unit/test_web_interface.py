"""Web 任务页测试（ADR-14）：列表 / 提交 / 轮询 / 审批签名发布。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.interfaces.web import create_app
from bacmap.store.strain_metadata import StrainMetadataService


def _sal_summary() -> dict:
    return {
        "sample": "SAM-001",
        "steps": {
            "species": {"verdict": "Salmonella"},
            "mlst": "FILE\tSCHEME\tST\taroC\ncontigs\tsalmonella_2\t19\t2",
            "serotype": {"sistr": "Typhimurium"},
            "amr": {"abricate_card": [{"GENE": "blaCTX-M-15"}]},
            "qc": {"after_filtering": {"total_reads": 1000}},
            "dec": {},
        },
    }


class _Proc:
    returncode = 0


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    """v1.10.23：鉴权/CSRF 测试对本地 debug 配置免疫。

    开发机常开 ``[debug] enabled = true``（D4 调试），而 debug 下 Web 完全
    免鉴权（from_env 设计）——不钉死会让本文件所有 401 断言在开发机上
    随环境漂移（真实发生过：gvixb 合入后唯一失败项即此因）。
    """
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


@pytest.fixture
def engine(tmp_path: Path, monkeypatch):
    rep = tmp_path / "results" / "SAM-001" / "report"
    rep.mkdir(parents=True)
    (rep / "SAM-001_summary.json").write_text(json.dumps(_sal_summary()), encoding="utf-8")
    (tmp_path / "data").mkdir(exist_ok=True)
    meta = StrainMetadataService(tmp_path / "data" / "metadata.sqlite")
    meta.upsert(
        "SAM-001",
        {
            "sample_id": "S1",
            "isolation_date": "2025-06-01",
            "province": "Guangdong",
            "city": "Shenzhen",
            "sample_source": "food",
        },
    )
    monkeypatch.setattr(eng, "_run_snakemake", lambda p: _Proc())
    monkeypatch.setattr(eng, "_generate_report_for", lambda s, *a: {"sample_id": s})
    monkeypatch.setattr(eng, "_step_create_run", lambda p: {"run_id": "web-run-1"})
    monkeypatch.setattr(eng, "_step_finish_run", lambda rid, p: None)
    import contextlib

    class _Arb:
        @contextlib.contextmanager
        def heavy_step(self):
            yield

    monkeypatch.setattr(eng, "_memory_arbiter", lambda: _Arb())
    e = eng.DbosTaskEngine(tmp_path)
    yield e
    eng.shutdown_dbos()


@pytest.fixture
def client(engine):
    yield TestClient(create_app(engine)), Path(engine.home)


def _poll_fragment(c: TestClient, tid: str, want: str, timeout_s: float = 30.0) -> str:
    deadline = time.time() + timeout_s
    body = ""
    while time.time() < deadline:
        body = c.get(f"/tasks/{tid}/fragment").text
        if want in body:
            return body
        time.sleep(0.2)
    return body


class TestWebInterface:
    def test_root_redirects_to_vue_console(self, client):
        c, _ = client
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 307
        assert r.headers["location"] == "/console/"
        assert c.get("/console", follow_redirects=False).headers["location"] == "/console/"
        assert c.get("/console/tasks").status_code == 200
        assert c.get("/static/console/index.html").status_code == 200

    def test_console_root_files_keep_their_mime(self, client):
        """构建产物根下的真实文件按自身 MIME 返回，只有 SPA 路由回退到 index.html。

        回归：`/console/theme-init.js` 曾落入 catch-all 以 text/html 返回，被
        `X-Content-Type-Options: nosniff` 拒绝执行（首屏主题不生效）。
        """
        c, _ = client
        js = c.get("/console/theme-init.js")
        assert js.status_code == 200
        assert js.headers["content-type"].startswith("text/javascript")
        assert "localStorage" in js.text  # 文件本体，而不是 SPA 的 index.html
        svg = c.get("/console/favicon.svg")
        assert svg.status_code == 200
        assert svg.headers["content-type"].startswith("image/svg+xml")
        deep = c.get("/console/tasks")
        assert deep.headers["content-type"].startswith("text/html")
        assert '<div id="app">' in deep.text
        # 路径穿越不得读到 console 目录外的文件（回退 index.html）
        trav = c.get("/console/..%2f..%2fAGENTS.md")
        assert trav.headers["content-type"].startswith("text/html")
        assert "AGENTS.md" not in trav.text

    def test_console_shell_revalidates_and_assets_are_immutable(self, client):
        """SPA 壳必须每次复验（升级后旧壳引用已删 chunk → 白屏），
        带内容哈希的 /console/assets/* 才可长缓存。"""
        c, _ = client
        shell = c.get("/console/")
        assert "no-cache" in shell.headers["cache-control"]
        assert "no-cache" in c.get("/console/theme-init.js").headers["cache-control"]
        assets_dir = (
            Path(__file__).resolve().parents[2]
            / "src"
            / "bacmap"
            / "interfaces"
            / "web"
            / "static"
            / "console"
            / "assets"
        )
        asset = next(iter(sorted(assets_dir.glob("*.js"))), None)
        if asset is not None:
            res = c.get(f"/console/assets/{asset.name}")
            assert res.status_code == 200
            assert "immutable" in res.headers["cache-control"]

    def test_legacy_paths_redirect_to_console(self, client):
        c, _ = client
        for old, new in (
            ("/tasks", "/console/tasks"),
            ("/tasks/abc", "/console/tasks/abc"),
            ("/plans", "/console/plans"),
            ("/samples", "/console/samples"),
            ("/runs", "/console/runs"),
            ("/records", "/console/records"),
            ("/gom", "/console/gom"),
            ("/overview", "/console/overview"),
            ("/search?q=SAM", "/console/search?q=SAM"),
            # v1.10.62：此前这些旧路径直接 404 裸 JSON（同一产品两种深链行为）
            ("/specimens", "/console/specimens"),
            ("/specimens/SP-1", "/console/specimens/SP-1"),
            ("/isolates", "/console/isolates"),
            ("/isolates/ISO-1", "/console/isolates/ISO-1"),
            ("/imports", "/console/imports"),
            ("/species", "/console/species"),
            ("/chat", "/console/chat"),
            ("/admin/users", "/console/admin/users"),
        ):
            r = c.get(old, follow_redirects=False)
            assert r.status_code == 307, old
            assert r.headers["location"] == new, old


class TestResultsPages:
    def test_old_sample_detail_redirects_to_console(self, client):
        c, _ = client
        r = c.get("/samples/SAM-001", follow_redirects=False)
        assert r.status_code == 307
        assert r.headers["location"] == "/console/samples/SAM-001"

    def test_report_is_a_standalone_page(self, client):
        """v1.10.29：报告独立成页（自带目录/返回控制台），不再 307 回控制台 iframe。"""
        c, home = client
        rep = home / "results" / "SAM-001" / "report" / "SAM-001_report.html"
        rep.write_text("<html><body>ok</body></html>", encoding="utf-8")
        r = c.get("/samples/SAM-001/report", follow_redirects=False)
        assert r.status_code == 200
        assert "inline" in r.headers.get("content-disposition", "").lower()

    def test_report_light_theme_injected(self, client):
        c, home = client
        rep = home / "results" / "SAM-001" / "report" / "SAM-001_report.html"
        rep.write_text('<html lang="zh-CN"><body>ok</body></html>', encoding="utf-8")
        r = c.get("/samples/SAM-001/report?embed=1&theme=light")
        assert r.status_code == 200
        assert 'data-report-theme="light"' in r.text

    def test_report_gray_theme_injected(self, client):
        c, home = client
        rep = home / "results" / "SAM-001" / "report" / "SAM-001_report.html"
        rep.write_text('<html lang="zh-CN"><body>ok</body></html>', encoding="utf-8")
        r = c.get("/samples/SAM-001/report?embed=1&theme=gray")
        assert r.status_code == 200
        assert 'data-report-theme="gray"' in r.text

    def test_report_theme_follows_console_cookie(self, client):
        """直接打开报告 URL 时跟随控制台主题 cookie；显式 ?theme= 优先。"""
        c, home = client
        rep = home / "results" / "SAM-001" / "report" / "SAM-001_report.html"
        rep.write_text('<html lang="zh-CN"><body>ok</body></html>', encoding="utf-8")
        c.cookies.set("bacmap-theme", "light")
        r = c.get("/samples/SAM-001/report")
        assert r.status_code == 200
        assert 'data-report-theme="light"' in r.text
        overridden = c.get("/samples/SAM-001/report?theme=gray")
        assert 'data-report-theme="gray"' in overridden.text

    def test_report_embed_mode_hides_standalone_chrome(self, client):
        """控制台页签内嵌：注入 embed 标记并隐藏报告自带的返回链接。"""
        c, home = client
        rep = home / "results" / "SAM-001" / "report" / "SAM-001_report.html"
        rep.write_text(
            '<html lang="zh-CN"><head></head><body>ok</body></html>', encoding="utf-8"
        )
        r = c.get("/samples/SAM-001/report?embed=1")
        assert r.status_code == 200
        assert 'data-report-embed="1"' in r.text
        assert 'html[data-report-embed="1"] .report-nav__back' in r.text

    def test_report_file_route_404_when_absent(self, client):
        c, _ = client
        assert c.get("/samples/NOPE/report").status_code == 404

    def test_report_route_rejects_path_traversal(self, client):
        c, _ = client
        assert c.get("/samples/..%2f..%2fetc%2fpasswd/report").status_code in (400, 404)

    def test_sample_detail_rejects_path_traversal(self, client):
        c, _ = client
        r = c.get("/samples/..%2f..%2fetc%2fpasswd", follow_redirects=False)
        assert r.status_code in (400, 404, 307)


class TestWebAuth:
    """ADR-14：配置 token 时局域网访问需鉴权（未配置则本机直通）。"""

    def test_token_enforced(self, engine):
        c = TestClient(create_app(engine, auth_token="tok"))
        assert c.get("/").status_code == 401
        assert c.get("/", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get("/", headers={"Authorization": "Bearer tok"}).status_code == 200

    def test_no_token_means_no_auth(self, engine):
        c = TestClient(create_app(engine))
        assert c.get("/").status_code == 200



class TestListSorting:
    """列表接口都接受 sort/order；未知字段回落到默认列而不是 500。"""

    def _get(self, client, path: str, **params):
        c, _ = client
        r = c.get(path, params=params)
        assert r.status_code == 200, r.text
        return r.json()

    def test_specimens_and_isolates_accept_every_sort_field(self, client):
        for path, fields in (
            ("/api/v1/specimens", ("specimen_id", "species", "n_isolates", "last_analysis")),
            ("/api/v1/isolates", ("isolate_id", "species", "n_libraries", "last_analysis")),
        ):
            for field in fields:
                for order in ("asc", "desc"):
                    body = self._get(client, path, sort=field, order=order)
                    assert "items" in body and "total" in body
            # 未知字段：回落默认列，不报错
            assert "items" in self._get(client, path, sort="; DROP TABLE isolates")

    def test_runs_records_gom_and_imports_accept_sort(self, client):
        for path, fields in (
            ("/api/v1/runs", ("run_id", "started_at", "finished_at")),
            ("/api/v1/records", ("task_id", "state", "created_at")),
            ("/api/v1/gom/objects", ("object_id", "created_at", "object_type")),
            ("/api/v1/imports", ("filename", "status", "created_at")),
        ):
            for field in fields:
                body = self._get(client, path, sort=field, order="asc")
                assert isinstance(body["items"], list)
            assert isinstance(self._get(client, path, sort="nope")["items"], list)

    def test_tasks_page_supports_sort(self, client):
        body = self._get(client, "/api/v1/tasks", sort="state", order="desc")
        assert isinstance(body["items"], list)

class TestAssistantRemoved:
    """v1.6（ADR-21）：Web 内置助手页移除；旧 Jinja 入口不再渲染。"""

    def test_assistant_routes_gone(self, client):
        c, _ = client
        assert c.get("/assistant").status_code == 404
        assert c.post("/assistant", data={"sid": "", "text": "x"}).status_code == 404
        assert c.post("/assistant/execute", data={"sid": "nope"}).status_code == 404
        assert "/assistant" not in c.get("/console/").text
        assert c.get("/legacy", follow_redirects=False).status_code == 307


class TestWebCookieAuth:
    """v1.4.15：浏览器 cookie 会话 + CSRF（BACMAP_WEB_AUTH=cookie）。"""

    def _client(self, engine, monkeypatch) -> TestClient:
        monkeypatch.setenv("BACMAP_WEB_AUTH", "cookie")
        monkeypatch.setenv("BACMAP_WEB_SECRET", "s3cr3t-sign")
        return TestClient(create_app(engine, auth_token="tok"))

    def test_unauthenticated_html_redirects_to_console_login(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        r = c.get("/", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].startswith("/console/login")

    def test_console_login_page_and_assets_are_public(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        page = c.get("/console/login", headers={"accept": "text/html"})
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        # 登录页自身的 JS 资源不能被鉴权拦住（否则 Vue 永远起不来）
        asset = c.get("/console/assets/")
        assert asset.status_code != 401

    def test_auth_status_and_json_login(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        before = c.get("/api/v1/auth/status").json()
        assert before["enabled"] is True
        assert before["mode"] == "cookie"
        assert before["authenticated"] is False
        assert before["operator"] == ""
        assert before["login_url"] == "/console/login"
        assert before["role"] == ""
        assert before["permissions"] == []
        assert c.post("/api/v1/auth/login", json={"token": "nope"}).status_code == 401
        ok = c.post(
            "/api/v1/auth/login",
            json={"token": "tok", "next": "/console/tasks"},
        )
        assert ok.status_code == 200
        assert ok.json()["next"] == "/console/tasks"
        assert "bacmap_session=" in ok.headers.get("set-cookie", "")
        after = c.get("/api/v1/auth/status").json()
        assert after["authenticated"] is True
        assert after["operator"].startswith("operator-")

        csrf = c.cookies.get("bacmap_csrf")
        out = c.post("/api/v1/auth/logout", headers={"x-csrf-token": csrf})
        assert out.status_code == 200
        assert c.get("/api/v1/auth/status").json()["authenticated"] is False

    def test_auth_login_open_redirect_blocked(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        ok = c.post(
            "/api/v1/auth/login",
            json={"token": "tok", "next": "https://evil.example/x"},
        )
        assert ok.json()["next"] == "/console/"

    def test_auth_login_disabled_without_token(self, engine, monkeypatch):
        monkeypatch.delenv("BACMAP_WEB_AUTH", raising=False)
        c = TestClient(create_app(engine))
        status = c.get("/api/v1/auth/status").json()
        assert status["enabled"] is False
        assert status["mode"] == "disabled"
        assert c.post("/api/v1/auth/login", json={"token": "x"}).status_code == 409
        assert c.get("/console/login").status_code == 200

    def test_unauthenticated_xhr_gets_401(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        assert c.get("/tasks/nope/fragment").status_code == 401

    def test_login_sets_httponly_cookies_and_grants_access(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        r = c.post("/login", data={"token": "tok", "next": "/"}, follow_redirects=False)
        assert r.status_code == 303
        set_cookie = r.headers.get("set-cookie", "")
        assert "bacmap_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "samesite=strict" in set_cookie.lower()
        assert "bacmap_csrf=" in set_cookie
        assert c.get("/", headers={"accept": "text/html"}).status_code == 200

    def test_login_wrong_token_401(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        assert c.post("/login", data={"token": "nope", "next": "/"}).status_code == 401

    def test_bearer_still_works_in_cookie_mode(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        assert c.get("/", headers={"Authorization": "Bearer tok"}).status_code == 200

    def test_open_redirect_blocked(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        r = c.post(
            "/login", data={"token": "tok", "next": "https://evil.example"}, follow_redirects=False
        )
        assert r.headers["location"] == "/"

    def test_api_post_without_csrf_forbidden(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        c.post("/login", data={"token": "tok", "next": "/"})
        r = c.post(
            "/api/v1/tasks",
            json={"task_type": "analyze", "samples": ["SAM-001"]},
            headers={"origin": "http://testserver"},
        )
        assert r.status_code == 403

    def test_api_post_with_csrf_ok(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        c.post("/login", data={"token": "tok", "next": "/"})
        csrf = c.cookies.get("bacmap_csrf")
        r = c.post(
            "/api/v1/tasks",
            json={"task_type": "analyze", "samples": ["SAM-001"]},
            headers={"origin": "http://testserver", "x-csrf-token": csrf},
        )
        assert r.status_code == 200

    def test_api_post_cross_origin_rejected(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        c.post("/login", data={"token": "tok", "next": "/"})
        csrf = c.cookies.get("bacmap_csrf")
        r = c.post(
            "/api/v1/tasks",
            json={"task_type": "analyze", "samples": ["SAM-001"]},
            headers={"origin": "http://evil.example", "x-csrf-token": csrf},
        )
        assert r.status_code == 403

    def test_logout_clears_session(self, engine, monkeypatch):
        c = self._client(engine, monkeypatch)
        c.post("/login", data={"token": "tok", "next": "/"})
        csrf = c.cookies.get("bacmap_csrf")
        assert c.post("/logout", data={"csrf": csrf}, follow_redirects=False).status_code == 303
        r = c.get("/", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 303

    def test_logout_requires_csrf(self, engine, monkeypatch):
        """登出也是状态变更 POST：跨站不得强制登出（错误的 csrf → 403）。"""
        c = self._client(engine, monkeypatch)
        c.post("/login", data={"token": "tok", "next": "/"})
        r = c.post("/logout", data={"csrf": "wrong"}, follow_redirects=False)
        assert r.status_code == 403

    def test_expired_session_rejected(self, engine, monkeypatch):
        import time

        from bacmap.interfaces.web.auth import SESSION_COOKIE, _sign

        c = self._client(engine, monkeypatch)
        past = int(time.time()) - 10
        c.cookies.set(SESSION_COOKIE, f"sid.{past}.{_sign('s3cr3t-sign', 'sid', past)}")
        r = c.get("/", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 303


class TestWebHardening:
    """巡检加固：安全头 / 报告下载 / 助手输入边界 / 会话上限。"""

    def test_security_headers_present(self, client):
        c, _ = client
        r = c.get("/")
        csp = r.headers.get("content-security-policy", "")
        assert csp.startswith("default-src 'self'")
        assert "frame-ancestors 'none'" in csp
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"

    def test_security_headers_on_401(self, engine):
        c = TestClient(create_app(engine, auth_token="tok"))
        r = c.get("/")
        assert r.status_code == 401
        assert "content-security-policy" in r.headers

    def test_report_inline_by_default_and_sandboxed(self, client):
        """v0.2.0：报告内嵌 SPA（?embed=1），下载走 ?download=1。"""
        c, home = client
        rep = home / "results" / "SAM-001" / "report" / "SAM-001_report.html"
        rep.write_text("<html><body>ok</body></html>", encoding="utf-8")
        r = c.get("/samples/SAM-001/report?embed=1")
        assert r.status_code == 200
        assert "inline" in r.headers.get("content-disposition", "").lower()
        assert "sandbox" in r.headers.get("content-security-policy", "")
        assert r.headers.get("x-frame-options") == "SAMEORIGIN"
        r2 = c.get("/samples/SAM-001/report?download=1")
        assert "attachment" in r2.headers.get("content-disposition", "")


class TestWebBearerLogin:
    """v1.4.25：bearer 模式下 /login 不再重定向（旧实现与中间件形成死循环）。"""

    def test_login_page_explains_bearer_mode(self, engine, monkeypatch):
        monkeypatch.delenv("BACMAP_WEB_AUTH", raising=False)
        c = TestClient(create_app(engine, auth_token="tok"))
        r = c.get("/login", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 200  # 不是 303
        assert "bearer" in r.text
        assert "BACMAP_WEB_AUTH=cookie" in r.text

    def test_html_navigation_gets_401_with_hint_not_redirect(self, engine, monkeypatch):
        monkeypatch.delenv("BACMAP_WEB_AUTH", raising=False)
        c = TestClient(create_app(engine, auth_token="tok"))
        r = c.get("/", headers={"accept": "text/html"}, follow_redirects=False)
        assert r.status_code == 401
        assert "/login" in r.text  # 给出可操作提示

    def test_api_clients_still_get_plain_401(self, engine, monkeypatch):
        monkeypatch.delenv("BACMAP_WEB_AUTH", raising=False)
        c = TestClient(create_app(engine, auth_token="tok"))
        r = c.get("/tasks/nope/fragment")
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == "Bearer"


class TestWebNoAuthLoginPage:
    """/login 始终可达：未启用鉴权时给出说明，而非静默重定向。"""

    def test_login_page_when_auth_disabled(self, engine):
        c = TestClient(create_app(engine, auth_token=None))
        r = c.get("/login", follow_redirects=False)
        assert r.status_code == 200
        assert "无需登录" in r.text


class TestSampleReportDelivery:
    """报告默认内联查看（sandbox CSP），?download=1 才附件下载。"""

    def _client_with_report(self, engine) -> TestClient:
        rep = Path(engine.home) / "results" / "SAM-001" / "report"
        rep.mkdir(parents=True, exist_ok=True)
        (rep / "SAM-001_report.html").write_text(
            "<!doctype html><html><body><h1>报告</h1></body></html>", encoding="utf-8"
        )
        return TestClient(create_app(engine, auth_token=None))

    def test_inline_by_default_with_sandbox_csp(self, engine):
        c = self._client_with_report(engine)
        r = c.get("/samples/SAM-001/report?embed=1")
        assert r.status_code == 200
        assert "attachment" not in r.headers.get("content-disposition", "").lower()
        assert "inline" in r.headers["content-disposition"].lower()
        csp = r.headers["content-security-policy"]
        assert "sandbox" in csp and "default-src 'none'" in csp
        assert "frame-ancestors 'self'" in csp
        assert r.headers["x-frame-options"] == "SAMEORIGIN"
        assert "报告" in r.text

    def test_legacy_report_regenerated_on_first_view(self, engine, monkeypatch):
        rep = Path(engine.home) / "results" / "SAM-001" / "report"
        rep.mkdir(parents=True, exist_ok=True)
        html = rep / "SAM-001_report.html"
        html.write_text("<html><body>old theme</body></html>", encoding="utf-8")
        (rep / "SAM-001_summary.json").write_text("{}", encoding="utf-8")
        calls: list[dict[str, object]] = []

        def fake_generate(args: dict[str, object]) -> str:
            calls.append(args)
            html.write_text(
                '<html><head><meta name="bacmap-report" content="13"></head>'
                "<body>new theme</body></html>",
                encoding="utf-8",
            )
            return '{"sample_id": "SAM-001"}'

        monkeypatch.setattr("bacmap.tools.pipeline.generate_report", fake_generate)
        c = TestClient(create_app(engine, auth_token=None))
        r = c.get("/samples/SAM-001/report?embed=1")
        assert r.status_code == 200
        assert "new theme" in r.text
        assert calls and str(calls[0]["results_dir"]).endswith("results")
        again = c.get("/samples/SAM-001/report?embed=1")
        assert again.text.count("new theme") == 1
        assert len(calls) == 1  # 标记命中后不再重渲染

    def test_download_flag_forces_attachment(self, engine):
        c = self._client_with_report(engine)
        r = c.get("/samples/SAM-001/report?download=1")
        assert r.status_code == 200
        assert "attachment" in r.headers["content-disposition"].lower()

    def test_old_sample_detail_redirects_to_console(self, engine):
        c = self._client_with_report(engine)
        r = c.get("/samples/SAM-001", follow_redirects=False)
        assert r.status_code == 307
        assert r.headers["location"] == "/console/samples/SAM-001"


class TestWebSelection:
    """v1.10.72：管理员数据库默认值 API。"""

    def test_options_and_update(self, client):
        c, home = client
        c.get("/api/v1/auth/status")
        r = c.get("/api/v1/selection/options")
        assert r.status_code == 200
        payload = r.json()
        assert payload["panels"]["amr"] == ["card"]
        assert payload["panel_groups"]["virulence"]["databases"] == ["vfdb", "victors"]
        assert any(row["name"] == "resfinder" for row in payload["panel_options"])

        headers = {"origin": "http://testserver"}
        csrf = c.cookies.get("bacmap_csrf")
        if csrf:
            headers["x-csrf-token"] = csrf
        r = c.put(
            "/api/v1/selection",
            json={
                "panels": {
                    "virulence": ["vfdb", "victors"],
                    "amr": ["argannot", "resfinder"],
                    "plasmid": ["plasmidfinder"],
                },
                "species": {"SAL": ["sen_sero"]},
            },
            headers=headers,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["panels"]["amr"] == ["argannot", "resfinder"]
        selection_file = home / "config" / "tool_selection.yaml"
        assert selection_file.is_file()
        text = selection_file.read_text(encoding="utf-8")
        assert "panels:" in text
        assert "argannot" in text

    def test_unknown_panel_rejected(self, client):
        c, _ = client
        c.get("/api/v1/auth/status")
        headers = {"origin": "http://testserver"}
        csrf = c.cookies.get("bacmap_csrf")
        if csrf:
            headers["x-csrf-token"] = csrf
        r = c.put(
            "/api/v1/selection",
            json={"panels": {"amr": ["sen_sero"]}},
            headers=headers,
        )
        assert r.status_code == 400

    def test_gside_catalog_hides_all_convenience_group(self, client, monkeypatch):
        monkeypatch.setattr(
            "bacmap.tools.tool_catalog.fetch_gside_catalog",
            lambda **_: {
                "layers": {
                    "all": {"description": "ani + mash", "size": "~310MB"},
                    "ani": {"description": "ANI panel", "size": "~130MB"},
                },
                "modes": {
                    "all": [{"name": "default", "default": True, "ready": False}],
                    "ani": [{"name": "default", "default": True, "ready": True}],
                    "marker": [
                        {"name": "default", "default": True, "ready": True},
                        {"name": "cpin", "default": False, "ready": True},
                    ],
                },
            },
        )
        c, _ = client
        body = c.get("/api/v1/selection/gside").json()
        databases = [row["database"] for row in body["databases"]]
        assert "all" not in databases
        assert databases == ["ani", "marker", "marker:cpin"]

    def test_gside_and_gmlst_catalog_endpoints(self, client):
        c, _ = client
        gside = c.get("/api/v1/selection/gside")
        assert gside.status_code == 200
        assert "databases" in gside.json()
        gmlst = c.get("/api/v1/selection/gmlst")
        assert gmlst.status_code == 200
        assert "schemes" in gmlst.json()

    def test_status_endpoint_reflects_catalog(self, client):
        c, _ = client
        r = c.get("/api/v1/selection/status")
        assert r.status_code == 200
        payload = r.json()
        assert "databases" in payload
        assert "installs" in payload
        assert isinstance(payload["catalog_available"], bool)

    def test_install_endpoint_starts_job(self, client, monkeypatch):
        from types import SimpleNamespace

        from bacmap.interfaces.web.databases import DatabaseInstallService

        monkeypatch.setattr(
            "bacmap.tools.tool_catalog.fetch_gspec_catalog",
            lambda **_: {"resfinder": SimpleNamespace(installed=False)},
        )
        monkeypatch.setattr(
            DatabaseInstallService,
            "start",
            lambda self, name: {
                "name": name,
                "state": "queued",
                "started_at": "",
                "finished_at": "",
                "message": "",
                "returncode": None,
                "output": "",
            },
        )
        c, _ = client
        headers = {"origin": "http://testserver"}
        csrf = c.cookies.get("bacmap_csrf")
        if csrf:
            headers["x-csrf-token"] = csrf
        r = c.post(
            "/api/v1/selection/databases/resfinder/install",
            headers=headers,
        )
        assert r.status_code == 202, r.text
        assert r.json()["state"] == "queued"

    def test_update_endpoints_start_update_jobs(self, client, monkeypatch):
        from types import SimpleNamespace

        from bacmap.core.tool_selection_validate import GmlstScheme
        from bacmap.interfaces.web.databases import DatabaseInstallService

        calls: list[tuple[str, str, str]] = []

        def fake_start(self, name: str, tool: str = "gspec", action: str = "install"):
            calls.append((name, tool, action))
            return {
                "name": name,
                "tool": tool,
                "action": action,
                "state": "queued",
                "started_at": "",
                "finished_at": "",
                "message": "",
                "returncode": None,
                "output": "",
            }

        monkeypatch.setattr(DatabaseInstallService, "start", fake_start)
        monkeypatch.setattr(
            "bacmap.tools.tool_catalog.fetch_gspec_catalog",
            lambda **_: {"resfinder": SimpleNamespace(installed=True)},
        )
        monkeypatch.setattr(
            "bacmap.tools.tool_catalog.fetch_gmlst_schemes",
            lambda **_: {
                "ecoli_1": GmlstScheme(
                    name="ecoli_1", scheme_type="mlst", downloaded=True
                )
            },
        )
        monkeypatch.setattr(
            "bacmap.tools.tool_catalog.fetch_gside_catalog",
            lambda **_: {
                "layers": {},
                "modes": {
                    "marker": [{"name": "default", "default": True, "ready": True}],
                },
            },
        )
        c, _ = client
        headers = {"origin": "http://testserver"}
        csrf = c.cookies.get("bacmap_csrf")
        if csrf:
            headers["x-csrf-token"] = csrf
        for path in (
            "/api/v1/selection/databases/resfinder/update",
            "/api/v1/selection/gside/marker/update",
            "/api/v1/selection/gmlst/ecoli_1/update",
        ):
            response = c.post(path, headers=headers)
            assert response.status_code == 202, (path, response.text)
            assert response.json()["action"] == "update"
        assert calls == [
            ("resfinder", "gspec", "update"),
            ("marker", "gside", "update"),
            ("ecoli_1", "gmlst", "update"),
        ]
