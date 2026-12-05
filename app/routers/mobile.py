"""手机 App 的 API Key 认证端点（`/api/mobile/*`）。

为什么是「换 Cookie」而不是「每个请求带 header」
------------------------------------------------
App 是 WebView 壳，业务页面全是服务端渲染。WebView 无法给**所有子资源请求**
统一附加 `X-API-Key`（只能靠 shouldInterceptRequest 全量代理，重且脆）。
所以把 Key 用在唯一一个入口上：换一枚普通会话 Cookie，之后一切照旧。

端点
----
- `GET  /api/mobile/ping`    服务端能力探测（App 判断「这台服务器支不支持 Key 登录」）
- `POST /api/mobile/session` 用 Key 换会话 Cookie  ← 核心
- `GET  /api/mobile/session` 查询当前会话身份（含是否 still 有效）
- `POST /api/mobile/logout`  清会话 Cookie（App「解除绑定」用）

这些端点由 main.py 的中间件豁免 Cookie 认证；`/api/mobile/session` 自带强凭证，
其余端点只读自身 Cookie，不构成越权面。**不返回 CORS 头**——浏览器跨域调用拿不到
任何好处，反而是给网页侧 CSRF 开了一道缝。

限流
----
按客户端 IP 计数，10 次失败锁定 5 分钟。App 输错 Key 是低频事件，
锁定阈值定得低一点更安全；真被锁了重启 App 也解不开，只能等或换 IP——
这正是我们想要的（对爆破不友好）。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import __version__
from ..audit import log_action
from ..auth import clear_session_cookie, load_user, set_session_cookie
from ..config import get_settings
from ..db import get_db
from ..models import User, now_iso
from ..services import mobile_key as mk_svc
from ..utils import client_ip

router = APIRouter(prefix="/api/mobile", tags=["mobile"])
log = logging.getLogger("crm.mobile")

FAIL_LIMIT = 10
FAIL_WINDOW = 300  # 秒
_fails: dict[str, list[float]] = {}


def _locked(ip: str) -> int:
    now = time.time()
    hits = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
    _fails[ip] = hits
    if len(hits) >= FAIL_LIMIT:
        return max(int(FAIL_WINDOW - (now - hits[0])), 1)
    return 0


def _record_fail(ip: str) -> None:
    _fails.setdefault(ip, []).append(time.time())


def _user_payload(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "name": user.display_name,
        "role": user.role,
        "data_scope": user.data_scope,
        "must_change_password": bool(user.must_change_password),
    }


def _error(code: str, status: int, extra: dict | None = None) -> JSONResponse:
    body: dict[str, Any] = {
        "ok": False,
        "error": code,
        "message": mk_svc.ERROR_MESSAGES.get(code, "认证失败"),
    }
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=status)


@router.get("/ping")
def ping() -> JSONResponse:
    """能力探测：不需要任何凭证，也不泄露用户/Key 信息。"""
    return JSONResponse(
        {
            "ok": True,
            "app": "HVAccRM",
            "version": __version__,
            "auth": ["api_key", "cookie"],
            "server_time": now_iso(),
        }
    )


@router.post("/session")
async def create_session(request: Request, db: Session = Depends(get_db)):
    """用 API Key 换一枚会话 Cookie。

    Key 接受两种投递方式（优先 header，避免被写进访问日志/Referer）：
      - Header: `X-API-Key: hvcrm_xxx_yyy`
      - Body  : `{"key": "hvcrm_xxx_yyy"}`
    """
    ip = client_ip(request)
    wait = _locked(ip)
    if wait:
        return _error("rate_limited", 429, {"retry_after": wait})

    key = (request.headers.get("x-api-key") or "").strip()
    if not key:
        try:
            body = await request.json()
        except Exception:
            body = None
        if isinstance(body, dict):
            key = str(body.get("key") or body.get("api_key") or "").strip()

    row, err = mk_svc.verify(db, key, ip=ip, ua=request.headers.get("user-agent"))
    if err:
        _record_fail(ip)
        log.warning("移动端 Key 登录失败 ip=%s reason=%s prefix=%s",
                    ip, err, (key.split("_")[1] if key.count("_") >= 2 else "-"))
        status = 403 if err in ("user_disabled", "disabled") else 401
        return _error(err, status)

    user = db.get(User, int(row.user_id or 0))
    if user is None:  # pragma: no cover - verify 已保证存在，仅防御
        return _error("invalid", 401)

    _fails.pop(ip, None)
    log_action(db, user, "mobile_key_login", "mobile_keys", row.id, ip=ip, commit=True)

    response = JSONResponse(
        {
            "ok": True,
            "auth": "api_key",
            "user": _user_payload(user),
            "key": {"id": row.id, "name": row.name, "expires_at": row.expires_at},
            "cookie_max_age": get_settings().session_max_age,
        }
    )
    # 关键：会话标记为 am=key —— 之后这个会话永远不需要短信验证码
    set_session_cookie(response, user, method="key")
    return response


@router.get("/session")
def read_session(request: Request, db: Session = Depends(get_db)):
    """当前 Cookie 会话的身份。App 用它判断「还登录着吗」。"""
    user = load_user(request, db)
    if user is None:
        return _error("invalid", 401, {"relogin": "/api/mobile/session"})
    return JSONResponse(
        {
            "ok": True,
            "auth": str(getattr(request.state, "auth_method", "pwd")),
            "user": _user_payload(user),
            "server_time": now_iso(),
        }
    )


@router.post("/logout")
def logout(request: Request) -> JSONResponse:
    """清掉会话 Cookie。吊销 Key 请到后台「系统 → 移动端」操作。"""
    user = getattr(request.state, "user", None)
    if user is not None:
        log.info("移动端登出 user=%s", user.username)
    response = JSONResponse({"ok": True})
    clear_session_cookie(response)
    return response
