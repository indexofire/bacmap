"""bacmap Web 应用（ADR-14）。

FastAPI 托管 Vue 3 控制台（静态产物）、JSON API `/api/v1`、登录/认证与样本 HTML 报告。
旧 Jinja 任务台已移除，旧路径 307 重定向到 `/console/...`；高级研究写操作暂留 Jinja。
路由一律同步 def——引擎的 DBOS 同步 API 不得在事件循环内调用
（retrieve_workflow 会 RuntimeError），FastAPI 把同步路由放线程池执行。
create_app(engine) 与 build_server(engine) 同构——引擎注入，测试可换。
"""

from __future__ import annotations

import logging
import mimetypes
import secrets
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask

from bacmap.interfaces._security import SecurityHeadersMiddleware, consteq
from bacmap.interfaces.views import report_path
from bacmap.interfaces.web.auth import (
    CSRF_COOKIE,
    LOGIN_PATH,
    SESSION_COOKIE,
    HostAllowlistMiddleware,
    WebAuthConfig,
    WebAuthMiddleware,
    clear_login_failures,
    issue_session,
    login_failure_key,
    login_try_begin,
    revoke_principal_session,
    safe_next,
    verify_csrf,
    web_allowed_hosts,
)
from bacmap.interfaces.web.static import STATIC_DIR
from bacmap.store.users import UserService
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tools._common import _validate_sample_id

mimetypes.add_type("font/woff2", ".woff2")


class _Templates(Jinja2Templates):
    """注入 CSRF 令牌与鉴权模式（表单隐藏字段、登出入口用）。"""

    def TemplateResponse(
        self,
        request: Request,
        name: str,
        context: dict[str, Any] | None = None,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        background: BackgroundTask | None = None,
    ) -> Any:
        ctx = dict(context or {})
        ctx.setdefault("csrf", request.cookies.get(CSRF_COOKIE, ""))
        cfg = getattr(request.app.state, "web_auth", None)
        ctx.setdefault("auth_mode", cfg.mode if cfg else "bearer")
        ctx.setdefault("auth_enabled", bool(cfg and cfg.enabled))
        return super().TemplateResponse(
            request,
            name,
            ctx,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
            background=background,
        )


_TEMPLATES = _Templates(directory=str(Path(__file__).parent / "templates"))

logger = logging.getLogger(__name__)

# 报告模板版本标记：旧模板生成的 HTML 在首次访问时原地重渲染。
_REPORT_MARKER = b'name="bacmap-report" content="15"'

# 内嵌模式（控制台 iframe）：隐藏报告自带的返回链接，避免 iframe 里再套控制台。
_REPORT_EMBED_STYLE = (
    "<style>"
    'html[data-report-embed="1"] .report-nav__back,'
    'html[data-report-embed="1"] .pagehead__actions a[href^="/console/"]{display:none}'
    'html[data-report-embed="1"] .report-layout{padding:12px}'
    "</style>"
)
_REPORT_LOCKS_GUARD = threading.Lock()
_REPORT_PATH_LOCKS: dict[str, tuple[threading.Lock, int]] = {}
_PRELIM_RESULTS_DIR_LOCK = threading.Lock()


@contextmanager
def _acquire_report_lock(target: Path, *, blocking: bool) -> Iterator[bool]:
    """Per-report-path lock with refcounted cleanup (no cross-sample blocking or growth)."""
    key = str(target.resolve(strict=False))
    with _REPORT_LOCKS_GUARD:
        entry = _REPORT_PATH_LOCKS.get(key)
        if entry is None:
            lock = threading.Lock()
            _REPORT_PATH_LOCKS[key] = (lock, 1)
        else:
            lock, refs = entry
            _REPORT_PATH_LOCKS[key] = (lock, refs + 1)
    acquired = False
    try:
        acquired = lock.acquire(blocking=blocking)
        yield acquired
    finally:
        if acquired:
            lock.release()
        with _REPORT_LOCKS_GUARD:
            cur = _REPORT_PATH_LOCKS.get(key)
            if cur is not None:
                cur_lock, cur_refs = cur
                if cur_refs <= 1:
                    _REPORT_PATH_LOCKS.pop(key, None)
                else:
                    _REPORT_PATH_LOCKS[key] = (cur_lock, cur_refs - 1)


