"""R2 configuration, stored only beside the primary DB. No object data is proxied."""
import base64
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path
from dataclasses import dataclass, replace
from xml.etree import ElementTree as ET

from common.object_store import Creds, S3, StorageError
from server import key_vault
from server.cloud_space import CloudError, completion_etag, head_metadata, multipart_etag


def endpoint(origin, account):
    if account and not re.fullmatch("[a-f0-9]{32}", account):
        raise CloudError("KEY_REJECTED", "R2 账号编号无效", 400)
    url = (origin or f"https://{account}.r2.cloudflarestorage.com").rstrip("/")
    match = re.fullmatch(r"https://([0-9a-f]{32})(?:\.(?:eu|fedramp))?\.r2\.cloudflarestorage\.com", url)
    if not match or (account and account != match[1]):
        raise CloudError("STORE_UNREACHABLE", "R2 地址无效，请填写账号级 HTTPS 地址。", 400)
    return url


@dataclass(frozen=True, repr=False)
class Store:
    origin: str
    bucket: str
    creds: Creds
    tested_at: str = None
    error: str = None

    @classmethod
    def parse(cls, raw):
        url = endpoint(raw.get("endpoint"), raw.get("account_id"))
        bucket = raw.get("bucket") or ""
        if not re.fullmatch("[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
            raise CloudError("BUCKET_NOT_FOUND", "R2 存储桶名称无效", 400)
        access, secret = raw.get("access_key_id"), raw.get("secret_access_key")
        if not all(isinstance(v, str) and re.fullmatch(r"[!-~]{5,512}", v)
                   and v not in url and v not in bucket for v in (access, secret)):
            raise CloudError("KEY_REJECTED", "R2 密钥格式无效", 400)
        return cls(url, bucket, Creds(access, secret), raw.get("tested_at"), raw.get("error"))

    def client(self):
        return S3(self.origin, self.bucket, self.creds, region="auto", timeout=15)

    def private(self):
        # Only for the primary's 0600 file and the authenticated Unix socket.
        return dict(endpoint=self.origin, bucket=self.bucket, access_key_id=self.creds.access,
                    secret_access_key=self.creds._secret, tested_at=self.tested_at, error=self.error)

    def tested(self, at, error=None):
        return replace(self, tested_at=at, error=error)


def public(store):
    if store is None:
        return dict(configured=False, endpoint=None, bucket=None, key_hint=None, tested_at=None, ok=False, error=None)
    return dict(configured=True, endpoint=store.origin, bucket=store.bucket, key_hint=store.creds.access[-4:],
                tested_at=store.tested_at, ok=bool(store.tested_at and not store.error), error=store.error)


def path(db):
    return key_vault.material_path(db.path, "cloud-r2").with_name("cloud-r2.json")


def pending(db):
    return path(db).parent.parent / ".ha" / "r2-pending"


def replacement(db):
    """A takeover marker identifies the stale local copy, never a secret or an object URL."""
    try:
        with os.fdopen(os.open(pending(db), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            info = os.fstat(f.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 128):
                return None
            previous = json.loads(f.read(128))
        st = path(db).lstat()
        if previous == [st.st_ino, st.st_mtime_ns]:
            return None
        store = read(db)
        if store and store.tested_at and not store.error:
            return store
    except (OSError, ValueError, CloudError):
        return None


def read(db):
    target = path(db)
    try:
        if not target.parent.exists():
            return None
        key_vault._check_dir(target.parent)
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            st = os.fstat(handle.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
                    or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > 8192):
                raise ValueError()
            return Store.parse(json.load(handle))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError, CloudError, key_vault.KeyVaultUnavailable):
        raise CloudError("KEY_REJECTED", "读取 R2 私有配置失败，请检查文件及权限", 503) from None


def write(db, store):
    target = path(db)
    try:
        target.parent.mkdir(mode=0o700, exist_ok=True)
        key_vault._check_dir(target.parent)
        if store is None:
            target.unlink(missing_ok=True)
        else:
            with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False) as stream:
                try:
                    os.fchmod(stream.fileno(), 0o600)
                    json.dump(store.private(), stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(stream.name, target)
                finally:
                    Path(stream.name).unlink(missing_ok=True)
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except (OSError, key_vault.KeyVaultUnavailable):
        raise CloudError("STORE_UNREACHABLE", "写入 R2 私有配置失败，请检查目录权限", 503) from None


def _failure(exc, step):
    status = getattr(exc, "status", None)
    code = getattr(exc, "provider_code", "")
    if status == 404 or code == "NoSuchBucket":
        return CloudError("BUCKET_NOT_FOUND", f"{step}失败，未找到 R2 存储桶。", 400)
    if status == 401 or code in ("InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidToken"):
        return CloudError("KEY_REJECTED", f"{step}失败，R2 拒绝了密钥。请核对编号和密钥。", 400)
    if status == 403:
        return CloudError("NO_WRITE_PERMISSION", f"{step}失败，请检查 R2 桶的读写和删除权限", 403)
    return CloudError("STORE_UNREACHABLE", f"{step}失败，无法连接 R2 或返回数据不符", 502)


def _put(s3, key, data, query=None):
    digest = hashlib.md5(data, usedforsecurity=False)
    r = s3.request("PUT", key, query, data, extra={"Content-MD5": base64.b64encode(digest.digest()).decode()})
    if r.headers.get("etag", "").strip('"').lower() != digest.hexdigest():
        raise ValueError()
    return digest.hexdigest()


def probe(store, site):
    """Two tiny disposable probes. Never report a path, response body, header, or provider message."""
    s3 = store.client()
    first, second = [f"cloud/{site}/{secrets.token_hex(16)}" for _ in range(2)]
    data = secrets.token_bytes(64)
    step, uid = "写入测试对象", None
    cleanup = []
    try:
        cleanup.append(first)
        md5 = _put(s3, first, data)
        step = "HEAD 检查测试对象"
        if head_metadata(s3, first) != (len(data), md5):
            raise ValueError()
        step = "读回测试对象"
        if s3.request("GET", first).content != data:
            raise ValueError()
        step = "创建分段上传"
        uid = s3.start_multipart(second, "application/octet-stream")
        step = "上传测试分段"
        part = _put(s3, second, data, {"partNumber": 1, "uploadId": uid})
        step = "合并测试分段"
        cleanup.append(second)
        result = s3.complete_multipart(second, uid, [(1, f'"{part}"')])
        uid = None
        expected = multipart_etag([part])
        if completion_etag(result) != expected:
            raise ValueError()
        step = "HEAD 检查合并结果"
        if head_metadata(s3, second) != (len(data), expected):
            raise ValueError()
        step = "删除测试对象"
        while cleanup:
            s3.delete(cleanup[-1])
            cleanup.pop()
    except (StorageError, CloudError, ValueError, OSError) as exc:
        raise _failure(exc, step) from None
    finally:
        if uid:
            try:
                s3.abort_multipart(second, uid)
            except StorageError:
                pass
        for key in cleanup:
            try:
                s3.delete(key)
            except StorageError:
                pass


def occupied(store, prefix="cloud/"):
    """Also detect objects not yet reported by a mirror, including zero-byte files."""
    s3 = store.client()
    for tag, query in (("Contents", {"list-type": 2, "max-keys": 1}),
                       ("Upload", {"uploads": "", "max-uploads": 1})):
        try:
            response = s3.request("GET", "", query | {"prefix": prefix})
            root = ET.fromstring(response.content)
            if response.status_code != 200 or root.tag.split("}")[-1] not in (
                    "ListBucketResult", "ListMultipartUploadsResult"):
                raise ValueError()
            if root.find("{*}" + tag) is not None:
                return True
        except (StorageError, ValueError, ET.ParseError) as exc:
            raise _failure(exc, "核对 R2 桶占用") from None
    return False
