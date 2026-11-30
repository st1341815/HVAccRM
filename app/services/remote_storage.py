"""远端备份存储：S3 兼容对象存储 / WebDAV。

设计取舍（重要，改之前先读）：

1. **纯标准库实现**（`http.client` + `urllib.parse` + `xml.etree`），不引入 boto3 /
   webdavclient3。备份上传只需要 PUT / GET / LIST / DELETE 四个动作，SigV4 签名
   约 60 行可控；换来的是镜像不变胖、升级时不跟依赖打架。自托管场景最怕的
   就是「装个备份功能把主程序依赖搞崩」。
2. **本地优先，远端只作异地副本**：备份 zip 一律先落本地备份目录，再上传远端。
   远端绝不能当唯一存储——SQLite 在线备份需要本地文件句柄，对象存储给不了；
   恢复时也要能 `validate_archive` 再解压，走本地路径最省事。
3. **失败隔离**：上传失败不影响本地备份成功，只回写状态 + 日志（见 backup.sync_remote）。

S3 兼容面：AWS S3 / MinIO / 阿里云 OSS(S3 兼容) / 腾讯云 COS(S3 兼容) / 七牛 /
Backblaze B2 等。自建服务（MinIO 等）必须用 path-style（`endpoint/bucket/key`），
云厂商两者都支持。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import logging
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

log = logging.getLogger("crm.remote")

DEFAULT_TIMEOUT = 20        # 测试连接 / 列目录：快速失败，别把后台页面拖住
TRANSFER_TIMEOUT = 300      # 传 zip：慢速上行几百 MB 也可能几分钟，不能按 20 秒掐断
_CHUNK = 1 << 16
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
# 与 backup.ARCHIVE_PREFIX 保持一致：只认自己产出的备份，别动用户塞进同一目录的其它 zip。
ARCHIVE_PREFIX = "crm-backup-"
DAV_NS = "{DAV:}"


class RemoteError(Exception):
    """远端操作失败。消息面向用户，不含密钥原文。"""


# ------------------------------------------------------------------ 传输层
def _http(
    method: str,
    url: str,
    headers: dict | None = None,
    body=None,
    timeout: int = DEFAULT_TIMEOUT,
    dest: Path | None = None,
) -> tuple[int, dict, bytes]:
    """发一个 HTTP 请求，返回 (status, headers, body)。

    `body` 支持 bytes 或**带 seek 的文件对象**（流式发送，不整块进内存）；
    给了 `dest` 时响应体流式写入该文件（下载大 zip 不炸内存）。
    """
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise RemoteError("远端地址必须以 http:// 或 https:// 开头")
    if not parts.hostname:
        raise RemoteError("远端地址缺少主机名")

    hdrs = {k: str(v) for k, v in (headers or {}).items()}
    if body is not None and not any(k.lower() == "content-length" for k in hdrs):
        if isinstance(body, (bytes, bytearray)):
            hdrs["Content-Length"] = str(len(body))
        elif hasattr(body, "seek") and hasattr(body, "tell"):
            cur = body.tell()
            body.seek(0, 2)
            size = body.tell()
            body.seek(cur)
            hdrs["Content-Length"] = str(size)

    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=timeout)
    conn.blocksize = _CHUNK
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        if not any(k.lower() == "host" for k in hdrs):
            conn.putheader("Host", parts.netloc)
        for k, v in hdrs.items():
            conn.putheader(k, v)
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        rh = {k.lower(): v for k, v in resp.getheaders()}
        if dest is not None and resp.status < 400:
            with open(dest, "wb") as fh:
                while True:
                    chunk = resp.read(_CHUNK)
                    if not chunk:
                        break
                    fh.write(chunk)
            data = b""
        else:
            data = resp.read()
        return resp.status, rh, data
    except (OSError, UnicodeError, http.client.HTTPException) as exc:
        raise RemoteError(f"连接远端失败（{type(exc).__name__}: {exc}）") from exc
    finally:
        conn.close()


def _err_text(data: bytes) -> str:
    txt = (data or b"")[:400].decode("utf-8", "replace").strip()
    txt = " ".join(txt.split())
    return txt or "无响应内容"


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return ""
    try:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # pragma: no cover
        return ""


# ------------------------------------------------------------------ S3
def _signing_key(secret: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = hmac.new(("AWS4" + secret).encode(), date_stamp.encode(), hashlib.sha256).digest()
    k_region = hmac.new(k_date, region.encode(), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode(), hashlib.sha256).digest()
    return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()


def _q(s: str) -> str:
    """SigV4 的 RFC3986 编码（与 urllib 默认 safe='/' 不同：连 / 都要编）。"""
    return urllib.parse.quote(str(s), safe="-_.~")


class S3Client:
    """S3 兼容对象存储客户端（AWS SigV4）。"""

    kind = "s3"

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        prefix: str = "",
        path_style: bool = True,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        ep = (endpoint or "").strip()
        if not ep:
            raise RemoteError("S3 配置不完整：缺少 Endpoint")
        if "://" not in ep:
            ep = "https://" + ep
        u = urllib.parse.urlsplit(ep)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise RemoteError("S3 Endpoint 不合法（示例：https://s3.us-east-1.amazonaws.com 或 http://192.168.1.9:9000）")
        if not (bucket or "").strip():
            raise RemoteError("S3 配置不完整：缺少 Bucket")
        if not (access_key or "").strip() or not (secret_key or "").strip():
            raise RemoteError("S3 配置不完整：缺少 Access Key / Secret Key")

        self.scheme = u.scheme
        self.netloc = u.netloc
        self.base_path = u.path.rstrip("/")
        self.bucket = bucket.strip()
        self.access_key = access_key.strip()
        self.secret_key = secret_key.strip()
        self.region = (region or "us-east-1").strip() or "us-east-1"
        self.prefix = (prefix or "").strip().strip("/")
        self.path_style = bool(path_style)
        self.timeout = timeout

    # ---------------- 地址拼装
    def _host(self) -> str:
        return self.netloc if self.path_style else f"{self.bucket}.{self.netloc}"

    def _path(self, key: str = "") -> str:
        base = self.base_path
        if self.path_style:
            p = f"{base}/{_q(self.bucket)}"
        else:
            p = base
        if key:
            p = f"{p}/{urllib.parse.quote(key, safe='/-_.~')}"
        return p or "/"

    def _key(self, name: str) -> str:
        name = (name or "").lstrip("/")
        return f"{self.prefix}/{name}" if self.prefix else name

    # ---------------- 签名
    def _auth(self, method: str, key: str, query: str, payload_hash: str) -> dict:
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        host = self._host()
        headers = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
        signed = sorted(headers)
        canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in signed)
        signed_headers = ";".join(signed)
        canonical_request = "\n".join(
            [method, self._path(key), query, canonical_headers, signed_headers, payload_hash]
        )
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )
        sig = hmac.new(
            _signing_key(self.secret_key, date_stamp, self.region),
            string_to_sign.encode(),
            hashlib.sha256,
        ).hexdigest()
        return {
            "Host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={sig}"
            ),
        }

    def _request(
        self,
        method: str,
        key: str = "",
        query_pairs: list[tuple[str, str]] | None = None,
        body=None,
        payload_hash: str | None = None,
        extra_headers: dict | None = None,
        dest: Path | None = None,
        timeout: int | None = None,
    ) -> tuple[int, dict, bytes]:
        if payload_hash is None:
            if body is None:
                payload_hash = EMPTY_SHA256
            elif isinstance(body, (bytes, bytearray)):
                payload_hash = hashlib.sha256(bytes(body)).hexdigest()
            else:
                raise RemoteError("内部错误：流式上传需要先计算 payload 哈希")
        pairs = sorted((_q(k), _q(v)) for k, v in (query_pairs or []))
        cq = "&".join(f"{k}={v}" for k, v in pairs)
        url = f"{self.scheme}://{self._host()}{self._path(key)}" + (f"?{cq}" if cq else "")
        headers = self._auth(method, key, cq, payload_hash)
        if extra_headers:
            headers.update(extra_headers)
        return _http(method, url, headers=headers, body=body, timeout=timeout or self.timeout, dest=dest)

    # ---------------- 对外动作
    def test(self) -> str:
        # 用 ListObjects V1（不是 V2）：老一点的 S3 兼容实现只认 V1，
        # 而这里只验证「桶可达 + 有 ListBucket 权限」，V1 兼容面最广。
        status, _, data = self._request(
            "GET", "", [("max-keys", "1"), ("prefix", f"{self.prefix}/" if self.prefix else "")]
        )
        if status == 200:
            return f"S3 连接正常：bucket={self.bucket} 前缀={self.prefix or '(根)'}"
        raise RemoteError(f"S3 连接失败（HTTP {status}）：{_err_text(data)}")

    def upload(self, local: Path, name: str) -> str:
        key = self._key(name)
        payload_hash = _file_sha256(local)
        with open(local, "rb") as fh:
            status, _, data = self._request(
                "PUT",
                key,
                body=fh,
                payload_hash=payload_hash,
                extra_headers={"Content-Type": "application/zip"},
                timeout=TRANSFER_TIMEOUT,
            )
        if status not in (200, 201, 204):
            raise RemoteError(f"上传失败（HTTP {status}）：{_err_text(data)}")
        log.info("已上传备份到 S3：%s/%s", self.bucket, key)
        return f"s3://{self.bucket}/{key}"

    def list_backups(self) -> list[dict]:
        out: list[dict] = []
        marker = ""
        for _ in range(5):  # 最多 5000 个对象，远超实际需要
            q: list[tuple[str, str]] = [("prefix", f"{self.prefix}/" if self.prefix else "")]
            if marker:
                q.append(("marker", marker))
            status, _, data = self._request("GET", "", q)
            if status != 200:
                raise RemoteError(f"列目录失败（HTTP {status}）：{_err_text(data)}")
            root = ET.fromstring(data)
            ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
            entries = root.findall(f"{ns}Contents")
            for c in entries:
                k = c.findtext(f"{ns}Key") or ""
                if not k.rsplit("/", 1)[-1].startswith(ARCHIVE_PREFIX):
                    continue
                size = int(c.findtext(f"{ns}Size") or 0)
                lm = c.findtext(f"{ns}LastModified") or ""
                dt = None
                if lm:
                    try:
                        dt = datetime.fromisoformat(lm.replace("Z", "+00:00"))
                    except ValueError:
                        dt = None
                out.append({"name": k.rsplit("/", 1)[-1], "key": k, "size": size, "mtime": _fmt_dt(dt)})
                marker = k
            truncated = (root.findtext(f"{ns}IsTruncated") or "").lower() == "true"
            if not truncated or not entries:
                break
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return out

    def delete(self, name: str) -> None:
        key = self._key(name)
        status, _, data = self._request("DELETE", key)
        if status not in (200, 202, 204):
            raise RemoteError(f"删除远端文件失败（HTTP {status}）：{_err_text(data)}")

    def download(self, name: str, dest: Path) -> Path:
        key = self._key(name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        status, _, data = self._request("GET", key, dest=dest, timeout=TRANSFER_TIMEOUT)
        if status != 200:
            dest.unlink(missing_ok=True)
            raise RemoteError(f"下载失败（HTTP {status}）：{_err_text(data)}")
        return dest


# ------------------------------------------------------------------ WebDAV
class WebDAVClient:
    """WebDAV 客户端（Basic 认证，兼容坚果云 / Nextcloud / 群晖 / Alist）。"""

    kind = "webdav"

    def __init__(
        self,
        url: str,
        username: str = "",
        password: str = "",
        prefix: str = "",
        timeout: int = DEFAULT_TIMEOUT,
    ):
        base = (url or "").strip()
        if not base:
            raise RemoteError("WebDAV 配置不完整：缺少地址")
        if "://" not in base:
            base = "https://" + base
        u = urllib.parse.urlsplit(base)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise RemoteError("WebDAV 地址不合法（示例：https://dav.jianguoyun.com/dav/hvaccrm）")
        self.base = base.rstrip("/")
        self.username = (username or "").strip()
        self.password = password or ""
        self.prefix = (prefix or "").strip().strip("/")
        self.timeout = timeout

    def _dir_url(self) -> str:
        return f"{self.base}/{urllib.parse.quote(self.prefix, safe='/-_.~')}" if self.prefix else self.base

    def _url(self, name: str) -> str:
        return f"{self._dir_url()}/{urllib.parse.quote(name, safe='-_.~')}"

    def _headers(self, extra: dict | None = None) -> dict:
        h: dict[str, str] = {}
        if self.username or self.password:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            h["Authorization"] = f"Basic {token}"
        if extra:
            h.update(extra)
        return h

    def _ensure_dir(self) -> None:
        """逐级 MKCOL。已存在（405）视为成功，父目录缺失（409）视为错误。"""
        u = urllib.parse.urlsplit(self._dir_url())
        acc = ""
        for seg in [s for s in u.path.split("/") if s]:
            acc += "/" + seg
            url = f"{u.scheme}://{u.netloc}{urllib.parse.quote(acc, safe='/-_.~')}"
            status, _, data = _http("MKCOL", url, headers=self._headers(), timeout=self.timeout)
            if status in (200, 201, 204, 405, 301):
                continue
            raise RemoteError(f"创建 WebDAV 目录失败（HTTP {status}）：{_err_text(data)}")

    def test(self) -> str:
        body = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
        )
        status, _, data = _http(
            "PROPFIND",
            self._dir_url() + "/",
            headers=self._headers({"Depth": "0", "Content-Type": "application/xml; charset=utf-8"}),
            body=body,
            timeout=self.timeout,
        )
        if status in (207, 200):
            return f"WebDAV 连接正常：{self._dir_url()}"
        if status == 404:
            self._ensure_dir()
            return f"WebDAV 连接正常，已创建目录：{self._dir_url()}"
        if status in (401, 403):
            raise RemoteError(f"WebDAV 认证失败（HTTP {status}），请检查用户名 / 应用密码")
        raise RemoteError(f"WebDAV 连接失败（HTTP {status}）：{_err_text(data)}")

    def upload(self, local: Path, name: str) -> str:
        self._ensure_dir()
        with open(local, "rb") as fh:
            status, _, data = _http(
                "PUT",
                self._url(name),
                headers=self._headers({"Content-Type": "application/zip"}),
                body=fh,
                timeout=TRANSFER_TIMEOUT,
            )
        if status not in (200, 201, 204):
            raise RemoteError(f"上传失败（HTTP {status}）：{_err_text(data)}")
        log.info("已上传备份到 WebDAV：%s", self._url(name))
        return self._url(name)

    def list_backups(self) -> list[dict]:
        body = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<d:propfind xmlns:d="DAV:"><d:prop>'
            b"<d:getcontentlength/><d:getlastmodified/><d:resourcetype/>"
            b"</d:prop></d:propfind>"
        )
        status, _, data = _http(
            "PROPFIND",
            self._dir_url() + "/",
            headers=self._headers({"Depth": "1", "Content-Type": "application/xml; charset=utf-8"}),
            body=body,
            timeout=self.timeout,
        )
        if status == 404:
            return []
        if status not in (207, 200):
            raise RemoteError(f"列目录失败（HTTP {status}）：{_err_text(data)}")
        try:
            root = ET.fromstring(data)
        except ET.ParseError as exc:
            raise RemoteError(f"WebDAV 返回内容无法解析：{exc}") from exc

        out: list[dict] = []
        for resp in root.findall(f"{DAV_NS}response"):
            href = resp.findtext(f"{DAV_NS}href") or ""
            if not href:
                continue
            name = urllib.parse.unquote(href.rstrip("/").rsplit("/", 1)[-1])
            if not name.startswith(ARCHIVE_PREFIX):
                continue
            is_dir = resp.find(f".//{DAV_NS}collection") is not None
            if is_dir:
                continue
            size = 0
            for prop in resp.findall(f"{DAV_NS}propstat"):
                ln = prop.findtext(f".//{DAV_NS}getcontentlength")
                if ln and ln.strip().isdigit():
                    size = int(ln.strip())
                    break
            dt = None
            raw_lm = ""
            for prop in resp.findall(f"{DAV_NS}propstat"):
                t = prop.findtext(f".//{DAV_NS}getlastmodified")
                if t:
                    raw_lm = t.strip()
                    break
            if raw_lm:
                try:
                    dt = parsedate_to_datetime(raw_lm)
                except (TypeError, ValueError):
                    dt = None
            out.append({"name": name, "key": name, "size": size, "mtime": _fmt_dt(dt)})
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return out

    def delete(self, name: str) -> None:
        status, _, data = _http("DELETE", self._url(name), headers=self._headers(), timeout=self.timeout)
        if status not in (200, 202, 204):
            raise RemoteError(f"删除远端文件失败（HTTP {status}）：{_err_text(data)}")

    def download(self, name: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        status, _, data = _http(
            "GET", self._url(name), headers=self._headers(), timeout=TRANSFER_TIMEOUT, dest=dest
        )
        if status != 200:
            dest.unlink(missing_ok=True)
            raise RemoteError(f"下载失败（HTTP {status}）：{_err_text(data)}")
        return dest


# ------------------------------------------------------------------ 工厂
def make_client(cfg: dict, timeout: int = DEFAULT_TIMEOUT):
    """按配置造客户端。配置不完整抛 RemoteError（消息可直接展示给管理员）。"""
    kind = (cfg.get("type") or "none").lower()
    if kind == "s3":
        s3 = cfg.get("s3") or {}
        return S3Client(
            endpoint=s3.get("endpoint", ""),
            bucket=s3.get("bucket", ""),
            access_key=s3.get("access_key", ""),
            secret_key=s3.get("secret_key", ""),
            region=s3.get("region", "us-east-1"),
            prefix=cfg.get("prefix", ""),
            path_style=bool(s3.get("path_style", True)),
            timeout=timeout,
        )
    if kind == "webdav":
        wd = cfg.get("webdav") or {}
        return WebDAVClient(
            url=wd.get("url", ""),
            username=wd.get("username", ""),
            password=wd.get("password", ""),
            prefix=cfg.get("prefix", ""),
            timeout=timeout,
        )
    raise RemoteError("未选择远端存储类型（可选 S3 兼容对象存储 / WebDAV）")


def is_configured(cfg: dict) -> bool:
    kind = (cfg.get("type") or "none").lower()
    if kind == "s3":
        s3 = cfg.get("s3") or {}
        return bool(s3.get("endpoint") and s3.get("bucket") and s3.get("access_key") and s3.get("secret_key"))
    if kind == "webdav":
        wd = cfg.get("webdav") or {}
        return bool(wd.get("url"))
    return False


def kind_label(cfg: dict) -> str:
    return {"s3": "S3 兼容对象存储", "webdav": "WebDAV"}.get((cfg.get("type") or "none").lower(), "未启用")
