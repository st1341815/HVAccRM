"""远端备份存储：S3 寻址/签名、WebDAV 请求构造、上传失败隔离、密钥不入备份。

不连真网络——统一 monkeypatch `remote_storage._http`，只验「发出去的请求长什么样」。
"""
from __future__ import annotations

import hashlib
import sqlite3

import pytest

from app.services import backup as backup_svc
from app.services import remote_storage as rs
from app.services import settings as settings_svc


def _s3(**kw) -> rs.S3Client:
    base = dict(
        endpoint="https://s3.us-east-1.amazonaws.com",
        bucket="my-bucket",
        access_key="AKIATEST",
        secret_key="secret123",
        region="us-east-1",
        prefix="hvaccrm",
        path_style=True,
    )
    base.update(kw)
    return rs.S3Client(**base)


# ------------------------------------------------------------------ S3
def test_s3_path_style_addressing(monkeypatch, tmp_path):
    calls: list[dict] = []

    def fake(method, url, headers=None, body=None, timeout=30, dest=None):
        calls.append({"method": method, "url": url, "headers": headers or {}})
        return 200, {}, b""

    monkeypatch.setattr(rs, "_http", fake)
    f = tmp_path / "crm-backup-20260101-030000.zip"
    f.write_bytes(b"ZIPDATA")

    target = _s3().upload(f, f.name)

    assert target == "s3://my-bucket/hvaccrm/crm-backup-20260101-030000.zip"
    assert calls[0]["method"] == "PUT"
    assert calls[0]["url"] == (
        "https://s3.us-east-1.amazonaws.com/my-bucket/hvaccrm/crm-backup-20260101-030000.zip"
    )
    h = calls[0]["headers"]
    assert h["x-amz-content-sha256"] == hashlib.sha256(b"ZIPDATA").hexdigest()
    assert "Credential=AKIATEST/" in h["Authorization"]
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date" in h["Authorization"]
    assert "/us-east-1/s3/aws4_request" in h["Authorization"]


def test_s3_virtual_hosted_addressing(monkeypatch, tmp_path):
    seen = {}

    def fake(method, url, headers=None, body=None, timeout=30, dest=None):
        seen["url"] = url
        seen["host"] = headers["Host"]
        return 200, {}, b""

    monkeypatch.setattr(rs, "_http", fake)
    f = tmp_path / "a.zip"
    f.write_bytes(b"Z")
    _s3(path_style=False).upload(f, "a.zip")

    assert seen["url"] == "https://my-bucket.s3.us-east-1.amazonaws.com/hvaccrm/a.zip"
    assert seen["host"] == "my-bucket.s3.us-east-1.amazonaws.com"


def test_s3_no_prefix_goes_to_bucket_root(monkeypatch, tmp_path):
    seen = {}

    def fake(method, url, headers=None, body=None, timeout=30, dest=None):
        seen["url"] = url
        return 200, {}, b""

    monkeypatch.setattr(rs, "_http", fake)
    f = tmp_path / "a.zip"
    f.write_bytes(b"Z")
    _s3(prefix="").upload(f, "a.zip")
    assert seen["url"] == "https://s3.us-east-1.amazonaws.com/my-bucket/a.zip"


def test_s3_list_parses_xml_and_skips_non_zip(monkeypatch):
    xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        b"<IsTruncated>false</IsTruncated>"
        b"<Contents><Key>hvaccrm/crm-backup-20260101-030000.zip</Key><Size>1234</Size>"
        b"<LastModified>2026-01-01T03:00:00.000Z</LastModified></Contents>"
        b"<Contents><Key>hvaccrm/notes.txt</Key><Size>1</Size>"
        b"<LastModified>2026-01-01T03:00:00.000Z</LastModified></Contents>"
        b"</ListBucketResult>"
    )
    monkeypatch.setattr(rs, "_http", lambda *a, **k: (200, {}, xml))

    items = _s3().list_backups()

    assert [i["name"] for i in items] == ["crm-backup-20260101-030000.zip"]
    assert items[0]["size"] == 1234
    assert items[0]["key"] == "hvaccrm/crm-backup-20260101-030000.zip"


def test_s3_list_error_raises(monkeypatch):
    monkeypatch.setattr(rs, "_http", lambda *a, **k: (403, {}, b"<Error>AccessDenied</Error>"))
    with pytest.raises(rs.RemoteError) as exc:
        _s3().list_backups()
    assert "403" in str(exc.value)


