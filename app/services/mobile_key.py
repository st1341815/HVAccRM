"""移动端 API Key：签发 / 校验 / 吊销。

设计意图
--------
手机 App 是 WebView 壳，登录态本质上就是一枚 Cookie。Cookie 一过期（默认 12 小时），
外网访问就得重新走「账号密码 + 短信验证码」——App 里弹短信这个体验基本没法用。

于是把「设备」单独抽象出来：App 持有**一枚长期 API Key**，用它去换**设备凭证**。

    App 首次启动 → POST /api/mobile/session（带 X-API-Key）
                 → 服务端校验 Key → 下发 `crm_device` Cookie（不是登录态）
                 → App 跳登录页，用户照常输账号密码
                 → 因本机设备可信，这次登录不再要短信验证码

由此带来的性质：
- 设备凭证过期/被清、Key 被吊销 → 重新绑定一次即可，用户无感；
- 短信验证码只服务于「浏览器 + 外网」这条路径，绑定了 Key 的手机永不触发；
- 收回权限 = 吊销 Key，或在用户管理里禁用/改角色（Key 不缓存权限，实时生效）；
- **设备可信 ≠ 已登录**。密码那一关永远在：v1.19.0 曾把两者混成一件事（输 Key 直登），
  v1.19.1 纠正为「Key 只让你少收一条短信，不让你少输一次密码」。

安全口径
--------
- 明文只在生成时展示一次；库里只存 HMAC-SHA256(APP_SECRET_KEY, 明文)。
  用 HMAC 而不是裸 SHA-256：库文件/备份泄露时，没有 APP_SECRET_KEY 就无法离线爆破。
- `key_prefix`（hvcrm_xxxxxxxxxxxx）单独存列并建唯一索引，用于**定位候选行**，
  避免每次校验都全表扫 + 全表 compare_digest。
- 比较一律走 hmac.compare_digest，防时序侧信道。
- 吊销即时生效：每次换 Cookie 都查库，不做进程内缓存（Key 数量极少，成本可忽略）。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import MobileKey, User, now_iso

log = logging.getLogger("crm.mobile_key")

# 明文前缀（产品标识）：肉眼可辨识「这是哪套系统的 Key」，也方便日志/截图里脱敏
KEY_TAG = "hvcrm"
_PREFIX_HEX = 12   # 前缀里的随机部分长度（定位用，非秘密）
_SECRET_HEX = 32   # 秘密部分长度（128 bit 熵）

# 失败原因 → 给 App 的中文提示。App 只按 code 分支，message 只用于弹窗。
ERROR_MESSAGES = {
    "missing": "缺少 API Key",
    "invalid": "API Key 无效",
    "revoked": "API Key 已被吊销",
    "expired": "API Key 已过期",
    "user_disabled": "该账号已被禁用",
    "disabled": "服务端未启用 API Key 登录",
    "rate_limited": "尝试过于频繁，请稍后再试",
}

_FMT = "%Y-%m-%d %H:%M:%S"


def _hash(plaintext: str) -> str:
    key = get_settings().app_secret_key.encode()
    return hmac.new(key, plaintext.encode(), hashlib.sha256).hexdigest()


def _now() -> datetime:
    return datetime.now()


def make_key() -> tuple[str, str]:
    """生成一对 (明文, 前缀)。明文形如 `hvcrm_a1b2c3d4e5f6_<32 hex>`。"""
    prefix = f"{KEY_TAG}_{secrets.token_hex(_PREFIX_HEX // 2)}"
    return f"{prefix}_{secrets.token_hex(_SECRET_HEX // 2)}", prefix


def looks_like_key(plaintext: str | None) -> bool:
    """粗筛格式，挡掉明显不是 Key 的输入（省一次查库，也避免把垃圾写进审计）。"""
    parts = (plaintext or "").strip().split("_")
    if len(parts) != 3 or parts[0] != KEY_TAG:
        return False
    return len(parts[1]) == _PREFIX_HEX and len(parts[2]) == _SECRET_HEX


def create(
    db: Session,
    user: User,
    name: str = "",
    days: int | None = None,
    created_by: int | None = None,
) -> tuple[str, MobileKey]:
    """为用户签发一枚 Key，返回 (明文, 记录)。明文之后再也拿不到，只能重新生成。"""
    label = (name or "").strip()[:60] or f"{user.display_name} 的移动端"
    expires = None
    if days and days > 0:
        expires = (_now() + timedelta(days=days)).strftime(_FMT)
    for _ in range(5):  # 前缀撞车概率极低，但仍给几次重试
        plaintext, prefix = make_key()
        exists = db.scalars(select(MobileKey.id).where(MobileKey.key_prefix == prefix)).first()
        if exists is None:
            break
    else:  # pragma: no cover - 概率上不可能
        raise RuntimeError("生成 API Key 前缀失败（连续 5 次撞车）")
    row = MobileKey(
        user_id=user.id,
        name=label,
        key_prefix=prefix,
        key_hash=_hash(plaintext),
        created_by=created_by,
        created_at=now_iso(),
        expires_at=expires,
    )
    db.add(row)
    db.flush()
    log.info("已签发移动端 API Key id=%s user=%s prefix=%s 有效期=%s",
             row.id, user.username, prefix, expires or "长期")
    return plaintext, row


def verify(
    db: Session,
    plaintext: str | None,
    ip: str | None = None,
    ua: str | None = None,
) -> tuple[MobileKey | None, str | None]:
    """校验 Key。返回 (记录, 错误码)；成功时顺手记下使用痕迹。"""
    raw = (plaintext or "").strip()
    if not raw:
        return None, "missing"
    if not looks_like_key(raw):
        return None, "invalid"
    prefix = "_".join(raw.split("_")[:2])
    row = db.scalars(select(MobileKey).where(MobileKey.key_prefix == prefix)).first()
    if row is None or not hmac.compare_digest(row.key_hash, _hash(raw)):
        return None, "invalid"
    if row.revoked_at:
        return None, "revoked"
    if row.expires_at and str(row.expires_at) < now_iso():
        return None, "expired"
    user = db.get(User, int(row.user_id or 0))
    if user is None or not user.is_active:
        return None, "user_disabled"
    row.last_used_at = now_iso()
    row.last_ip = (ip or "")[:64] or None
    row.last_ua = (ua or "")[:200] or None
    return row, None


def revoke(db: Session, row: MobileKey, actor_id: int | None = None) -> None:
    if row.revoked_at:
        return
    row.revoked_at = now_iso()
    row.revoked_by = actor_id
    db.flush()
    log.info("已吊销移动端 API Key id=%s prefix=%s", row.id, row.key_prefix)


def delete(db: Session, row: MobileKey) -> None:
    db.delete(row)
    db.flush()


def list_keys(db: Session, user_id: int | None = None) -> list[MobileKey]:
    stmt = select(MobileKey).order_by(MobileKey.id.desc())
    if user_id is not None:
        stmt = stmt.where(MobileKey.user_id == user_id)
    return list(db.scalars(stmt).all())


def status_of(row: MobileKey) -> str:
    """给后台列表用的一句话状态：active / revoked / expired。"""
    if row.revoked_at:
        return "revoked"
    if row.expires_at and str(row.expires_at) < now_iso():
        return "expired"
    return "active"


STATUS_LABELS = {
    "active": "生效中",
    "revoked": "已吊销",
    "expired": "已过期",
}


# --------------------------------------------------- 明文的一次性展示通道
# 生成后把明文暂存在进程内存里（uvicorn --workers 1，单进程安全），
# 管理页用一次性 token 取一次就删。不用 flash cookie 的原因见 admin.mobile_page。
_NEW_KEYS: dict[str, tuple[str, float]] = {}
_NEW_TTL = 300.0  # 5 分钟没去看就作废（明文不该在内存里长住）


def stash_new_key(plaintext: str) -> str:
    now = time.time()
    for token, (_, at) in list(_NEW_KEYS.items()):
        if now - at > _NEW_TTL:
            _NEW_KEYS.pop(token, None)
    token = secrets.token_urlsafe(12)
    _NEW_KEYS[token] = (plaintext, now)
    return token


def take_new_key(token: str) -> dict | None:
    """取出并删除一次性明文。过期/重复访问返回 None。"""
    item = _NEW_KEYS.pop((token or "").strip(), None)
    if not item:
        return None
    plaintext, at = item
    if time.time() - at > _NEW_TTL:
        return None
    prefix = "_".join(plaintext.split("_")[:2])
    return {"plaintext": plaintext, "prefix": prefix, "masked": mask_key(plaintext)}


def mask_key(plaintext: str) -> str:
    """脱敏展示：hvcrm_a1b2c3d4e5f6_……（前缀可辨认，秘密部分一律打掉）。"""
    parts = (plaintext or "").split("_")
    if len(parts) != 3:
        return "••••"
    return f"{parts[0]}_{parts[1]}_" + "•" * 8
