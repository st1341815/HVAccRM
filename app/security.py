"""认证原语：口令哈希（stdlib PBKDF2）、TOTP（RFC6238）、签名 Cookie、Flash。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from typing import Any

from .config import get_settings

PBKDF2_ROUNDS = 200_000
ALGO = "pbkdf2_sha256"


# ------------------------------------------------------------------ 口令
def hash_password(password: str, rounds: int = PBKDF2_ROUNDS) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), rounds)
    return f"{ALGO}${rounds}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds_s, salt, digest = stored.split("$")
        if algo != ALGO:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(rounds_s))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


def password_problem(password: str) -> str | None:
    if len(password or "") < 8:
        return "密码至少 8 位"
    if password.isdigit() or password.isalpha():
        return "密码需同时包含字母和数字"
    return None


# ------------------------------------------------------------------ TOTP
def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_at(secret: str, counter: int, digits: int = 6) -> str:
    pad = "=" * (-len(secret) % 8)
    key = base64.b32decode(secret.upper() + pad)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10**digits)).zfill(digits)


def totp_now(secret: str, step: int = 30, digits: int = 6) -> str:
    return _totp_at(secret, int(time.time()) // step, digits)


def verify_totp(secret: str, code: str, window: int = 1, step: int = 30, digits: int = 6) -> bool:
    if not secret or not code:
        return False
    code = code.strip().replace(" ", "")
    counter = int(time.time()) // step
    for offset in range(-window, window + 1):
        if hmac.compare_digest(_totp_at(secret, counter + offset, digits), code):
            return True
    return False


def totp_uri(secret: str, username: str) -> str:
    from urllib.parse import quote

    # 验证器 App 里显示的产品名用英文短名，避免中文 issuer 在不同 App 下编码差异
    issuer = quote(get_settings().app_name_en)
    return f"otpauth://totp/{issuer}:{quote(username)}?secret={secret}&issuer={issuer}&period=30&digits=6"


# ------------------------------------------------------------- 签名 Cookie
def _sign(payload: bytes) -> str:
    key = get_settings().app_secret_key.encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def dumps(data: dict[str, Any]) -> str:
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"{body}.{_sign(payload)}"


def loads(token: str | None) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    try:
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except Exception:
        return None
    if not hmac.compare_digest(_sign(payload), sig):
        return None
    try:
        data = json.loads(payload)
    except Exception:
        return None
    if "exp" in data and float(data["exp"]) < time.time():
        return None
    return data


def make_session(
    user_id: int,
    session_version: int,
    must_change: bool = False,
    method: str = "pwd",
) -> str:
    """签发会话 Cookie。

    `method` 记录「这枚会话是怎么来的」：
      - `pwd`：浏览器账号密码（外网可能还叠加短信/TOTP）；
      - `key`：手机 App 用 API Key 换取（短信不应再追加，否则 App 每次都要弹码）。
    只写进签名载荷、不可被客户端伪造（HMAC 覆盖整个 payload）。
    """
    s = get_settings()
    return dumps(
        {
            "uid": user_id,
            "sv": session_version,
            "mcp": 1 if must_change else 0,
            "am": method,
            "exp": time.time() + s.session_max_age,
        }
    )


def make_device_token(user_id: int, key_id: int, days: int = 30) -> str:
    """签发「设备凭证」载荷（`crm_device` Cookie 里的内容）。

    这不是登录态，只是一句可验证的声明：「这台手机出示过用户 #uid 的一枚有效 API Key」。
    因此它**不能**被中间件当成已登录，也不能被用来渲染任何页面——它唯一的作用是
    在外网登录时替用户免掉短信验证码。载荷带 `dev=1` 与独立的 Cookie 名，
    就是为了让「会话」和「设备」在代码里一眼可辨，不会再被混用。
    """
    return dumps(
        {
            "dev": 1,
            "uid": int(user_id),
            "kid": int(key_id),
            "exp": time.time() + max(int(days), 1) * 86400,
        }
    )


def make_flash(level: str, message: str) -> str:
    return dumps({"lvl": level, "msg": message, "exp": time.time() + 60})


# ------------------------------------------------------------------ CSRF
def _csrf_sig(nonce: str) -> str:
    key = get_settings().app_secret_key.encode()
    return hmac.new(key, f"csrf|{nonce}".encode(), hashlib.sha256).hexdigest()


def make_csrf_token() -> str:
    """生成 `<nonce>.<hmac>` 形式的 CSRF token（自签，不依赖第三方库）。"""
    nonce = secrets.token_urlsafe(24)
    return f"{nonce}.{_csrf_sig(nonce)}"


def verify_csrf(cookie_value: str | None, submitted: str | None) -> bool:
    """双提交校验：表单字段必须等于 Cookie 值，且 Cookie 自身的签名必须有效。"""
    if not cookie_value or not submitted:
        return False
    if not hmac.compare_digest(cookie_value, submitted):
        return False
    nonce, _, sig = cookie_value.partition(".")
    if not nonce or not sig:
        return False
    return hmac.compare_digest(_csrf_sig(nonce), sig)