def test_s3_endpoint_without_scheme_defaults_to_https(monkeypatch, tmp_path):
    seen = {}

    def fake(method, url, headers=None, body=None, timeout=30, dest=None):
        seen["url"] = url
        return 200, {}, b""

    monkeypatch.setattr(rs, "_http", fake)
    f = tmp_path / "a.zip"
    f.write_bytes(b"Z")
    _s3(endpoint="minio.local:9000", path_style=True).upload(f, "a.zip")
    assert seen["url"].startswith("https://minio.local:9000/my-bucket/")


# ------------------------------------------------------------------ WebDAV
def test_webdav_upload_creates_dirs_then_puts(monkeypatch, tmp_path):
    calls: list[tuple[str, str]] = []

    def fake(method, url, headers=None, body=None, timeout=30, dest=None):
        calls.append((method, url))
        if method == "MKCOL":
            return 405, {}, b""  # 已存在
        return 201, {}, b""

    monkeypatch.setattr(rs, "_http", fake)
    c = rs.WebDAVClient(
        url="https://dav.example.com/dav/backup", username="u", password="p", prefix="hvaccrm"
    )
    f = tmp_path / "b.zip"
    f.write_bytes(b"ZIP")
    c.upload(f, "b.zip")

    mkcols = [u for m, u in calls if m == "MKCOL"]
    assert mkcols == [
        "https://dav.example.com/dav",
        "https://dav.example.com/dav/backup",
        "https://dav.example.com/dav/backup/hvaccrm",
    ]
    assert calls[-1] == ("PUT", "https://dav.example.com/dav/backup/hvaccrm/b.zip")


def test_webdav_basic_auth_header():
    c = rs.WebDAVClient(url="https://dav.example.com/dav", username="u", password="p")
    assert c._headers()["Authorization"].startswith("Basic ")
    assert rs.WebDAVClient(url="https://dav.example.com/dav")._headers() == {}


def test_webdav_list_parses_propfind(monkeypatch):
    xml = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<d:multistatus xmlns:d="DAV:">'
        b"<d:response><d:href>/dav/backup/hvaccrm/</d:href>"
        b"<d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>"
        b"<d:response><d:href>/dav/backup/hvaccrm/crm-backup-20260101-030000.zip</d:href>"
        b"<d:propstat><d:prop><d:getcontentlength>2048</d:getcontentlength>"
        b"<d:getlastmodified>Thu, 01 Jan 2026 03:00:00 GMT</d:getlastmodified>"
        b"<d:resourcetype/></d:prop></d:propstat></d:response>"
        b"<d:response><d:href>/dav/backup/hvaccrm/readme.txt</d:href>"
        b"<d:propstat><d:prop><d:getcontentlength>3</d:getcontentlength>"
        b"<d:resourcetype/></d:prop></d:propstat></d:response>"
        b"</d:multistatus>"
    )
    monkeypatch.setattr(rs, "_http", lambda *a, **k: (207, {}, xml))

    items = rs.WebDAVClient(url="https://dav.example.com/dav/backup", prefix="hvaccrm").list_backups()

    assert [i["name"] for i in items] == ["crm-backup-20260101-030000.zip"]
    assert items[0]["size"] == 2048


def test_webdav_list_missing_dir_is_empty(monkeypatch):
    monkeypatch.setattr(rs, "_http", lambda *a, **k: (404, {}, b""))
    assert rs.WebDAVClient(url="https://dav.example.com/dav", prefix="x").list_backups() == []


def test_webdav_auth_failure_is_explicit(monkeypatch):
    monkeypatch.setattr(rs, "_http", lambda *a, **k: (401, {}, b""))
    with pytest.raises(rs.RemoteError) as exc:
        rs.WebDAVClient(url="https://dav.example.com/dav").test()
    assert "认证失败" in str(exc.value)