def _report_is_current(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return _REPORT_MARKER in fh.read(4096)
    except OSError:
        return False


def _ensure_current_report(engine: DbosTaskEngine, sample_id: str, path: Path) -> None:
    """把旧版报告升级为当前 FOLIO 模板（有 summary 才重渲染）。

    只读请求触发一次幂等写入；已有旧文件时非阻塞让路保持可读，目标文件尚不存在
    时按样本路径阻塞等待，避免并发首访产生误报 404。
    """
    if not _safe_results_path(engine, path) or _report_is_current(path):
        return
    summary = path.parent / f"{sample_id}_summary.json"
    if not _safe_results_path(engine, summary) or not summary.is_file():
        return
    blocking = not path.is_file()
    with _acquire_report_lock(path, blocking=blocking) as acquired:
        if not acquired:
            return  # 另一个请求正在升级已有旧报告；先返回现有可读文件
        try:
            if _report_is_current(path):
                return
            from bacmap.tools.pipeline import generate_report

            out = generate_report(
                {"sample_id": sample_id, "results_dir": str(Path(engine.home) / "results")}
            )
            if not _report_is_current(path):
                logger.warning("报告重渲染未生效 sample=%s out=%s", sample_id, out[:300])
        except Exception:
            logger.warning("报告重渲染失败 sample=%s", sample_id, exc_info=True)



def _safe_results_path(engine: DbosTaskEngine, candidate: Path) -> bool:
    """Ensure candidate stays inside results/, allowing only latest-run sample aliases.

    Production results live under ``results/runs/<task_id>/<sample_id>/...`` with
    ``results/<sample_id>`` as a relative symlink into ``results/runs/`` (v1.8.1).
    Only that top-level sample alias may be a symlink, and only when its resolved
    target stays strictly inside ``results/runs/`` with no further symlink hops.
    """
    probe = Path(engine.home) / "results"
    if probe.is_symlink():
        return False
    results_dir = probe.resolve()
    try:
        rel = candidate.relative_to(probe)
    except ValueError:
        return False
    if not rel.parts:
        return False

    cur = probe
    used_run_alias = False
    runs_probe = probe / "runs"
    runs_dir = runs_probe.resolve()
    for idx, part in enumerate(rel.parts):
        cur = cur / part
        if not cur.is_symlink():
            continue
        if idx != 0 or runs_probe.is_symlink():
            return False
        try:
            target = cur.resolve()
        except (OSError, RuntimeError):
            return False
        if not target.is_relative_to(runs_dir) or target == runs_dir:
            return False
        # Ensure no intermediate directory inside results/runs/ is itself a symlink.
        target_rel = target.relative_to(runs_dir)
        run_cur = runs_probe
        for seg in target_rel.parts:
            run_cur = run_cur / seg
            if run_cur.is_symlink():
                return False
        cur = target
        used_run_alias = True

    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return False
    if used_run_alias and not resolved.is_relative_to(runs_dir):
        return False
    return resolved.is_relative_to(results_dir)


def _ensure_prelim_report(engine: DbosTaskEngine, sample_id: str) -> Path | None:
    """从 prelim summary 按需生成初步报告 HTML（幂等缓存；无 prelim 返回 None）。"""
    base = Path(engine.home) / "results" / sample_id / "report"
    prelim_html = base / f"{sample_id}_report.prelim.html"
    prelim_summary = base / f"{sample_id}_summary.prelim.json"
    if not _safe_results_path(engine, prelim_summary) or not _safe_results_path(
        engine, prelim_html
    ):
        return None
    if not prelim_summary.is_file():
        return None
    if prelim_html.is_file():
        return prelim_html
    with _acquire_report_lock(prelim_html, blocking=True) as acquired:
        if not acquired:
            return prelim_html if prelim_html.is_file() else None
        try:
            if prelim_html.is_file():
                return prelim_html
            import json as _json

            import bacmap.tools._scripts.generate_report as gen_report
            from bacmap.core.verify.deterministic_verifier import DeterministicVerifier

            summary = _json.loads(prelim_summary.read_text(encoding="utf-8"))
            verification = DeterministicVerifier().verify_all(summary)
            results_dir = (Path(engine.home) / "results").resolve()
            with _PRELIM_RESULTS_DIR_LOCK:
                prev_results_dir = gen_report.RESULTS_DIR
                gen_report.RESULTS_DIR = results_dir
                try:
                    gen_report.generate_html(
                        sample_id, summary, verification, prelim_html
                    )
                finally:
                    gen_report.RESULTS_DIR = prev_results_dir
            return prelim_html
        except Exception:
            logger.warning("prelim 报告生成失败 sample=%s", sample_id, exc_info=True)
            return None


def _build_auth_routes(app: FastAPI, cfg: WebAuthConfig) -> None:
    """登录/登出（cookie 模式登录；bearer/未启用模式给说明页）。"""

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/") -> Response:
        # 始终渲染（不重定向）：cookie 模式给登录表单；bearer/未启用模式给说明页。
        # 旧实现在非 cookie 模式 303 回首页，与中间件"HTML→/login"形成死循环（v1.4.25 修复）。
        # accounts/personal 使用 Vue 登录页（用户名密码 / 个人访问密钥），
        # 表单令牌页不适用，统一指到 /console/login，避免第二个分歧登录实现。
        if cfg.enabled and (cfg.accounts or cfg.personal):
            target = safe_next(next)
            return RedirectResponse(
                f"{LOGIN_PATH}?next={quote(target, safe='/')}", status_code=303
            )
        return _TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {
                "next": safe_next(next),
                "error": None,
                "mode": cfg.mode if cfg.enabled else "disabled",
            },
        )

    @app.post("/login", response_class=HTMLResponse)
    def login_submit(
        request: Request, token: str = Form(...), next: str = Form("/")
    ) -> Response:
        if cfg.enabled and (cfg.accounts or cfg.personal):
            target = safe_next(next)
            return RedirectResponse(
                f"{LOGIN_PATH}?next={quote(target, safe='/')}", status_code=303
            )
        if not (cfg.enabled and cfg.mode == "cookie"):
            return RedirectResponse("/", status_code=303)
        from bacmap.interfaces.web.auth import is_same_origin

        if not is_same_origin(request):
            raise HTTPException(403, "cross-origin login rejected")
        key = login_failure_key(request, "cookie-token")
        if not login_try_begin(key):
            raise HTTPException(429, "too many failed logins; try again later")
        if not consteq(token, cfg.token):
            # 原子 try_begin 已把本次失败计入窗口；成功时 clear 再清零。
            return _TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {
                    "next": safe_next(next),
                    "error": "令牌不正确",
                    "mode": cfg.mode,
                },
                status_code=401,
            )
        clear_login_failures(key)
        resp = RedirectResponse(safe_next(next), status_code=303)
        resp.set_cookie(
            SESSION_COOKIE, issue_session(cfg.secret, cfg.ttl_s), **cfg.session_cookie_kwargs()
        )
        resp.set_cookie(
            CSRF_COOKIE, secrets.token_urlsafe(24), **cfg.csrf_cookie_kwargs()
        )
        return resp

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form("")) -> RedirectResponse:
        # 登出也过 CSRF（bearer 模式放行）：跨站不得强制登出用户（骚扰面）。
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        # 账号/个人模式的 cookie 会话有服务端状态：表单登出同样必须撤销会话，
        # 否则被登出的令牌在 TTL 内仍可重放（v1.10.x P1 审计）。
        revoke_principal_session(request)
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/")
        resp.delete_cookie(CSRF_COOKIE, path="/")
        return resp


