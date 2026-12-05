"""手机 App 的 API Key 认证端点（`/api/mobile/*`）。

定位：API Key 是**设备凭证**，不是登录凭证
------------------------------------------
v1.19.0 曾把 Key 直接换成一枚会话 Cookie，效果是「输个 Key 就进系统」。
那等于给设备凭证开了一道绕过账号密码的旁路——设备可信和操作者是谁是两件事，
混在一起就把系统的登录边界搞没了。v1.19.1 起改成：

    App 输入 Key → POST /api/mobile/session
                 → 服务端校验 Key，下发 `crm_device` Cookie（**不是登录态**）
                 → App 跳转发 /login，用户照常输账号密码
                 → 登录时因本机设备可信，跳过短信验证码

三条硬边界（改代码前先读）
------------------------
1. `crm_device` 不参与任何鉴权：带它访问任何页面照样 303 到 /login，
   `load_user` 根本不读它。
2. 会话 Cookie 只有 `/login` 在密码（+TOTP）校验通过后才签发，来源恒为 `pwd`；
   升级前遗留的 `am=key` 会话一律判废（见 auth.load_user）。
3. 免短信的前提是「密码已通过 + 这枚 Key 仍未吊销/未过期 + Key 属于登录的这个用户」，
   三件事缺一不可（见 auth._sms_required / device_user）。

端点
----
- `GET  /api/mobile/ping`    服务端能力探测（App 判断这台服务器支不支持设备绑定）
- `POST /api/mobile/session` 用 Key 换设备凭证（绑定 / 续期）  ← 核心
- `GET  /api/mobile/session` 查询「设备绑没绑、人登没登」
- `POST /api/mobile/logout`  清除设备凭证 + 会话（App「解除绑定」用）

这些端点由 main.py 的中间件豁免 Cookie 认证；只有 `/api/mobile/session`(POST) 自带强凭证。
**不返回 CORS 头**——浏览器跨域调用拿不到任何好处，反而是给网页侧 CSRF 开一道缝。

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
from ..auth import (
    clear_device_cookie,
    clear_session_cookie,
    device_user,
    load_user,
    set_device_cookie,
)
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
            # v1.19.1+：Key 只换设备凭证，登录仍需账号密码。App 按这个字段决定流程。
            "device_auth": True,
            "need_password": True,
            "server_time": now_iso(),
        }
    )


@router.post("/session")
async def create_session(request: Request, db: Session = Depends(get_db)):
    """用 API Key 换一枚**设备凭证** Cookie。

    返回体里 `need_login: true` 是给 App 的明确指令：别直接进主页，去登录页输密码。
    以前这里返回的是「已登录」，那才是问题所在。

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
        log.warning("移动端 Key 校验失败 ip=%s reason=%s prefix=%s",
                    ip, err, (key.split("_")[1] if key.count("_") >= 2 else "-"))
        status = 403 if err in ("user_disabled", "disabled") else 401
        return _error(err, status)

    user = db.get(User, int(row.user_id or 0))
    if user is None:  # pragma: no cover - verify 已保证存在，仅防御
        return _error("invalid", 401)

    _fails.pop(ip, None)
    log_action(db, user, "mobile_key_device", "mobile_keys", row.id, ip=ip, commit=True)

    response = JSONResponse(
        {
            "ok": True,
            "auth": "api_key",
            "device": True,
            "need_login": True,
            "login_url": "/login",
            "user": _user_payload(user),
            "key": {"id": row.id, "name": row.name, "expires_at": row.expires_at},
            "device_max_age": get_settings().device_max_age,
        }
    )
    # 只发设备凭证：这不是登录态，浏览器拿到也进不了系统，只会少收一条短信
    set_device_cookie(response, user, int(row.id))
    return response


@router.get("/session")
def read_session(request: Request, db: Session = Depends(get_db)):
    """当前状态：人登没登（会话 Cookie）、设备绑没绑（设备凭证）。

    未登录返回 401 是刻意保留的旧行为——App 用它判断「要不要弹登录页」。
    """
    user = load_user(request, db)
    dev = device_user(request, db)
    if user is None:
        return _error(
            "invalid",
            401,
            {"relogin": "/login", "device": dev is not None, "auth": "none"},
        )
    return JSONResponse(
        {
            "ok": True,
            "logged_in": True,
            "device": dev is not None,
            "auth": str(getattr(request.state, "auth_method", "pwd")),
            "user": _user_payload(user),
            "server_time": now_iso(),
        }
    )


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    """清除会话 + 设备凭证（App 的「解除绑定」）。

    注意方向：解绑本机不会吊销 Key（Key 还能在别的手机上用）。
    真要作废一枚 Key，去后台「系统 → 移动端」吊销。
    """
    user = getattr(request.state, "user", None)
    if user is not None:
        log.info("移动端登出 user=%s ip=%s", user.username, client_ip(request))
    response = JSONResponse({"ok": True})
    clear_session_cookie(response)
    clear_device_cookie(response)
    return response