# ------------------------------------------------------------------ 工厂 / 配置
_GOLDEN_STAMP = (2026, 11, 30, 11, 55, 2)
# 期望签名由 botocore 的 S3SigV4Auth 在 20261130T115502Z 生成（一次性交叉校验后固化）。
# 手写 SigV4 最怕「格式对、字节错」——上线才发现 403，所以留一组 golden 值兜底。
_S3_GOLDEN = [
    ("PUT", "hvaccrm/a.zip", "", True,
     "be2c13717abc75148ce8a34dd71f9eb3ee3432bd07de01acb34da9bb85f81259"),
    ("GET", "", "max-keys=1&prefix=hvaccrm%2F", True,
     "98820ad4adf04fb9e59613f9ba80d39e042235b2e13d4944de5a3ace84cdeff9"),
    ("GET", "hvaccrm/a.zip", "", False,
     "7ceb6e08552a1db729beeb9b3bba2712108699c511234f1874ec55724a50de49"),
    ("PUT", "hvaccrm/日志.zip", "", True,
     "3bec96baf131fceaecae02f96e9f4b45cfa1f1b782761a583d9e8c6421a819a0"),
]


def test_s3_signature_matches_golden(monkeypatch):
    from datetime import datetime, timezone

    stamp = datetime(*_GOLDEN_STAMP, tzinfo=timezone.utc)

    class FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp

    monkeypatch.setattr(rs, "datetime", FrozenDT)
    for method, key, query, path_style, expected in _S3_GOLDEN:
        client = _s3(prefix="", path_style=path_style)
        got = client._auth(method, key, query, rs.EMPTY_SHA256)["Authorization"].split("Signature=")[-1]
        assert got == expected, f"{method} {key or '(bucket)'} 签名与 botocore 基准不一致"


def test_make_client_rejects_incomplete_config():
    with pytest.raises(rs.RemoteError):
        rs.make_client({"type": "s3", "s3": {"endpoint": ""}})
    with pytest.raises(rs.RemoteError):
        rs.make_client({"type": "none"})


def test_remote_config_override_keeps_saved_secret(db):
    settings_svc.save_remote_config(
        db, {"backup.remote.type": "s3", "backup.remote.s3.secret_key": "SAVED"}
    )
    db.flush()
    cfg = settings_svc.get_remote_config(db, {"backup.remote.s3.bucket": "b1"})
    assert cfg["s3"]["bucket"] == "b1"
    assert cfg["s3"]["secret_key"] == "SAVED"   # 表单留空 = 沿用已存值


def test_remote_config_defaults(db):
    cfg = settings_svc.get_remote_config(db)
    assert cfg["enabled"] is False
    assert cfg["type"] == "none"
    assert cfg["keep"] == 10
    assert cfg["s3"]["path_style"] is True


# ------------------------------------------------------------------ 上传失败隔离
class _FakeClient:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.uploaded: list[str] = []
        self.deleted: list[str] = []

    def upload(self, local, name):
        if self.fail:
            raise rs.RemoteError("S3 连接失败（HTTP 403）")
        self.uploaded.append(name)
        return f"s3://my-bucket/{name}"

    def list_backups(self):
        return [{"name": "a.zip"}, {"name": "b.zip"}, {"name": "c.zip"}]

    def delete(self, name):
        self.deleted.append(name)


def _enable_remote(db, **extra):
    cfg = {
        "backup.remote.enabled": "1",
        "backup.remote.type": "s3",
        "backup.remote.keep": "2",
        "backup.remote.s3.endpoint": "https://s3.example.com",
        "backup.remote.s3.bucket": "my-bucket",
        "backup.remote.s3.access_key": "AK",
        "backup.remote.s3.secret_key": "SK",
    }
    cfg.update(extra)
    settings_svc.save_remote_config(db, cfg)
    db.flush()


def test_sync_remote_skips_when_disabled(db, tmp_path):
    out = backup_svc.sync_remote(db, tmp_path / "x.zip")
    assert out["skipped"] is True
    assert out["uploaded"] is False


def test_sync_remote_uploads_and_prunes(db, tmp_path, monkeypatch):
    _enable_remote(db)
    fake = _FakeClient()
    monkeypatch.setattr(rs, "make_client", lambda cfg, timeout=rs.DEFAULT_TIMEOUT: fake)

    f = tmp_path / "crm-backup-20260101-030000.zip"
    f.write_bytes(b"ZIP")
    out = backup_svc.sync_remote(db, f)

    assert out["uploaded"] is True
    assert out["pruned"] == 1
    assert fake.uploaded == ["crm-backup-20260101-030000.zip"]
    assert fake.deleted == ["c.zip"]           # 保留最近 2 份
    assert settings_svc.get(db, "backup.remote.last_result").startswith("✅")