def _render_themed_report(
    home: Path,
    request: Request,
    path: Path,
    *,
    theme: str,
    embed: int,
    headers: dict[str, str],
) -> Response | None:
    """Inject a built-in or installed theme into a standalone report.

    Reports are self-contained HTML under a sandbox CSP; installed theme CSS
    must be embedded instead of linked.  Built-in dark uses the original file
    untouched.
    """
    from bacmap.application.themes import ThemeService

    service = ThemeService(home)
    installed = {item.id for item in service.list()}
    valid = {"dark", "light", "gray", "mist"} | installed
    if theme not in valid:
        cookie_theme = request.cookies.get("bacmap-theme", "")
        theme = cookie_theme if cookie_theme in valid else "dark"
    installed_theme = service.get(theme) if theme in installed else None
    if theme in {"light", "gray", "mist"} or embed or installed_theme is not None:
        html = path.read_text(encoding="utf-8")
        attrs: list[str] = []
        if theme in {"light", "gray", "mist"}:
            attrs.append(f'data-report-theme="{theme}"')
        if installed_theme is not None:
            attrs.extend(
                [
                    f'data-theme="{theme}"',
                    f'data-report-theme="{theme}"',
                    f'style="color-scheme: {installed_theme.color_scheme}"',
                ]
            )
        if embed:
            attrs.append('data-report-embed="1"')
        html = html.replace(
            '<html lang="zh-CN">', f'<html lang="zh-CN" {" ".join(attrs)}>', 1
        )
        if installed_theme is not None:
            css = service.read_css(theme)
            html = html.replace(
                "</head>", f'<style data-theme="{theme}">{css}</style></head>', 1
            )
        if embed:
            html = html.replace("</head>", _REPORT_EMBED_STYLE + "</head>", 1)
        return HTMLResponse(html, headers=headers)
    return None


