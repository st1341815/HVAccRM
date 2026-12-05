"""认证：登录/登出、强制改密、可选 TOTP 二步验证、会话版本失效。"""
from __future__ import annotations

import ipaddress
import logging
import time
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .audit import log_action
from .config import get_settings
from .csrf import csrf_protect
from .db import get_db
from .models import MobileKey, User, now_iso
from . import net
from .security import (
    generate_totp_secret,
    hash_password,
    make_device_token,
    make_session,
    password_problem,
    totp_now,
    totp_uri,
    verify_csrf,
    verify_password,
    verify_totp,
)
from .services import settings as settings_svc
from .services import sms as sms_svc
from .templating import cookie_secure, csrf_cookie_name, redirect, render
from .utils import safe_next

log = logging.getLogger("crm.auth")
router = APIRouter()

PUBLIC_PATHS = {"/login", "/health", "/static", "/favicon.ico", "/logout"}
_attempts: dict[str, list[float]] = {}


class NotAuthenticated(Exception):
    """未登录访问受保护页面。"""


def _looks_like_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def get_client_ip(request: Request) -> str:
    """取客户端 IP（可信代理感知版）。

    仅当 TCP 直连来源 ∈ TRUSTED_PROXIES（Lucky / 本机回环 / 容器网段）时才采信
    X-Forwarded-For，防止「绕过反代直连 8090 + 伪造 XFF 冒充内网」。防绕过的第二道
    闸门是 `login_max_attempts_account` —— 账号维度锁定与 IP 无关。
    """
    return net.client_ip(request)


def _lock_keys(ip: str, username: str) -> list[str]:
    """两个维度：IP+账号（防撞库）、纯账号（防伪造 XFF 绕过）。"""
    name = username.strip().lower()
    return [f"{ip}|{name}", f"acct|{name}"]


def _locked(key: str, limit: int) -> int:
    s = get_settings()
    now = time.time()
    hits = [t for t in _attempts.get(key, []) if now - t < s.login_lock_seconds]
    _attempts[key] = hits
    if len(hits) >= limit:
        wait = int(s.login_lock_seconds - (now - hits[0]))
        return max(wait, 1)
    return 0


def _wait_seconds(ip: str, username: str) -> int:
    s = get_settings()
    ip_key, acct_key = _lock_keys(ip, username)
    return max(_locked(ip_key, s.login_max_attempts), _locked(acct_key, s.login_max_attempts_account))


def _record_failure(ip: str, username: str) -> None:
    now = time.time()
    for key in _lock_keys(ip, username):
        _attempts.setdefault(key, []).append(now)


def _clear_failures(ip: str, username: str) -> None:
    for key in _lock_keys(ip, username):
        _attempts.pop(key, None)


def load_user(request: Request, db: Session) -> User | None:
    from .security import loads

    data = loads(request.cookies.get(get_settings().session_cookie))
    if not data:
        return None
    # v1.19.1 起：API Key 换来的会话（am=key）一律视为无效。
    # 原因见 mobile.py 顶部说明——「拿 Key 直接进系统」等于给设备凭证开了一道登录旁路，
    # 而设备凭证本来只该省短信、不该省密码。旧会话直接判废，强制走一次账号密码登录。
    if str(data.get("am") or "pwd") == "key":
        return None
    user = db.get(User, int(data.get("uid", 0)))
    if not user or not user.is_active:
        return None
    if int(data.get("sv", 0)) != int(user.session_version or 1):
        return None  # 权限/状态变更后强制重新登录
    request.state.session_data = data
    # 会话来源恒为 pwd —— 手机设备凭证只免短信，不改变「这是一次密码登录」的事实。
    request.state.auth_method = str(data.get("am") or "pwd")
    return user


def current_user_or_redirect(request: Request) -> User:
    user = getattr(request.state, "user", None)
    if user is None:
        raise NotAuthenticated()
    return user


def fresh_user(db: Session, user: User) -> User:
    """中间件里的 user 属于已关闭的会话（detached），修改前必须重新加载。"""
    return db.get(User, user.id) or user