def test_sync_remote_failure_never_raises(db, tmp_path, monkeypatch):
    _enable_remote(db)
    fake = _FakeClient(fail=True)
    monkeypatch.setattr(rs, "make_client", lambda cfg, timeout=rs.DEFAULT_TIMEOUT: fake)

    f = tmp_path / "crm-backup-20260101-030000.zip"
    f.write_bytes(b"ZIP")
    out = backup_svc.sync_remote(db, f)

    assert out["uploaded"] is False
    assert "403" in out["error"]
    assert settings_svc.get(db, "backup.remote.last_result").startswith("❌")


# ------------------------------------------------------------------ 密钥不入备份
def test_remote_secrets_scrubbed_from_backup_copy(tmp_path):
    db_file = tmp_path / "crm.db"
    con = sqlite3.connect(db_file)
    con.execute('CREATE TABLE app_settings ("key" TEXT PRIMARY KEY, value TEXT)')
    con.executemany(
        "INSERT INTO app_settings VALUES (?,?)",
        [
            ("backup.remote.s3.secret_key", "S3SECRET"),
            ("backup.remote.webdav.password", "DAVPASS"),
            ("backup.remote.s3.bucket", "keepme"),
        ],
    )
    con.commit()
    con.close()

    backup_svc._scrub_secrets(db_file)

    con = sqlite3.connect(db_file)
    rows = dict(con.execute("SELECT key, value FROM app_settings").fetchall())
    con.close()
    assert "backup.remote.s3.secret_key" not in rows
    assert "backup.remote.webdav.password" not in rows
    assert rows["backup.remote.s3.bucket"] == "keepme"


# ------------------------------------------------------------------ 页面渲染冒烟
def _page_html(db, user, remote_flag: str = "") -> str:
    """直接调视图函数渲染备份页——防「模板变量名写错 → 整页白屏」。"""
    from starlette.requests import Request

    from app.main import app
    from app.routers.admin import backups_page

    scope = {
        "type": "http", "method": "GET", "path": "/admin/backups", "raw_path": b"/admin/backups",
        "query_string": b"", "headers": [], "app": app, "scheme": "http", "server": ("testserver", 80),
        "root_path": "", "client": ("127.0.0.1", 12345),
    }
    req = Request(scope)
    req.state.user = user
    req.state.security = {"level": "ok", "reason": ""}
    return backups_page(req, remote=remote_flag, db=db, user=user).body.decode()


def test_backups_page_renders_remote_card(db, admin):
    html = _page_html(db, admin)
    assert "异地副本（对象存储 S3 / WebDAV）" in html
    assert "S3 兼容对象存储" in html and "WebDAV" in html
    assert "测试连接" in html and "path-style" in html
    # 未选类型时不去列远端，也不显示远端列表卡片
    assert "远端备份（" not in html


def test_backups_page_masks_remote_secrets(db, admin):
    settings_svc.save_remote_config(
        db,
        {
            "backup.remote.enabled": "1",
            "backup.remote.type": "s3",
            "backup.remote.prefix": "hvaccrm",
            "backup.remote.s3.endpoint": "https://s3.example.com",
            "backup.remote.s3.bucket": "b",
            "backup.remote.s3.access_key": "AKIATEST",
            "backup.remote.s3.secret_key": "SECRET1234",
            "backup.remote.webdav.password": "DAVPASS99",
        },
    )
    db.flush()
    html = _page_html(db, admin)
    assert "SECRET1234" not in html          # 明文密钥绝不回显
    assert "DAVPASS99" not in html
    assert "****1234" in html                # 只回显末 4 位
    assert "上传最新备份到远端" in html