def _build_sample_routes(app: FastAPI, engine: DbosTaskEngine) -> None:
    """样本 HTML 报告：内嵌到 SPA 样本页，旧深链重定向回面板。"""

    @app.get("/samples/{sample_id}/report")
    def sample_report(
        sample_id: str,
        request: Request,
        download: int = 0,
        embed: int = 0,
        theme: str = "",
    ) -> Response:
        if not _validate_sample_id(sample_id):
            raise HTTPException(400, "非法样本 ID")
        from bacmap.interfaces.web.rbac import can_access_owner
        from bacmap.store.catalog import sample_owner

        if not can_access_owner(request, sample_owner(engine.home, sample_id) or None):
            raise HTTPException(404, "sample not found")
        final_path = report_path(engine, sample_id)
        if not _safe_results_path(engine, final_path):
            raise HTTPException(404, "该样本尚未生成 HTML 报告")
        # v1.10.24 流式首屏：最终报告缺失时——有最终 summary 先按需重渲染，
        # 否则 prelim summary 存在则生成/提供初步报告（注释完成前 web 即可
        # 查看分型与 AMR 结果）。选定产物后统一走下面的 sandbox CSP /
        # 主题注入 / 嵌套控制——prelim 分支此前直接 return 裸 FileResponse，
        # 被外层默认 frame-ancestors 'none' + X-Frame-Options: DENY 拦截，
        # 控制台“完整报告”页签在流式阶段空白（浏览器 framing 策略单测不可见）。
        path = final_path
        if not path.is_file() and not download:
            summary_candidate = path.parent / f"{sample_id}_summary.json"
            if _safe_results_path(engine, summary_candidate) and summary_candidate.is_file():
                _ensure_current_report(engine, sample_id, path)
            if not path.is_file():
                prelim_html = _ensure_prelim_report(engine, sample_id)
                if prelim_html is not None:
                    path = prelim_html
        if not _safe_results_path(engine, path) or not path.is_file():
            raise HTTPException(404, "该样本尚未生成 HTML 报告")
        if path == final_path:
            _ensure_current_report(engine, sample_id, path)
            if not _safe_results_path(engine, path):
                raise HTTPException(404, "该样本尚未生成 HTML 报告")
        # v1.10.29：完整报告是独立页面（自带目录/返回控制台），不再 iframe 嵌入。
        # 直接访问即内联展示；?download=1 仍为附件。
        # 报告是自包含 HTML，用 sandbox CSP 隔离：禁脚本、禁外联、禁同源读取；
        # 只允许同源页面把它嵌入（样本详情的报告页签）。
        csp = (
            "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
            "img-src data:; frame-ancestors 'self'"
        )
        headers = {
            "Content-Security-Policy": csp,
            "X-Frame-Options": "SAMEORIGIN",
            "Content-Disposition": (
                f'attachment; filename="{sample_id}_report.html"'
                if download
                else f'inline; filename="{sample_id}_report.html"'
            ),
        }
        themed = _render_themed_report(
            engine.home,
            request,
            path,
            theme=theme,
            embed=embed,
            headers=headers,
        )
        if themed is not None:
            return themed
        return FileResponse(
            path,
            media_type="text/html",
            content_disposition_type="attachment" if download else "inline",
            headers=headers,
        )


