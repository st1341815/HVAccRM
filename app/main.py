"""FastAPI 入口：中间件、路由注册、异常处理、健康检查。"""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, errors, permissions
from .auth import NotAuthenticated, load_user, router as auth_router
from .bootstrap import configure_logging, ensure_fts, run_migrations, seed_admin, seed_stages
from .config import get_settings, set_timezone
from .db import healthcheck, session_scope
from .routers import (
    admin,
    accounting,
    cases,
    contracts,
    costs,
    customers,
    dashboard,
    mobile,
    payments,
    photos,
    projects,
    reports,
    tasks,
    ui,
    wxmp,
)
from .scheduler import start_scheduler, stop_scheduler
from .templating import flash_cookie_name, render, set_request_secure

log = logging.getLogger("crm.main")
settings = get_settings()

_BASE_EXEMPT = ("/static", "/login", "/logout", "/health", "/favicon.ico", "/manifest.webmanifest", "/service-worker.js", "/offline.html", "/cases/share", "/robots.txt",
                "/api/mobile")
# API 文档默认只在显式开启时暴露（公开仓库 + 公网实例不该让任何人拉到完整接口清单）
_DOCS_EXEMPT = ("/api/docs", "/api/openapi.json", "/redoc") if settings.api_docs else ()
EXEMPT_PREFIXES = _BASE_EXEMPT + _DOCS_EXEMPT
PASSWORD_CHANGE_PATHS = ("/account", "/account/password", "/logout")


def _is_https(request: Request) -> bool:
    """判定「客户端到反代这一跳」是否为 https（反代终止 TLS 时靠 X-Forwarded-Proto）。"""
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto in ("https", "wss"):
        return True
    if proto in ("http", "ws"):
        return False
    return str(request.url.scheme) == "https"


def _apply_security_headers(response: Response, *, secure: bool, path: str) -> Response:
    """统一补齐安全响应头。

    抽成函数是必须的：中间件里有**两个出口**——安全入口（门牌）拦截时在这里直接
    结束请求，放行时在 `call_next` 之后收尾。两个出口给出的头必须完全一样，
    否则「被门牌挡住」和「真的没这个页面」就能靠 `Strict-Transport-Security`
    这类头的有无被区分开。
    """
    if path.startswith("/static"):
        return response
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    hsts = int(get_settings().hsts_max_age or 0)
    if hsts > 0 and secure:
        response.headers.setdefault("Strict-Transport-Security", f"max-age={hsts}")
    # 动态 HTML 一律不缓存。线上出过「电脑上有按钮、手机上却没有」的反馈，
    # 排查下来服务端输出没问题、CSS 也没隐藏 —— 那就是浏览器/PWA 拿了旧页面。
    # 后台每个页面都是实时数据 + 角色权限，缓存没有任何收益，只有幽灵 bug。
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers.setdefault("Cache-Control", "no-store, must-revalidate")
    return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    s = get_settings()
    set_timezone(s.tz)
    s.ensure_dirs()
    log.info("启动 %s（%s）v%s（%s）", s.app_name, s.app_name_en, __version__, s.database_url)
    backend = run_migrations()
    ensure_fts()
    seed_stages()
    seed_admin()
    log.info("数据库初始化完成（迁移方式：%s）", backend)
    # 权限矩阵的自定义覆盖读进进程缓存（uvicorn --workers 1，单进程安全）
    with session_scope() as _db:
        custom = permissions.load_overrides(_db)
    if custom:
        log.info("权限矩阵：%s 使用自定义权限", "、".join(sorted(custom)))
    start_scheduler()
    try:
        yield
    finally:
        stop_scheduler()
        log.info("已停止定时任务")


app = FastAPI(
    title="HVAccRM · 暖通空调客户管理系统",
    version=__version__,
    lifespan=lifespan,
    docs_url="/api/docs" if settings.api_docs else None,
    redoc_url="/redoc" if settings.api_docs else None,
    openapi_url="/api/openapi.json" if settings.api_docs else None,
)

static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


def _verify_file_path(name: str) -> Path | None:
    """查找域名所有权验证文件（单段 .txt），返回真实路径或 None。

    查找顺序：镜像内 `app/static/` → 数据卷 `data/verify/`。

    为什么要有第二个位置：腾讯云/微信/ICP 备案这类平台会**周期性下发新的验证文件**
    （文件名和内容每次都变）。放在 `data/verify/` 是容器卷挂载，直接把文件丢进去
    就生效，不用为了一个 40 字节的 txt 重建镜像。`app/static/` 保持兼容旧用法。

    安全：只接受单段、纯文件名的 `.txt`，挡掉 `../`、`a/b`、反斜杠与绝对路径。
    """
    if not name or not name.endswith(".txt"):
        return None
    if name != Path(name).name or "/" in name or "\\" in name:
        return None
    for base in (static_dir, settings.data_path / "verify"):
        target = base / name
        if target.is_file():
            return target
    return None