# ------------------------------------------------------------------ 端到端（本地假服务）
@pytest.fixture
def fake_server():
    """最小 WebDAV / S3 假服务，验证「发出去的请求服务端真的读得懂」。

    手写 HTTP 客户端最容易栽在细节上（Content-Length、Host、path 编码、PROPFIND 的
    XML 命名空间）。这里用标准库起一个真 socket，不依赖外网。
    """
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    store: dict[str, bytes | None] = {}
    seen: list[tuple[str, str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # 静音
            pass

        def _body(self) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_MKCOL(self):
            seen.append(("MKCOL", self.path, dict(self.headers)))
            p = self.path.rstrip("/")
            if p in store:
                self._send(405)
            else:
                store[p] = None
                self._send(201)

        def do_PUT(self):
            store[self.path] = self._body()
            seen.append(("PUT", self.path, dict(self.headers)))
            self._send(201)

        def do_PROPFIND(self):
            self._body()
            seen.append(("PROPFIND", self.path, dict(self.headers)))
            base = self.path.rstrip("/")
            if not any(k.startswith(base) for k in store):
                self._send(404)
                return
            items = "".join(
                f"<d:response><d:href>{k}</d:href><d:propstat><d:prop>"
                f"<d:getcontentlength>{len(v)}</d:getcontentlength>"
                f"<d:getlastmodified>Mon, 30 Nov 2026 11:55:02 GMT</d:getlastmodified>"
                f"<d:resourcetype/></d:prop></d:propstat></d:response>"
                for k, v in store.items()
                if v is not None and k.startswith(base + "/")
            )
            xml = f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{items}</d:multistatus>'
            self._send(207, xml.encode(), "application/xml")

        def do_GET(self):
            seen.append(("GET", self.path, dict(self.headers)))
            # 只有「桶根 / 带 query」才是 ListObjects，object 路径要落到下面走 200
            if self.path.startswith("/mybucket") and ("?" in self.path or self.path.rstrip("/") == "/mybucket"):
                items = "".join(
                    f"<Contents><Key>{k.lstrip('/')}</Key><Size>{len(v)}</Size>"
                    f"<LastModified>2026-11-30T11:55:02.000Z</LastModified></Contents>"
                    for k, v in store.items()
                    if v is not None
                )
                xml = (
                    '<?xml version="1.0"?><ListBucketResult '
                    f'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>false</IsTruncated>'
                    f"{items}</ListBucketResult>"
                )
                self._send(200, xml.encode(), "application/xml")
                return
            if self.path in store and store[self.path] is not None:
                self._send(200, store[self.path], "application/zip")
            else:
                self._send(404)

        def do_DELETE(self):
            seen.append(("DELETE", self.path, dict(self.headers)))
            store.pop(self.path, None)
            self._send(204)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", store, seen
    finally:
        srv.shutdown()
        srv.server_close()


def test_webdav_end_to_end(fake_server, tmp_path):
    base, store, seen = fake_server
    payload = b"ZIPDATA" * 20000  # ~140KB，顺带验证流式发送
    local = tmp_path / "crm-backup-20260101-030000.zip"
    local.write_bytes(payload)

    wd = rs.WebDAVClient(url=f"{base}/dav/backup", username="u", password="p", prefix="hvaccrm")
    assert "连接正常" in wd.test()
    target = wd.upload(local, local.name)
    assert target == f"{base}/dav/backup/hvaccrm/crm-backup-20260101-030000.zip"

    put = [x for x in seen if x[0] == "PUT"][-1]
    assert put[2]["Content-Length"] == str(len(payload))
    assert put[2]["Authorization"].startswith("Basic ")
    # MKCOL 必须逐级建（父目录不存在时 PUT 会 409）
    assert [p for m, p, _ in seen if m == "MKCOL"][:3] == ["/dav", "/dav/backup", "/dav/backup/hvaccrm"]

    items = wd.list_backups()
    assert [(i["name"], i["size"]) for i in items] == [(local.name, len(payload))]

    out = tmp_path / "pulled.zip"
    wd.download(local.name, out)
    assert out.read_bytes() == payload

    wd.delete(local.name)
    assert wd.list_backups() == []


def test_s3_end_to_end(fake_server, tmp_path):
    base, store, seen = fake_server
    payload = b"ZIPDATA" * 20000
    local = tmp_path / "crm-backup-20260101-030000.zip"
    local.write_bytes(payload)

    s3 = rs.S3Client(
        endpoint=base, bucket="mybucket", access_key="AK", secret_key="SK",
        region="us-east-1", prefix="hvaccrm", path_style=True,
    )
    assert "连接正常" in s3.test()
    assert s3.upload(local, local.name) == f"s3://mybucket/hvaccrm/{local.name}"

    put = [x for x in seen if x[0] == "PUT"][-1]
    assert put[1] == f"/mybucket/hvaccrm/{local.name}"
    assert put[2]["Content-Length"] == str(len(payload))
    assert put[2]["Host"].startswith("127.0.0.1")

    items = s3.list_backups()
    assert [(i["name"], i["size"]) for i in items] == [(local.name, len(payload))]

    out = tmp_path / "pulled.zip"
    s3.download(local.name, out)
    assert out.read_bytes() == payload

    s3.delete(local.name)
    assert s3.list_backups() == []