def _build_redirect_routes(app: FastAPI) -> None:  # noqa: C901
    """旧 HTML 路径 → Vue SPA 客户端路由（保留书签，不再渲染旧模板）。"""

    def _q(request: Request) -> str:
        return f"?{request.url.query}" if request.url.query else ""

    @app.get("/legacy", include_in_schema=False)
    def legacy_redirect() -> RedirectResponse:
        return RedirectResponse("/console/", status_code=307)

    @app.get("/tasks", include_in_schema=False)
    def tasks_redirect() -> RedirectResponse:
        return RedirectResponse("/console/tasks", status_code=307)

    @app.get("/tasks/{task_id}", include_in_schema=False)
    def task_redirect(task_id: str, request: Request) -> RedirectResponse:
        return RedirectResponse(f"/console/tasks/{task_id}{_q(request)}", status_code=307)

    @app.get("/tasks/{task_id}/fragment", include_in_schema=False)
    def task_fragment_redirect(task_id: str) -> RedirectResponse:
        return RedirectResponse(f"/console/tasks/{task_id}", status_code=307)

    @app.get("/plans", include_in_schema=False)
    def plans_redirect() -> RedirectResponse:
        return RedirectResponse("/console/plans", status_code=307)

    @app.get("/plans/{plan_id}", include_in_schema=False)
    def plan_redirect(plan_id: str, request: Request) -> RedirectResponse:
        return RedirectResponse(f"/console/plans/{plan_id}{_q(request)}", status_code=307)

    @app.get("/records", include_in_schema=False)
    def records_redirect() -> RedirectResponse:
        return RedirectResponse("/console/records", status_code=307)

    @app.get("/runs", include_in_schema=False)
    def runs_redirect() -> RedirectResponse:
        return RedirectResponse("/console/runs", status_code=307)

    @app.get("/runs/{run_id}", include_in_schema=False)
    def run_redirect(run_id: str, request: Request) -> RedirectResponse:
        return RedirectResponse(f"/console/runs/{run_id}{_q(request)}", status_code=307)

    @app.get("/gom", include_in_schema=False)
    def gom_redirect() -> RedirectResponse:
        return RedirectResponse("/console/gom", status_code=307)

    @app.get("/gom/{object_id}", include_in_schema=False)
    def gom_object_redirect(object_id: str, request: Request) -> RedirectResponse:
        return RedirectResponse(f"/console/gom/{object_id}{_q(request)}", status_code=307)

    @app.get("/samples", include_in_schema=False)
    def samples_redirect() -> RedirectResponse:
        return RedirectResponse("/console/samples", status_code=307)

    @app.get("/samples/{sample_id}", include_in_schema=False)
    def sample_redirect(sample_id: str) -> RedirectResponse:
        return RedirectResponse(f"/console/samples/{sample_id}", status_code=307)

    @app.get("/search", include_in_schema=False)
    def search_redirect(request: Request) -> RedirectResponse:
        return RedirectResponse(f"/console/search{_q(request)}", status_code=307)

    @app.get("/overview", include_in_schema=False)
    def overview_redirect() -> RedirectResponse:
        return RedirectResponse("/console/overview", status_code=307)

    # v1.10.62：补齐其余控制台页面的旧路径——此前只有 tasks/plans/runs/gom/
    # samples/search/overview 有重定向，`/specimens`、`/isolates`、`/imports`、
    # `/species`、`/chat`、`/admin/users` 直接抛 404 JSON（同一产品里两种深链
    # 行为，复制粘贴链接的人会看到裸 JSON）。`/research` 不在此列：它仍是旧
    # Jinja 研究工具的挂载点，由 `_build_research_routes` 提供页面。
    def _console_prefix_redirect(prefix: str) -> Any:
        def _list(request: Request) -> RedirectResponse:
            return RedirectResponse(f"/console/{prefix}{_q(request)}", status_code=307)

        def _detail(request: Request, rest: str) -> RedirectResponse:
            return RedirectResponse(f"/console/{prefix}/{rest}{_q(request)}", status_code=307)

        app.add_api_route(f"/{prefix}", _list, methods=["GET"], include_in_schema=False)
        app.add_api_route(
            f"/{prefix}/{{rest:path}}",
            _detail,
            methods=["GET"],
            include_in_schema=False,
        )

    for _prefix in (
        "specimens",
        "isolates",
        "imports",
        "species",
        "chat",
        "admin/users",
    ):
        _console_prefix_redirect(_prefix)


