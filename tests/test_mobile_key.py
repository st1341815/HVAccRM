"""移动端 API Key：签发 / 校验 / 吊销 / 换设备凭证 / 免短信（不跳过密码）。

背景（13叔的需求）：手机 App 用 API Key 认证，**有 Key 就不需要短信验证码**；
但「设备可信」不等于「已经登录」——v1.19.0 把 Key 直接换成会话 Cookie，
结果输个 Key 就能进系统，等于绕过账号密码。v1.19.1 起改成：

    Key  →  `crm_device` Cookie（设备凭证）→ 只免短信，账号密码照输

本文件的断言就是这三件事的边界：设备凭证不下发会话、不通过鉴权、能免短信；
而升级前遗留的 `am=key` 会话一律判废。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import auth, gate
from app.db import get_db
from app.main import app
from app.models import MobileKey, User
from app.security import hash_password, make_device_token
from app.services import mobile_key as mk_svc
from app.services import settings as settings_svc

CFG_OFF = {"enabled": False, "path": "", "cookie_days": 30, "bypass_private": True, "ready": False}
EXT = ["crm.example.com"]


@pytest.fixture
def key_user(db):
    u = User(
        username="phoneuser", full_name="手机用户", password_hash=hash_password("Passw0rd123"),
        role="sales", data_scope="self", is_active=1,
    )
    db.add(u)
    db.flush()
    return u


@pytest.fixture
def webenv():
    """路由测试专用：TestClient 在独立线程里跑 app，内存 SQLite 的默认连接带
    `check_same_thread` 限制，跨线程会炸。这里用 StaticPool + 关掉该检查，
    让 fixture 线程与请求线程共用同一条内存库连接。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.models import Base

    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False, future=True)
    yield eng, Session
    eng.dispose()


@pytest.fixture
def webdb(webenv):
    _eng, Session = webenv
    s = Session()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def client(webenv):
    """把路由的 DB 依赖指到测试库，并关掉门牌（否则请求会被回成 404）。"""
    _eng, Session = webenv
    gate.set_config_for_tests(CFG_OFF)
    app.dependency_overrides[get_db] = lambda: Session()
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
        gate.set_config_for_tests(None)


@pytest.fixture
def web_user(webdb):
    u = User(
        username="phoneuser", full_name="手机用户", password_hash=hash_password("Passw0rd123"),
        role="sales", data_scope="self", is_active=1,
    )
    webdb.add(u)
    webdb.commit()
    return u


def _request(auth_method: str | None = None, host="crm.example.com", ip="1.2.3.4",
             device: str = "") -> Request:
    headers = [(b"host", host.encode())]
    if device:
        headers.append((b"cookie", f"crm_device={device}".encode()))
    req = Request(
        {
            "type": "http", "method": "POST", "path": "/login", "raw_path": b"/login",
            "root_path": "", "scheme": "https", "server": ("crm.example.com", 443),
            "client": (ip, 54321), "headers": headers, "query_string": b"",
        }
    )
    req.state.auth_method = auth_method or "pwd"
    return req


# ------------------------------------------------------------------ 服务层
def test_key_shape_and_prefix(db, key_user):
    plain, row = mk_svc.create(db, key_user, name="13 的手机", days=365)
    assert mk_svc.looks_like_key(plain)
    parts = plain.split("_")
    assert parts[0] == "hvcrm" and len(parts) == 3
    assert row.key_prefix == f"hvcrm_{parts[1]}"
    # 库里不存明文
    assert plain.split("_")[2] not in (row.key_hash or "")
    assert row.expires_at and row.expires_at > row.created_at


def test_verify_roundtrip_updates_trace(db, key_user):
    plain, row = mk_svc.create(db, key_user)
    got, err = mk_svc.verify(db, plain, ip="1.2.3.4", ua="HVAccRM-App/0.2.0")
    assert err is None and got.id == row.id
    assert got.last_ip == "1.2.3.4"
    assert got.last_used_at


def test_verify_rejects_garbage_and_wrong_secret(db, key_user):
    plain, _ = mk_svc.create(db, key_user)
    assert mk_svc.verify(db, "")[1] == "missing"
    assert mk_svc.verify(db, "hello")[1] == "invalid"
    # 前缀对、秘密错 —— 不能靠前缀蒙过去
    fake = plain.rsplit("_", 1)[0] + "_" + "0" * 32
    assert mk_svc.verify(db, fake)[1] == "invalid"