def _is_exempt(path: str) -> bool:
    """判断请求路径是否免登录。

    白名单之外，域名所有权验证文件（单段 .txt）也需要免登录——
    腾讯云/DNSPod/微信等会直接 GET 根路径的随机文件名。
    """
    if any(path == p or path.startswith(p) for p in EXEMPT_PREFIXES):
        return True
    return _verify_file_path(path.lstrip("/")) is not None


@app.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest() -> Response:
    """PWA manifest：根路径 + 正确 Content-Type。"""
    return Response(
        (static_dir / "manifest.webmanifest").read_text(encoding="utf-8"),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/service-worker.js", include_in_schema=False)
def service_worker() -> Response:
    """PWA Service Worker：根路径 + 全站 scope + 正确 Content-Type。"""
    return Response(
        (static_dir / "service-worker.js").read_text(encoding="utf-8"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/offline.html", include_in_schema=False)
def offline_page() -> Response:
    return Response(
        (static_dir / "offline.html").read_text(encoding="utf-8"),
        media_type="text/html; charset=utf-8",
    )


ROBOTS_TXT = """User-agent: *
Disallow: /
Allow: /cases/share/
"""


@app.get("/robots.txt", include_in_schema=False)
def robots_txt() -> Response:
    """全站禁止收录（内部业务系统），仅放行对外分享页。

    存在的意义：给搜索引擎/社交平台的「安全扫描器」一个明确信号——
    这是一套内部管理系统，不是面向公众的站点。没有它时扫描器会把登录页、
    随机 token 的分享页一并当公开内容抓取，容易触发「安全性未知」类风控提示。
    注意：robots 只约束守法爬虫，不构成访问控制，敏感路径仍靠登录鉴权。
    """
    return Response(
        ROBOTS_TXT,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    secure = _is_https(request)
    set_request_secure(secure)  # 供 Cookie 的 Secure 标志统一取用
    # 安全入口（外网门牌）：在「认证」之前先过一道准入门槛。
    # 未通过时直接返回 404（与不存在的路由同形），连登录页都不暴露给外网扫描器。
    from . import gate as gate_mod

    decision = gate_mod.evaluate(request, gate_mod.config(), secure=secure)
    request.state.security = decision.security
    if decision.response is not None:
        return _apply_security_headers(decision.response, secure=secure, path=path)
    request.state.user = None
    request.state.auth_method = "pwd"  # 默认按「账号密码会话」处理，load_user 会改写
    if not _is_exempt(path):
        with session_scope() as db:
            user = load_user(request, db)
            if user:
                request.state.user = user
        if request.state.user is None:
            if path.startswith("/api"):
                return JSONResponse({"detail": "未登录"}, status_code=401)
            if request.headers.get("hx-request"):
                return Response(status_code=401, headers={"HX-Redirect": "/login"})
            return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
        if request.state.user.must_change_password and not any(
            path == p or path.startswith(p) for p in PASSWORD_CHANGE_PATHS
        ):
            return RedirectResponse("/account/password?forced=1", status_code=303)
    response = await call_next(request)
    return _apply_security_headers(response, secure=secure, path=path)


app.include_router(auth_router)
app.include_router(ui.router)
app.include_router(dashboard.router)
app.include_router(projects.router)
app.include_router(customers.router)
app.include_router(contracts.router)
app.include_router(payments.router)
app.include_router(costs.router)
app.include_router(accounting.router)
app.include_router(tasks.router)
app.include_router(cases.router)
app.include_router(photos.router)
app.include_router(reports.router)
app.include_router(wxmp.router)
app.include_router(mobile.router)
app.include_router(admin.router)


@app.get("/health")
def health():
    ok = healthcheck()
    return JSONResponse(
        {"status": "ok" if ok else "degraded", "db": ok, "version": __version__},
        status_code=200 if ok else 503,
    )


@app.api_route("/{verify_file}", methods=["GET", "HEAD"], include_in_schema=False)
def serve_verify_file(verify_file: str):
    """域名所有权验证文件：仅服务单段 .txt（static 或 data/verify），免登录。

    ⚠️ 必须同时接受 **HEAD**：FastAPI 的 `@app.get()` 不会像 Starlette 的
    `Route` 那样自动补 HEAD，导致 HEAD 请求拿到 405。而微信/腾讯云的域名
    验证器经常用 HEAD 探测文件是否存在，405 会被判成「访问文本资源失败」。
    （2026-10-30 微信申诉踩过：GET 200 但 HEAD 405 → 验证不通过。）
    """
    target = _verify_file_path(verify_file)
    if target is None:
        raise HTTPException(status_code=404, detail="未找到")
    return Response(
        target.read_text(encoding="utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/account/password")
def forced_password_page(request: Request):
    user = getattr(request.state, "user", None)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    forced = request.query_params.get("forced") == "1" or bool(user.must_change_password)
    secret = None
    if not user.totp_enabled:
        from .security import generate_totp_secret

        secret = generate_totp_secret()
    return render(request, "account.html", forced=forced, new_totp_secret=secret, totp_uri=None, totp_preview=None)


@app.exception_handler(NotAuthenticated)
async def not_authenticated_handler(request: Request, exc: NotAuthenticated):
    if request.url.path.startswith("/api"):
        return JSONResponse({"detail": "未登录"}, status_code=401)
    return RedirectResponse(f"/login?next={quote(request.url.path)}", status_code=303)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    path = request.url.path
    if path.startswith("/api") and not request.headers.get("hx-request"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    if exc.status_code == 403:
        return render(request, "403.html", status_code=403, detail=exc.detail)
    if exc.status_code == 404:
        return render(request, "404.html", status_code=404, detail=exc.detail)
    return render(request, "error.html", status_code=exc.status_code, detail=exc.detail)


def _safe_validation_errors(exc: RequestValidationError) -> list:
    """把校验错误转成可 JSON 序列化的结构（空文件部件会夹带 ValueError，直接序列化会 500）。"""
    import json as _json

    safe = []
    for item in exc.errors():
        try:
            _json.dumps(item)
            safe.append(item)
        except (TypeError, ValueError):
            safe.append({k: (str(v) if k in ("msg", "type", "input") else v) for k, v in item.items()})
    return safe


@app.exception_handler(StarletteHTTPException)
async def starlette_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """接住 **Starlette 层面**抛出的 HTTPException —— 主要是「路由不存在」的 404。

    为什么需要它：FastAPI 注册的 `HTTPException` 处理器挂在 `fastapi.HTTPException`
    上，而路由没匹配上时 Starlette 抛的是它的父类 `StarletteHTTPException`。按 MRO
    查找规则，父类实例命不中挂在子类上的处理器，于是落到 FastAPI 内置处理器 ——
    直接回 `{"detail":"Not Found"}` 裸 JSON（用户反馈「像坏掉了」）。

    项目代码自己的 `raise HTTPException(...)` 是 `fastapi.HTTPException` 实例，
    MRO 里子类排在前面，仍然走上面的 `http_exception_handler`，行为不变。

    这里只接管 404 的「页面」形态；`/api/*` 由 `errors.not_found` 保持 JSON，
    其余状态码沿用内置处理器的输出。
    """
    if exc.status_code == 404:
        return errors.not_found(request.url.path)
    return JSONResponse(
        {"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None)
    )


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api"):
        return JSONResponse({"detail": _safe_validation_errors(exc)}, status_code=422)
    return render(request, "error.html", status_code=422, detail=f"表单参数不合法：{_safe_validation_errors(exc)[:2]}")


@app.exception_handler(IntegrityError)
async def integrity_handler(request: Request, exc: IntegrityError):
    """唯一约束/外键冲突：给可读提示，原文（含表名/列名）只进日志。"""
    log.warning("数据完整性冲突 %s %s: %s", request.method, request.url.path, exc.orig)
    detail = "数据冲突（唯一性或关联约束），请检查输入后重试"
    if request.url.path.startswith("/api"):
        return JSONResponse({"detail": detail}, status_code=409)
    return _error_page(request, 409, detail)


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception):
    """未处理异常：对外只给通用文案 + 追踪号，细节（可能含路径/SQL/表结构）只进日志。"""
    trace_id = uuid.uuid4().hex[:8]
    log.exception("未处理异常 [%s] %s %s", trace_id, request.method, request.url.path)
    detail = f"服务器内部错误，请稍后重试（追踪号 {trace_id}）"
    if request.url.path.startswith("/api"):
        return JSONResponse({"detail": detail, "trace_id": trace_id}, status_code=500)
    return _error_page(request, 500, detail)


def _error_page(request: Request, status_code: int, detail: str):
    """渲染错误页；渲染本身失败时退化为纯文本（异常处理器里不能再抛异常）。"""
    try:
        return render(request, "error.html", status_code=status_code, detail=detail)
    except Exception:  # pragma: no cover - 兜底
        log.exception("错误页渲染失败")
        return Response(f"{detail}\n", status_code=status_code, media_type="text/plain; charset=utf-8")