def _mount_console(app: FastAPI) -> None:
    """挂载 Vue 3 SPA 控制台（构建产物在 static/console；无 Node 运行时）。

    - `/console/assets/*` 走 StaticFiles（构建产物带内容哈希，可缓存）；
    - 其余 `/console/<path>`：先看构建产物根下是否有该真实文件（`theme-init.js`、
      `favicon.svg` 等），有则按文件自身 MIME 返回；否则回退 `index.html`
      交给前端路由。此前一律返回 index.html，会把 JS 当 `text/html` 发出去，
      被 `X-Content-Type-Options: nosniff` 拒绝执行（首屏主题不生效）。
    """
    # v1.10.24：SPA 资源经 /console/assets/ 可达（<base href="/console/"> 的
    # 相对路径解析正确；否则 catch-all 返回 HTML 导致 MIME type 错误）。
    # 构建产物带内容哈希：可以长缓存；但 SPA 壳（index.html、theme-init.js）
    # 必须每次复验，否则升级后浏览器继续用旧壳引用已删除的 chunk（白屏）。
    console_dir = STATIC_DIR / "console"
    console_assets = console_dir / "assets"
    if console_assets.is_dir():

        class _ImmutableAssets(StaticFiles):
            async def get_response(self, path: str, scope: Any) -> Response:
                response = await super().get_response(path, scope)
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                return response

        app.mount(
            "/console/assets",
            _ImmutableAssets(directory=console_assets),
            name="console-assets",
        )

    console_index = console_dir / "index.html"
    console_dir_resolved = console_dir.resolve()
    shell_headers = {"Cache-Control": "no-cache, must-revalidate"}

    @app.get("/console", response_class=HTMLResponse, include_in_schema=False)
    def console_root() -> Response:
        return RedirectResponse("/console/", status_code=307)

    @app.get("/console/{path:path}", response_class=HTMLResponse, include_in_schema=False)
    def console(path: str = "") -> FileResponse:
        if not console_index.is_file():
            raise HTTPException(
                503,
                "前端尚未构建：在仓库根目录运行 `pixi run -e web web-build`",
            )
        # 只放行 console 目录内的文件；路径穿越（../、%2f）一律回退到 index.html。
        if path:
            candidate = (console_dir / path).resolve()
            if candidate.is_file() and candidate.is_relative_to(console_dir_resolved):
                return FileResponse(candidate, headers=shell_headers)
        return FileResponse(console_index, headers=shell_headers)