def test_revoked_and_expired(db, key_user):
    plain, row = mk_svc.create(db, key_user)
    mk_svc.revoke(db, row, actor_id=1)
    assert mk_svc.verify(db, plain)[1] == "revoked"

    plain2, row2 = mk_svc.create(db, key_user)
    row2.expires_at = "2000-01-01 00:00:00"
    db.flush()
    assert mk_svc.verify(db, plain2)[1] == "expired"


def test_disabled_user_key_refused(db, key_user):
    plain, _ = mk_svc.create(db, key_user)
    key_user.is_active = 0
    db.flush()
    assert mk_svc.verify(db, plain)[1] == "user_disabled"


def test_status_labels(db, key_user):
    _, row = mk_svc.create(db, key_user)
    assert mk_svc.status_of(row) == "active"
    mk_svc.revoke(db, row)
    assert mk_svc.status_of(row) == "revoked"


# ------------------------------------------------------------------ 路由
def test_session_endpoint_issues_device_cookie_only(client, webdb, web_user):
    """绑 Key 只发设备凭证，**绝不发会话 Cookie** —— v1.19.1 的核心边界。"""
    plain, _ = mk_svc.create(webdb, web_user)
    webdb.commit()
    resp = client.post("/api/mobile/session", headers={"X-API-Key": plain})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] and data["auth"] == "api_key"
    assert data["device"] is True and data["need_login"] is True
    assert data["login_url"] == "/login"
    assert data["user"]["username"] == "phoneuser"
    assert "crm_device" in resp.cookies
    assert "crm_session" not in resp.cookies

    # 拿着设备凭证问「我是谁」：依然未登录（设备被认可 ≠ 人已登录）
    who = client.get("/api/mobile/session")
    assert who.status_code == 401
    assert who.json()["device"] is True
    assert who.json()["relogin"] == "/login"


def test_session_endpoint_accepts_body_key(client, webdb, web_user):
    plain, _ = mk_svc.create(webdb, web_user)
    webdb.commit()
    resp = client.post("/api/mobile/session", json={"key": plain})
    assert resp.status_code == 200, resp.text
    assert "crm_device" in resp.cookies
    assert "crm_session" not in resp.cookies


def test_session_endpoint_rejects_bad_key(client):
    resp = client.post("/api/mobile/session", headers={"X-API-Key": "hvcrm_000000000000_" + "f" * 32})
    assert resp.status_code == 401
    assert resp.json()["error"] == "invalid"
    assert "crm_session" not in resp.cookies
    assert "crm_device" not in resp.cookies


def test_session_endpoint_rate_limited(client):
    from app.routers import mobile as mobile_mod

    mobile_mod._fails.clear()
    for _ in range(mobile_mod.FAIL_LIMIT):
        mobile_mod._record_fail("testclient")
    resp = client.post("/api/mobile/session", headers={"X-API-Key": "x"})
    assert resp.status_code == 429
    assert resp.json()["error"] == "rate_limited"
    mobile_mod._fails.clear()


def test_whoami_without_cookie(client):
    resp = client.get("/api/mobile/session")
    assert resp.status_code == 401
    assert resp.json()["relogin"] == "/login"
    assert resp.json()["device"] is False


def test_ping_needs_no_credentials(client):
    resp = client.get("/api/mobile/ping")
    assert resp.status_code == 200
    body = resp.json()
    assert "api_key" in body["auth"]
    # App 靠这两个字段判断「服务端是不是已经把 Key 降级成设备凭证」
    assert body["need_password"] is True and body["device_auth"] is True


def test_logout_clears_device_cookie(client, webdb, web_user):
    plain, _ = mk_svc.create(webdb, web_user)
    webdb.commit()
    assert client.post("/api/mobile/session", headers={"X-API-Key": plain}).status_code == 200
    assert client.get("/api/mobile/session").json()["device"] is True
    assert client.post("/api/mobile/logout").status_code == 200
    after = client.get("/api/mobile/session")
    assert after.status_code == 401
    assert after.json()["device"] is False