def set_session_cookie(response, user: User, method: str = "pwd") -> None:
    s = get_settings()
    token = make_session(
        user.id, int(user.session_version or 1), bool(user.must_change_password), method=method
    )
    response.set_cookie(
        s.session_cookie,
        token,
        max_age=s.session_max_age,
        httponly=True,
        samesite="lax",
        secure=cookie_secure(),
        path="/",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(get_settings().session_cookie, path="/")


def set_device_cookie(response, user: User, key_id: int) -> None:
    """下发「设备凭证」Cookie。

    注意它不是登录态：中间件、`load_user` 都不认它，带它访问任何页面照样被踢到 /login。
    它唯一的消费者是 `_sms_required` ——「这台手机出示过有效 API Key，别再发短信了」。
    """
    s = get_settings()
    days = max(int(s.device_max_age) // 86400, 1)
    response.set_cookie(
        s.device_cookie,
        make_device_token(user.id, key_id, days=days),
        max_age=s.device_max_age,
        httponly=True,
        samesite="lax",
        secure=cookie_secure(),
        path="/",
    )


def clear_device_cookie(response) -> None:
    response.delete_cookie(get_settings().device_cookie, path="/")


def device_user(request: Request, db: Session) -> User | None:
    """读设备凭证，并**回查数据库**确认那枚 Key 仍然有效。

    每次都查库是刻意的：吊销 Key 必须立刻生效，不能等 Cookie 自己过期。
    返回的 User 只用于「这次登录要不要发短信」这一个判断，
    任何鉴权路径都不许拿它当已登录证据。
    """
    from .security import loads

    data = loads(request.cookies.get(get_settings().device_cookie))
    if not data or int(data.get("dev") or 0) != 1:
        return None
    user = db.get(User, int(data.get("uid", 0)))
    if not user or not user.is_active:
        return None
    row = db.get(MobileKey, int(data.get("kid", 0)))
    if row is None or row.revoked_at:
        return None
    if int(row.user_id or 0) != int(user.id):
        return None
    expires = str(row.expires_at or "").strip()
    if expires and expires < now_iso():
        return None
    return user


def device_ok(request: Request, db: Session, user: User | None = None) -> bool:
    """设备凭证是否可用于免短信（传 user 时还要求 uid 一致）。"""
    dev = device_user(request, db)
    if dev is None:
        return False
    if user is not None and int(dev.id) != int(user.id):
        return False
    return True


def _sms_required(request: Request, db: Session, user: User | None = None) -> bool:
    """短信验证是否适用本次请求：总开关开启 + 判定为外网 + 本机不是可信设备。

    设备凭证（手机 App 出示有效 API Key 后拿到的 Cookie）在这里**只做一件事**：
    把这条短信免掉。它不参与密码校验，也不会让任何请求跳过登录页——
    密码永远要输，Key 只是「这台手机我认」，不是「这个人已登录」。
    判定逻辑见 app/net.py（IP 优先 / Host 兜底 / fail-safe）。
    """
    cfg = settings_svc.get_sms_config(db)
    if not (cfg["enabled"] and net.is_external(request, cfg["external_domains"])):
        return False
    return not device_ok(request, db, user)


@router.get("/login")
def login_page(request: Request, next: str = "/", db: Session = Depends(get_db)):
    if getattr(request.state, "user", None):
        # 已登录再访问 /login：落点同样必须净化，否则 //evil.com 这类会变成开放重定向
        return RedirectResponse(safe_next(next, "/"), status_code=303)
    # 设备凭证只影响「要不要短信」的提示，登录表单本身永远在
    request.state.device_ok = device_ok(request, db)
    return render(request, "login.html", next=next, need_sms=_sms_required(request, db))


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    totp: str = Form(""),
    sms_code: str = Form(""),
    next: str = Form("/"),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    username = username.strip()
    ip = get_client_ip(request)
    request.state.device_ok = device_ok(request, db)
    if not verify_csrf(request.cookies.get(csrf_cookie_name()), csrf_token):
        return render(
            request,
            "login.html",
            status_code=400,
            next=next,
            error="页面已过期，请刷新后重新登录",
            username=username,
        )
    wait = _wait_seconds(ip, username)
    if wait:
        return render(
            request,
            "login.html",
            status_code=429,
            next=next,
            error=f"失败次数过多，请 {wait} 秒后重试",
            username=username,
        )
    user = db.scalars(select(User).where(User.username == username)).first()
    if not user or not user.is_active or not verify_password(password, user.password_hash):
        _record_failure(ip, username)
        if user:
            log_action(db, user, "login_failed", "users", user.id, ip=ip, commit=True)
        log.warning("登录失败 user=%s ip=%s", username, ip)
        return render(request, "login.html", status_code=401, next=next, error="账号或密码错误", username=username)

    if user.totp_enabled:
        if not totp:
            return render(
                request,
                "login.html",
                status_code=401,
                next=next,
                error="请输入动态验证码",
                username=username,
                need_totp=True,
            )
        if not verify_totp(user.totp_secret or "", totp):
            _record_failure(ip, username)
            log_action(db, user, "totp_failed", "users", user.id, ip=ip, commit=True)
            return render(
                request,
                "login.html",
                status_code=401,
                next=next,
                error="动态验证码不正确",
                username=username,
                need_totp=True,
            )

    # ---- 外网短信验证（内网路径不进入此分支，体验与现状完全一致）----
    # 走到这一步的前提已经是「账号密码（+启用时的 TOTP）全部通过」。
    # 手机 App 出示过有效 API Key 时这里直接放行——设备可信，就不重复发短信；
    # 但跳过短信 ≠ 跳过登录，密码那一关在上面，谁也绕不过。
    if _sms_required(request, db, user):
        if user.totp_enabled:
            pass  # D3 决策：TOTP 已作为第二因素通过，替代短信（省短信费）
        elif not (user.mobile or "").strip():
            log_action(db, user, "sms_login_blocked", "users", user.id, ip=ip, commit=True)
            return render(
                request,
                "login.html",
                status_code=403,
                next=next,
                error="该账号未绑定手机号，外网登录需短信验证，请联系管理员在内网登录后绑定",
                username=username,
                need_sms=True,
            )
        elif not sms_code.strip():
            return render(
                request,
                "login.html",
                status_code=401,
                next=next,
                error="请输入短信验证码",
                username=username,
                need_sms=True,
            )
        else:
            ok, err = sms_svc.verify_code(db, user, sms_code.strip())
            if not ok:
                _record_failure(ip, username)
                log_action(db, user, "sms_failed", "users", user.id, ip=ip, commit=True)
                log.warning("短信验证码校验失败 user=%s ip=%s", username, ip)
                return render(
                    request,
                    "login.html",
                    status_code=401,
                    next=next,
                    error=err,
                    username=username,
                    need_sms=True,
                )
            log_action(db, user, "sms_login", "users", user.id, ip=ip, commit=True)
    elif device_ok(request, db, user):
        # 密码已过 + 本机持有有效设备凭证 → 免短信。
        # 单独记一笔 login_device，事后能分清「短信登录」和「设备免短信登录」。
        log_action(db, user, "login_device", "users", user.id, ip=ip, commit=True)

    _clear_failures(ip, username)
    user.last_login_at = now_iso()
    log_action(db, user, "login", "users", user.id, ip=ip, commit=True)

    if user.must_change_password:
        target = "/account/password"
    else:
        target = safe_next(next, "/")
    response = RedirectResponse(target, status_code=303)
    set_session_cookie(response, user)
    return response


@router.post("/login/sms/send")
def login_sms_send(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    totp: str = Form(""),
    next: str = Form("/"),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    """外网登录的「获取验证码」入口：先过密码（+TOTP），再发码。

    - 密码即第一道门——不向通过不了密码的请求发短信（防轰炸、防用户名枚举、省成本）；
    - 发码失败的请求与登录失败同样计入锁定（该入口不能当爆破跳板）；
    - 渲染而非重定向（与登录失败路径一致）：保留已输入的账号，避免重输。
    """
    username = username.strip()
    ip = get_client_ip(request)
    trusted_device = device_ok(request, db)
    request.state.device_ok = trusted_device
    if not _sms_required(request, db):
        if trusted_device:
            log.info("发码被拒（本机设备凭证有效，免短信） user=%s ip=%s", username, ip)
            msg = "本设备已通过 API Key 识别，无需短信验证码，填好账号密码直接登录"
        else:
            log.warning("发码被拒（判定为内网，无需短信） user=%s ip=%s", username, ip)
            msg = "当前为内网访问，无需短信验证码"
        return render(
            request, "login.html", next=next, username=username,
            error=msg,
        )
    if not verify_csrf(request.cookies.get(csrf_cookie_name()), csrf_token):
        log.warning(
            "发码被拒（CSRF 失效） user=%s ip=%s cookie有=%s token有=%s",
            username, ip,
            bool(request.cookies.get(csrf_cookie_name())), bool(csrf_token),
        )
        return render(
            request, "login.html", status_code=400, next=next, need_sms=True,
            error="页面已过期，请刷新后重新登录", username=username,
        )
    wait = _wait_seconds(ip, username)
    if wait:
        log.warning("发码被拒（登录失败次数过多，锁定中） user=%s ip=%s 剩余=%ss", username, ip, wait)
        return render(
            request, "login.html", status_code=429, next=next, need_sms=True,
            error=f"失败次数过多，请 {wait} 秒后重试", username=username,
        )
    user = db.scalars(select(User).where(User.username == username)).first()
    if not user or not user.is_active or not verify_password(password, user.password_hash):
        _record_failure(ip, username)
        if user:
            log_action(db, user, "login_failed", "users", user.id, ip=ip, commit=True)
        log.warning(
            "发码被拒（账号或密码错误） user=%s ip=%s 用户存在=%s 启用=%s 密码已填=%s",
            username, ip, bool(user), bool(user and user.is_active), bool(password),
        )
        return render(
            request, "login.html", status_code=401, next=next, need_sms=True,
            error="账号或密码错误", username=username,
        )
    if user.totp_enabled:
        if not totp:
            log.warning("发码被拒（该账号启用 TOTP，但未填动态码） user=%s ip=%s", username, ip)
            return render(
                request, "login.html", status_code=401, next=next, need_sms=True,
                error="请输入动态验证码", username=username, need_totp=True,
            )
        if not verify_totp(user.totp_secret or "", totp):
            _record_failure(ip, username)
            log_action(db, user, "totp_failed", "users", user.id, ip=ip, commit=True)
            log.warning("发码被拒（TOTP 不正确） user=%s ip=%s", username, ip)
            return render(
                request, "login.html", status_code=401, next=next, need_sms=True,
                error="动态验证码不正确", username=username, need_totp=True,
            )
    ok, err = sms_svc.issue_code(db, user, ip)
    if not ok:
        log.warning("发码被拒（issue_code 失败：限流/未绑手机/发送失败） user=%s ip=%s err=%s",
                    username, ip, err)
        return render(request, "login.html", status_code=429, next=next, need_sms=True, error=err, username=username)
    log_action(db, user, "sms_send", "users", user.id, ip=ip, commit=True)
    log.warning("已受理发码请求 user=%s mobile=%s ip=%s", username, sms_svc.mask_mobile(user.mobile or ""), ip)
    return render(
        request, "login.html", next=next, need_sms=True, username=username,
        flash={"level": "ok", "message": f"验证码已发送至 {sms_svc.mask_mobile(user.mobile or '')}，5 分钟内有效"},
    )


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    """登出只接受 POST：GET 会带来「被第三方页面强制登出」和被代理缓存的问题。"""
    user = getattr(request.state, "user", None)
    if user:
        log_action(db, user, "logout", "users", user.id, ip=get_client_ip(request), commit=True)
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response)
    return response


@router.get("/account")
def account_page(request: Request, user: User = Depends(current_user_or_redirect)):
    secret = None
    if not user.totp_enabled:
        secret = generate_totp_secret()
    return render(
        request,
        "account.html",
        new_totp_secret=secret,
        totp_uri=totp_uri(secret, user.username) if secret else None,
        totp_preview=totp_now(secret) if secret else None,
    )


@router.post("/account/profile")
def update_profile(
    request: Request,
    full_name: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(current_user_or_redirect),
    _csrf: None = Depends(csrf_protect),
):
    """本人修改姓名（表决不用管理员，改完立刻在各类表单里生效）。"""
    me = fresh_user(db, user)
    before = {"full_name": me.full_name}
    new_name = full_name.strip() or None
    if new_name and len(new_name) > 32:
        return redirect("/account", "姓名过长（≤32 字）", "err")
    me.full_name = new_name
    log_action(db, me, "profile_update", "users", me.id, old=before, new={"full_name": new_name}, ip=get_client_ip(request))
    db.commit()
    return redirect("/account", f"姓名已更新为「{me.display_name}」")


@router.post("/account/password")
def change_password(
    request: Request,
    old_password: str = Form(""),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(current_user_or_redirect),
    _csrf: None = Depends(csrf_protect),
):
    if new_password != confirm_password:
        return render(request, "account.html", status_code=400, error="两次输入的新密码不一致", new_totp_secret=generate_totp_secret() if not user.totp_enabled else None)
    problem = password_problem(new_password)
    if problem:
        return render(request, "account.html", status_code=400, error=problem, new_totp_secret=generate_totp_secret() if not user.totp_enabled else None)
    if not user.must_change_password and not verify_password(old_password, user.password_hash):
        return render(request, "account.html", status_code=400, error="原密码不正确", new_totp_secret=generate_totp_secret() if not user.totp_enabled else None)

    user = fresh_user(db, user)
    old = {"must_change_password": user.must_change_password, "changed_at": user.last_login_at}
    user.password_hash = hash_password(new_password)
    user.must_change_password = 0
    user.session_version = int(user.session_version or 1) + 1
    log_action(
        db,
        user,
        "password_change",
        "users",
        user.id,
        old=old,
        new={"must_change_password": 0},
        ip=get_client_ip(request),
    )
    db.commit()
    response = redirect("/account", "密码已更新，其他设备需重新登录", "ok")
    set_session_cookie(response, user)
    return response


@router.post("/account/totp/enable")
def totp_enable(
    request: Request,
    secret: str = Form(...),
    code: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(current_user_or_redirect),
    _csrf: None = Depends(csrf_protect),
):
    if not verify_totp(secret, code):
        return render(request, "account.html", status_code=400, error="验证码不正确，请确认手机时间同步后重试", new_totp_secret=secret)
    user = fresh_user(db, user)
    user.totp_secret = secret
    user.totp_enabled = 1
    user.session_version = int(user.session_version or 1) + 1
    log_action(db, user, "totp_enable", "users", user.id, ip=get_client_ip(request))
    db.commit()
    response = redirect("/account", "已开启二步验证，请重新登录", "ok")
    clear_session_cookie(response)
    return response


@router.post("/account/totp/disable")
def totp_disable(
    request: Request,
    password: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(current_user_or_redirect),
    _csrf: None = Depends(csrf_protect),
):
    if not verify_password(password, user.password_hash):
        return render(request, "account.html", status_code=400, error="密码不正确，无法关闭二步验证", new_totp_secret=None)
    user = fresh_user(db, user)
    user.totp_enabled = 0
    user.totp_secret = None
    user.session_version = int(user.session_version or 1) + 1
    log_action(db, user, "totp_disable", "users", user.id, ip=get_client_ip(request))
    db.commit()
    response = redirect("/login", "已关闭二步验证，请重新登录", "ok")
    clear_session_cookie(response)
    return response


def touch_session(user: User) -> None:  # pragma: no cover - 预留
    pass


def days_since(dt_str: str | None) -> int:
    if not dt_str:
        return 0
    try:
        d = datetime.strptime(dt_str[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        try:
            d = datetime.strptime(dt_str[:10], "%Y-%m-%d")
        except ValueError:
            return 0
    return max((datetime.now() - d).days, 0)