def create_app(
    engine: DbosTaskEngine, auth_token: str | None = None, host: str = "127.0.0.1"
) -> FastAPI:
    """组装 Web 应用：中间件/静态 + 六组页面路由 + /api/v1。

    页面组：auth / sample / task / plan / record / evidence（运行记录与 GOM）。
    """
    app = FastAPI(title="bacmap", docs_url=None, redoc_url=None)
    cfg = WebAuthConfig.from_env(auth_token)
    user_db = Path(engine.home) / "data" / "bacmap.sqlite"

    def _users_factory() -> UserService:
        return UserService(user_db)

    # v1.10.24 智能体对话嵌入：读 [[web.agent_embed]]，origin 进 CSP frame-src。
    from bacmap.config import config_path as _active_config_path
    from bacmap.interfaces.web.agent_embed import load_agent_embeds

    agent_embeds = load_agent_embeds(_active_config_path(engine.home))
    app.state.agent_embeds = agent_embeds
    # v1.10.x P1：Web 控制台对话（[web.chat]；默认 off，不在能力面暴露）。
    from bacmap.agent.chat.config import load_chat_config

    app.state.chat_config = load_chat_config(_active_config_path(engine.home))
    app.state.web_auth = cfg
    app.state.users_factory = _users_factory
    app.state.engine = engine
    # v1.10.30：周期进度 + 智能体回调投递（Web 进程通常承载长任务）。
    from bacmap.tasks.notifier import start as start_task_notifier

    app.state.task_notifier = start_task_notifier(engine.home)
    # v1.10.75：分析/记录任务成功后，对研究热点查询器做增量匹配。
    from bacmap.interfaces.web.hotspot_watch import start as start_hotspot_watcher

    app.state.hotspot_watcher = start_hotspot_watcher(Path(engine.home))
    chat_cfg = app.state.chat_config
    if chat_cfg.enabled and chat_cfg.builtin.auto_interpret_milestones:
        # 里程碑自动解读：任务成功后对链接会话做一次后台简短解读（仅 builtin 后端，
        # external 进程不在无人值守时唤起；去重防重试，见 agent.chat.auto_interpret）。
        from bacmap.agent.chat.auto_interpret import start_auto_interpreter

        def _orch_factory() -> Any:
            from bacmap.agent.chat.service import ChatOrchestrator
            from bacmap.interfaces.web.chat import _builtin_backend

            return ChatOrchestrator(
                Path(engine.home),
                engine,
                chat_cfg,
                builtin_backend_factory=lambda: _builtin_backend(
                    engine, chat_cfg, web_auth_enabled=cfg.enabled
                ),
            )

        app.state.chat_auto_interpreter = start_auto_interpreter(engine.home, _orch_factory)
    if cfg.enabled:
        # ADR-14/v1.4.15：bearer（API）与 cookie（浏览器）双通道；cookie 模式配 CSRF。
        # accounts/personal 模式额外按会话/个人令牌解析主体（v1.10.x）。
        app.add_middleware(
            WebAuthMiddleware,
            cfg=cfg,
            users_factory=_users_factory if (cfg.accounts or cfg.personal) else None,
        )
    # DNS rebinding 防护：任何模式都校验 Host（位于鉴权外层、安全头内层）。
    allowed_hosts = web_allowed_hosts(host, allow_any=cfg.enabled)
    if allowed_hosts is not None:
        app.add_middleware(HostAllowlistMiddleware, allowed_hosts=allowed_hosts)
    # 安全响应头（含 CSP）：最后加入 → 位于最外层，鉴权 401/303 也带安全头。
    # v1.10.24：配置了智能体嵌入时，其回环 origin 加入 frame-src（default-src
    # 'self' 会拦跨源 iframe；仅放行配置内显式声明的本机地址）。
    # /research 工具页被控制台 iframe 嵌入（LegacyEmbedView）→ 同源 framing。
    _frame_sources = [e.origin for e in agent_embeds if e.origin]
    app.add_middleware(
        SecurityHeadersMiddleware,
        extra_frame_sources=_frame_sources,
        sameorigin_prefixes=("/research",),
    )
    # gvixb 运行时没有内容哈希：浏览器必须每次复验，避免升级后仍执行旧 JS
    # （ETag/Last-Modified 仍在，命中时只返回 304）。
    class _NoCacheStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope: Any) -> Response:
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
            return response

    gvixb_static = STATIC_DIR / "gvixb"
    if gvixb_static.is_dir():
        app.mount(
            "/static/gvixb",
            _NoCacheStaticFiles(directory=gvixb_static),
            name="gvixb-static",
        )
    # gvixb 原始 demo（与上游 index.html/app.js/data.json 同源），页面角落提供入口。
    demo_dir = gvixb_static / "demo"
    if demo_dir.is_dir():
        app.mount(
            "/gvixb/demo",
            _NoCacheStaticFiles(directory=demo_dir, html=True),
            name="gvixb-demo",
        )
    # 静态资源仅本地（CSS/图标/脚本；零外联，ADR-16）
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    _mount_console(app)

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/console/", status_code=307)

    _build_auth_routes(app, cfg)
    _build_sample_routes(app, engine)
    _build_redirect_routes(app)

    from bacmap.interfaces.web.gvixb import build_gvixb_routes

    build_gvixb_routes(app, engine, _TEMPLATES)

    from bacmap.interfaces.web.research import build_research_routes

    build_research_routes(app, engine, _TEMPLATES)

    from bacmap.interfaces.web.api import build_api_routes

    build_api_routes(app, engine)

    async def _shutdown_chat_runtime() -> None:
        from bacmap.agent.chat.external import shutdown_chat_runtime

        try:
            await shutdown_chat_runtime(
                getattr(app.state, "chat_auto_interpreter", None)
            )
        except Exception:
            logger.warning("chat runtime shutdown failed", exc_info=True)
        for attr in ("task_notifier", "hotspot_watcher"):
            worker = getattr(app.state, attr, None)
            if worker is None:
                continue
            try:
                worker.stop()
                worker.join(timeout=2.0)
            except Exception:
                logger.warning("%s shutdown failed", attr, exc_info=True)

    app.router.on_shutdown.append(_shutdown_chat_runtime)
    return app