def test_legacy_key_session_is_dead(client, webdb, web_user):
    """升级前用 Key 换来的会话（am=key）必须立即失效，不能再免密进入系统。"""
    from app.security import make_session

    webdb.commit()
    token = make_session(web_user.id, int(web_user.session_version or 1), method="key")
    client.cookies.set("crm_session", token)
    resp = client.get("/api/mobile/session")
    assert resp.status_code == 401


# ------------------------------------------------------------ 免短信（但免不了密码）
def _enable_sms(db):
    settings_svc.set_(db, "sms.enabled", "1")
    settings_svc.set_(db, "sms.provider", "console")
    settings_svc.set_(db, "sms.external_domains", ",".join(EXT))
    db.flush()


def test_sms_required_without_device(db, key_user):
    _enable_sms(db)
    assert auth._sms_required(_request("pwd"), db) is True


def test_sms_skipped_for_trusted_device(db, key_user):
    """设备凭证有效 → 外网登录不发短信。密码那一关在调用本函数之前，不受影响。"""
    _enable_sms(db)
    _plain, row = mk_svc.create(db, key_user)
    db.flush()
    token = make_device_token(key_user.id, row.id)
    assert auth._sms_required(_request("pwd", device=token), db, key_user) is False


def test_device_of_another_user_does_not_help(db, key_user):
    """A 的设备凭证不能替 B 免短信——免短信资格是「用户 + 设备」双绑定。"""
    _enable_sms(db)
    other = User(
        username="other", full_name="另一个人", password_hash=hash_password("Passw0rd123"),
        role="sales", data_scope="self", is_active=1,
    )
    db.add(other)
    db.flush()
    _plain, row = mk_svc.create(db, key_user)
    db.flush()
    token = make_device_token(key_user.id, row.id)
    assert auth._sms_required(_request("pwd", device=token), db, other) is True


def test_revoked_key_kills_device_cookie(db, key_user):
    """吊销 Key 后设备凭证立刻失效：免短信资格不能比 Key 活得久。"""
    _enable_sms(db)
    _plain, row = mk_svc.create(db, key_user)
    db.flush()
    token = make_device_token(key_user.id, row.id)
    assert auth.device_ok(_request("pwd", device=token), db, key_user) is True
    mk_svc.revoke(db, row, actor_id=key_user.id)
    db.flush()
    assert auth.device_ok(_request("pwd", device=token), db, key_user) is False


def test_forged_device_cookie_rejected(db, key_user):
    """乱签的设备凭证一律不认（没有 APP_SECRET_KEY 就伪造不出来）。"""
    _enable_sms(db)
    assert auth.device_ok(_request("pwd", device="dev.1.999.deadbeef"), db, key_user) is False


def test_make_session_roundtrip_carries_method():
    from app.security import loads, make_session

    token = make_session(7, 3, method="key")
    data = loads(token)
    assert data["uid"] == 7 and data["am"] == "key"
    # 默认仍是 pwd，老 Cookie（没有 am 字段）按 pwd 处理
    assert loads(make_session(7, 3))["am"] == "pwd"


def test_one_time_plaintext_stash():
    plain, _prefix = mk_svc.make_key()
    token = mk_svc.stash_new_key(plain)
    first = mk_svc.take_new_key(token)
    assert first and first["plaintext"] == plain
    assert mk_svc.take_new_key(token) is None  # 只能取一次
    assert mk_svc.take_new_key("nope") is None


def test_stash_expires(monkeypatch):
    plain, _ = mk_svc.make_key()
    token = mk_svc.stash_new_key(plain)
    real = time.time
    monkeypatch.setattr(mk_svc.time, "time", lambda: real() + mk_svc._NEW_TTL + 1)
    assert mk_svc.take_new_key(token) is None


def test_mobile_key_persisted_not_plaintext(db, key_user):
    plain, row = mk_svc.create(db, key_user)
    db.commit()
    stored = db.query(MobileKey).filter(MobileKey.key_prefix == row.key_prefix).one()
    secret = plain.split("_")[2]
    assert secret not in (stored.key_hash or "")
    assert len(stored.key_hash) == 64
