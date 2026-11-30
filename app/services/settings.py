"""运行时设置：存库 key-value，带默认值、类型转换与备份配置读取。

设计原则：
- **只放用户可改的非框架配置**（备份路径 / 频率 / 保留份数），密钥等仍走环境变量；
- 读取时若表里没有该 key，返回硬编码默认值（不写库，避免污染）；
- 保存时 UPSERT 单条。

调用方一般直接 `get_backup_config(db)` 拿类型化后的 dict。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AppSetting, now_iso

# ------------------------------------------------------------- 默认值
def _default_backup_dir() -> str:
    """默认备份目录跟随 `DATA_DIR`（容器内 = /data/backups）。

    以前这里写死 "/data/backups"：当 DATA_DIR 不是 /data（本地开发、换卷部署）时，
    备份页会因为往 /data 建目录失败而 500。改为跟随配置，写死值只作最后兜底。
    """
    try:
        from ..config import get_settings

        return str(get_settings().backup_dir)
    except Exception:  # pragma: no cover - 配置不可用时兜底
        return "/data/backups"


_STATIC_DEFAULTS: dict[str, str] = {
    # 备份保存目录（默认跟随 DATA_DIR；NAS 上 = /vol1/1000/Docker/Hvaccrm/data/backups）
    # 保留最近 N 份 zip
    "backup.keep": "30",
    # 每日自动备份
    "backup.daily.enabled": "1",
    "backup.daily.hour": "3",     # 0-23
    # 每周自动备份
    "backup.weekly.enabled": "1",
    "backup.weekly.dow": "0",     # 0=周一 … 6=周日（APScheduler day_of_week）
    "backup.weekly.hour": "4",    # 0-23
    # ---- 远端副本（异地备份）：S3 兼容对象存储 / WebDAV ----
    # 本地备份成功后自动上传一份到远端。远端只作异地副本，绝不替代本地目录。
    "backup.remote.enabled": "0",
    "backup.remote.type": "none",       # none | s3 | webdav
    "backup.remote.prefix": "hvaccrm",  # 远端目录前缀（bucket 内 / WebDAV 子目录）
    "backup.remote.keep": "10",         # 远端保留份数（0 = 不清理）
    # S3 兼容对象存储（AWS S3 / MinIO / 阿里云 OSS / 腾讯云 COS / 七牛 …）
    "backup.remote.s3.endpoint": "",
    "backup.remote.s3.region": "us-east-1",
    "backup.remote.s3.bucket": "",
    "backup.remote.s3.access_key": "",
    "backup.remote.s3.path_style": "1",  # 1 = path-style（自建 MinIO 必须），0 = virtual-hosted
    # WebDAV（坚果云 / Nextcloud / 群晖 / Alist …）
    "backup.remote.webdav.url": "",
    "backup.remote.webdav.username": "",
    # 上传状态（由 backup.sync_remote 回写，仅供页面展示）
    "backup.remote.last_at": "",
    "backup.remote.last_result": "",
    "backup.remote.last_file": "",
    # ---- 短信验证（外网登录双因素）----
    "sms.enabled": "0",           # 总开关：关 = 功能完全回到现状（内网外网都不要求验证码）
    "sms.provider": "console",    # console(调试模式) | zhenzi | tencent | aliyun
    "sms.external_domains": "crm.example.com",  # Host 兜底信号：这些域名视为外网（支持 *.xx 通配）
    "sms.code_ttl_seconds": "300",         # 验证码有效期
    "sms.send_cooldown": "60",             # 同一账号两条验证码最小间隔
    "sms.daily_limit_per_user": "20",      # 单账号日发送上限
    "sms.daily_limit_per_ip": "30",        # 单 IP 日发送上限
    "sms.daily_cap_total": "100",          # 全局日发送保险丝（防异常烧钱）
    # 服务商参数（非密钥部分；密钥类键 zhenzi_secret/tencent_skey/aliyun_sk 不设默认，且不入备份）
    "sms.zhenzi_appid": "",
    "sms.zhenzi_tpl": "",
    "sms.tencent_sid": "",
    "sms.tencent_appid": "",
    "sms.tencent_sign": "",
    "sms.tencent_tpl": "",
    "sms.aliyun_ak": "",
    "sms.aliyun_sign": "",
    "sms.aliyun_tpl": "",
    # ---- 安全入口（外网门牌）----
    "gate.enabled": "0",            # 关 = 完全回到「域名直接可访问」的现状
    "gate.path": "",                # 自定义字符串（/s/<这里>）；空 = 视为未配置
    "gate.cookie_days": "30",       # 入口 Cookie 有效期（天）
    "gate.bypass_private": "1",     # 1 = 内网（私网 IP + 私网 Host）免检
    # ---- 微信小程序案例同步 ----
    # 由 NAS 上的定时任务（scripts/wx_sync.sh → wx_push.py --sync）读取。
    # 关 = 定时同步整体停用，已推送到云端的数据不受影响，也不会被删除。
    "wx.enabled": "0",
    "wx.last_sync_at": "",          # 由同步脚本回写：最近一次成功同步时间
    "wx.last_sync_result": "",      # 由同步脚本回写：最近一次摘要（新增/更新/删除/失败数）
}


def defaults() -> dict[str, str]:
    """静态默认值 + 跟随运行环境的 backup.dir。"""
    d = dict(_STATIC_DEFAULTS)
    d["backup.dir"] = _default_backup_dir()
    return d


def get(db: Session, key: str, default: str | None = None) -> str | None:
    row = db.get(AppSetting, key)
    if row is not None and row.value is not None:
        return row.value
    if default is not None:
        return default
    return defaults().get(key)


def set_(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=str(value), updated_at=now_iso()))
    else:
        row.value = str(value)
        row.updated_at = now_iso()


def all_settings(db: Session) -> dict[str, str]:
    stored = {r.key: r.value for r in db.scalars(select(AppSetting)).all()}
    merged = {**defaults(), **{k: v for k, v in stored.items() if v is not None}}
    return merged


def save_backup_config(db: Session, cfg: dict[str, str]) -> None:
    for key, value in cfg.items():
        if key.startswith("backup."):
            set_(db, key, value)


# ------------------------------------------------------------- 类型化读取
def get_backup_config(db: Session) -> dict:
    raw = all_settings(db)

    def _int(key: str, lo: int, hi: int, fallback: int) -> int:
        try:
            v = int(raw.get(key, fallback))
        except (TypeError, ValueError):
            return fallback
        return max(lo, min(hi, v))

    return {
        "dir": (raw.get("backup.dir") or _default_backup_dir()).strip(),
        "keep": _int("backup.keep", 1, 999, 30),
        "daily_enabled": raw.get("backup.daily.enabled", "1") == "1",
        "daily_hour": _int("backup.daily.hour", 0, 23, 3),
        "weekly_enabled": raw.get("backup.weekly.enabled", "1") == "1",
        "weekly_dow": _int("backup.weekly.dow", 0, 6, 0),
        "weekly_hour": _int("backup.weekly.hour", 0, 23, 4),
    }


# 远端密钥类设置键：后台脱敏回显，备份打包时从 app_settings 剔除。
# （Access Key 不在此列——它本来就会出现在请求签名里，且需明文回显便于核对；
#   真正的凭据是 Secret Key / WebDAV 密码。）
REMOTE_SECRET_KEYS = (
    "backup.remote.s3.secret_key",
    "backup.remote.webdav.password",
)
REMOTE_TYPES = ("none", "s3", "webdav")


def get_remote_config(db: Session, override: dict[str, str] | None = None) -> dict:
    """远端副本配置（类型化）。

    `override` 用于「测试连接」——直接用表单里刚填的值试，不必先存库。
    调用方负责：密钥留空时不放进 override（表示「沿用已保存的」）。
    """
    raw = all_settings(db)
    if override:
        raw = {**raw, **{k: v for k, v in override.items() if v is not None}}

    def _str(key: str) -> str:
        return (raw.get(key) or "").strip()

    def _int(key: str, lo: int, hi: int, fallback: int) -> int:
        try:
            v = int(raw.get(key, fallback))
        except (TypeError, ValueError):
            return fallback
        return max(lo, min(hi, v))

    type_ = _str("backup.remote.type").lower() or "none"
    if type_ not in REMOTE_TYPES:
        type_ = "none"
    return {
        "enabled": raw.get("backup.remote.enabled", "0") == "1",
        "type": type_,
        "prefix": _str("backup.remote.prefix").strip("/"),
        "keep": _int("backup.remote.keep", 0, 999, 10),
        "s3": {
            "endpoint": _str("backup.remote.s3.endpoint"),
            "region": _str("backup.remote.s3.region") or "us-east-1",
            "bucket": _str("backup.remote.s3.bucket"),
            "access_key": _str("backup.remote.s3.access_key"),
            "secret_key": _str("backup.remote.s3.secret_key"),
            "path_style": raw.get("backup.remote.s3.path_style", "1") == "1",
        },
        "webdav": {
            "url": _str("backup.remote.webdav.url"),
            "username": _str("backup.remote.webdav.username"),
            "password": _str("backup.remote.webdav.password"),
        },
        "last_at": _str("backup.remote.last_at"),
        "last_result": _str("backup.remote.last_result"),
        "last_file": _str("backup.remote.last_file"),
    }


def save_remote_config(db: Session, cfg: dict[str, str]) -> None:
    for key, value in cfg.items():
        if key.startswith("backup.remote."):
            set_(db, key, value)


def get_sms_config(db: Session) -> dict:
    """短信验证配置（类型化）。密钥类键原文返回，仅供发送路径使用；
    展示层一律用 sms.mask_secret 脱敏。"""
    raw = all_settings(db)

    def _int(key: str, lo: int, hi: int, fallback: int) -> int:
        try:
            v = int(raw.get(key, fallback))
        except (TypeError, ValueError):
            return fallback
        return max(lo, min(hi, v))

    def _str(key: str) -> str:
        return (raw.get(key) or "").strip()

    domains = [d for d in _str("sms.external_domains").replace(";", ",").split(",") if d.strip()]
    provider = _str("sms.provider") or "console"
    if provider not in ("console", "multisms", "zhenzi", "tencent", "aliyun"):
        provider = "console"
    return {
        "enabled": raw.get("sms.enabled", "0") == "1",
        "provider": provider,
        "external_domains": domains,
        "code_ttl_seconds": _int("sms.code_ttl_seconds", 60, 3600, 300),
        "send_cooldown": _int("sms.send_cooldown", 30, 3600, 60),
        "daily_limit_per_user": _int("sms.daily_limit_per_user", 1, 1000, 20),
        "daily_limit_per_ip": _int("sms.daily_limit_per_ip", 1, 1000, 30),
        "daily_cap_total": _int("sms.daily_cap_total", 1, 10000, 100),
        # 服务商参数（密钥单独放一个子 dict，方便整体脱敏）
        "creds": {
            "zhenzi_appid": _str("sms.zhenzi_appid"),
            "zhenzi_secret": _str("sms.zhenzi_secret"),
            "zhenzi_tpl": _str("sms.zhenzi_tpl"),
            "tencent_sid": _str("sms.tencent_sid"),
            "tencent_skey": _str("sms.tencent_skey"),
            "tencent_appid": _str("sms.tencent_appid"),
            "tencent_sign": _str("sms.tencent_sign"),
            "tencent_tpl": _str("sms.tencent_tpl"),
            "aliyun_ak": _str("sms.aliyun_ak"),
            "aliyun_sk": _str("sms.aliyun_sk"),
            "aliyun_sign": _str("sms.aliyun_sign"),
            "aliyun_tpl": _str("sms.aliyun_tpl"),
            "multisms_base": _str("sms.multisms_base"),
            "multisms_ak": _str("sms.multisms_ak"),
            "multisms_sk": _str("sms.multisms_sk"),
            "multisms_tpl": _str("sms.multisms_tpl"),
        },
    }


def get_gate_config(db: Session) -> dict:
    """安全入口（外网门牌）配置（类型化）。

    `ready` = 已启用 **且** 入口字符串合法。启用但字符串为空/非法时按未启用处理
    （fail-open 而不是把自己锁在门外），同时打一条 warning 让后台排查有据可查。
    """
    from ..gate import normalize_path

    raw = all_settings(db)
    enabled = raw.get("gate.enabled", "0") == "1"
    path = normalize_path(raw.get("gate.path")) or ""
    try:
        days = int(raw.get("gate.cookie_days", 30))
    except (TypeError, ValueError):
        days = 30
    days = max(1, min(365, days))
    bypass_private = raw.get("gate.bypass_private", "1") == "1"
    ready = bool(enabled and path)
    if enabled and not path:
        import logging

        logging.getLogger("crm.gate").warning("安全入口已启用但入口字符串未设置/不合法，本次按未启用处理")
    return {
        "enabled": enabled,
        "path": path,
        "cookie_days": days,
        "bypass_private": bypass_private,
        "ready": ready,
    }


def save_gate_config(db: Session, *, enabled: bool, path: str, cookie_days: int, bypass_private: bool) -> None:
    set_(db, "gate.enabled", "1" if enabled else "0")
    set_(db, "gate.path", path)
    set_(db, "gate.cookie_days", str(max(1, min(365, int(cookie_days)))))
    set_(db, "gate.bypass_private", "1" if bypass_private else "0")


def get_wx_config(db: Session) -> dict:
    """微信小程序案例同步配置（类型化）。

    开关只影响 NAS 侧定时任务是否执行推送；关闭时不会删除云端既有数据，
    避免「关一下开关把客户手上的分享卡片全变失效」。
    """
    raw = all_settings(db)
    return {
        "enabled": raw.get("wx.enabled", "0") == "1",
        "last_sync_at": raw.get("wx.last_sync_at", "") or "",
        "last_sync_result": raw.get("wx.last_sync_result", "") or "",
    }


def save_wx_config(db: Session, *, enabled: bool) -> None:
    set_(db, "wx.enabled", "1" if enabled else "0")
