"""task attachments in shared S3 storage.

Objects live at <prefix>/<project>/<task id>/<attachment id>-<name> (prefix orchestrator-files, bucket and
endpoint from deployment settings; path-style SigV4, us-east-1). The scheduler never carries file bytes: it signs
short-lived URLs (PUT to upload, one URL per part for big files; GET to download) and makes the few small
calls itself (start / complete / abort a multipart upload, HEAD to check the size, DELETE when expired).

Credentials: read from the scheduler machine's own file (default ~/.config/agent-runtime/s3.env, lines like
"- AccessKey: ..." / "- SecretKey: ..." or KEY=VALUE), kept in memory only. The secret key never leaves this
module: not in any response, log line, exception or repr. The access key id is part of every presigned URL by
design (that is how S3 knows which key signed it); it is not a secret on its own.
"""
import hashlib
import hmac
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit

import httpx

UNSIGNED = "UNSIGNED-PAYLOAD"


class StorageError(Exception):
    """Message built from trusted text only (never a URL, header, credential or S3 response body)."""

    status = None   # the storage's HTTP status for STORAGE_REJECTED (a number, never the response body)

    def __init__(self, code: str, msg: str = ""):
        super().__init__(msg or code)
        self.code = code


class Creds:
    __slots__ = ("access", "_secret")

    def __init__(self, access: str, secret: str):
        self.access, self._secret = access, secret

    def __repr__(self) -> str:  # never shows the secret (nor the access key)
        return "Creds(<hidden>)"

    __str__ = __repr__


def load_creds(path: Path) -> Creds:
    """Parse the credential file. Errors name the problem, never the content."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise StorageError("STORAGE_CREDS", "storage credential file is not readable") from None
    fields = {}
    for line in text.splitlines():
        m = re.fullmatch(r"\s*(?:[-*]\s*)?(\w+)\s*[:=]\s*(.*?)\s*", line)
        if m:
            fields[m.group(1).lower().replace("_", "")] = m.group(2).strip("'\"`")
    access = fields.get("awsaccesskeyid") or fields.get("accesskeyid") or fields.get("accesskey")
    secret = fields.get("awssecretaccesskey") or fields.get("secretaccesskey") or fields.get("secretkey")
    if not access or not secret:
        raise StorageError("STORAGE_CREDS", "storage credential file lacks an access key or secret key")
    return Creds(access, secret)


def _q(s: str) -> str:
    return quote(s, safe="-_.~")


def _signing_key(secret: str, day: str, region: str) -> bytes:
    k = ("AWS4" + secret).encode()
    for v in (day, region, "s3", "aws4_request"):
        k = hmac.digest(k, v.encode(), "sha256")
    return k


class S3:
    def __init__(self, endpoint: str, bucket: str, creds: Creds, region: str = "us-east-1", timeout: float = 30):
        p = urlsplit(endpoint)
        if p.scheme not in ("http", "https") or not p.hostname or p.path not in ("", "/") or p.query:
            raise StorageError("STORAGE_CONFIG", "storage endpoint must be an http(s) origin")
        if p.scheme == "http" and p.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise StorageError("STORAGE_CONFIG", "plain http storage only on this machine (tests)")
        self.origin, self.host = f"{p.scheme}://{p.netloc}", p.netloc
        self.bucket, self.region, self._creds, self.timeout = bucket, region, creds, timeout

    def __repr__(self) -> str:
        return f"S3({self.origin}, {self.bucket})"

    def path(self, key: str) -> str:
        return "/" + _q(self.bucket) + "/" + quote(key, safe="/-_.~")

    def _scope(self, t: datetime) -> tuple[str, str, str]:
        day, stamp = t.strftime("%Y%m%d"), t.strftime("%Y%m%dT%H%M%SZ")
        return day, stamp, f"{day}/{self.region}/s3/aws4_request"

    def presign(self, method: str, key: str, expires: int, query: Optional[dict] = None,
                at: Optional[datetime] = None) -> str:
        """A URL anyone holding it may use for `expires` seconds (1 .. 7 days), for this one method + key."""
        t = at or datetime.now(timezone.utc)
        day, stamp, scope = self._scope(t)
        q = {str(k): str(v) for k, v in (query or {}).items()}
        q |= {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{self._creds.access}/{scope}",
              "X-Amz-Date": stamp, "X-Amz-Expires": str(max(1, min(int(expires), 604800))),
              "X-Amz-SignedHeaders": "host"}
        qs = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(q.items()))
        canonical = "\n".join((method, self.path(key), qs, f"host:{self.host}\n", "host", UNSIGNED))
        to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()))
        sig = hmac.new(_signing_key(self._creds._secret, day, self.region), to_sign.encode(), "sha256").hexdigest()
        return f"{self.origin}{self.path(key)}?{qs}&X-Amz-Signature={sig}"

    def request(self, method: str, key: str, query: Optional[dict] = None, body: bytes = b"",
                content_type: Optional[str] = None, extra: Optional[dict] = None) -> httpx.Response:
        """A signed call made by the scheduler itself (header auth). Raises StorageError on failure.
        `extra`: more request headers, sent but not signed."""
        t = datetime.now(timezone.utc)
        day, stamp, scope = self._scope(t)
        q = {str(k): str(v) for k, v in (query or {}).items()}
        qs = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(q.items()))
        ph = hashlib.sha256(body).hexdigest()
        headers = {"host": self.host, "x-amz-content-sha256": ph, "x-amz-date": stamp}
        if content_type:
            headers["content-type"] = content_type
        signed = ";".join(sorted(headers))
        canonical = "\n".join((method, self.path(key), qs, "".join(f"{h}:{headers[h]}\n" for h in sorted(headers)),
                               signed, ph))
        to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()))
        sig = hmac.new(_signing_key(self._creds._secret, day, self.region), to_sign.encode(), "sha256").hexdigest()
        headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={self._creds.access}/{scope}, "
                                    f"SignedHeaders={signed}, Signature={sig}")
        url = self.origin + self.path(key) + (f"?{qs}" if qs else "")
        try:
            r = httpx.request(method, url, headers={k: v for k, v in headers.items() if k != "host"} | (extra or {}),
                              content=body if body else None, timeout=self.timeout, follow_redirects=False)
        except httpx.HTTPError:
            raise StorageError("STORAGE_UNREACHABLE", f"storage {method} failed (network)") from None
        if r.status_code >= 300 and not (method in ("HEAD", "DELETE", "GET") and r.status_code == 404):
            err = StorageError("STORAGE_REJECTED", f"storage {method} answered {r.status_code}")
            err.status = r.status_code
            # Map only known provider codes. Never retain a literal error body or credentials.
            if len(r.content) <= 16384:
                try:
                    code = ET.fromstring(r.content).findtext("{*}Code")
                    if code in {"NoSuchBucket", "InvalidAccessKeyId", "InvalidToken", "SignatureDoesNotMatch"}:
                        err.provider_code = code
                except ET.ParseError:
                    pass
            raise err
        return r

    # ---- the calls the scheduler makes itself
    def start_multipart(self, key: str, mime: str) -> str:
        r = self.request("POST", key, {"uploads": ""}, content_type=mime or "application/octet-stream")
        try:
            upload_id = ET.fromstring(r.content).findtext("{*}UploadId") or ET.fromstring(r.content).findtext("UploadId")
        except ET.ParseError:
            upload_id = None
        if not upload_id:
            raise StorageError("STORAGE_REJECTED", "storage gave no upload id")
        return upload_id

    def complete_multipart(self, key: str, upload_id: str, parts: list[tuple[int, str]]) -> httpx.Response:
        root = ET.Element("CompleteMultipartUpload")
        for n, etag in sorted(parts):
            p = ET.SubElement(root, "Part")
            ET.SubElement(p, "PartNumber").text = str(n)
            ET.SubElement(p, "ETag").text = etag
        r = self.request("POST", key, {"uploadId": upload_id}, ET.tostring(root), "application/xml")
        if b"CompleteMultipartUploadResult" not in r.content:  # S3 can answer 200 with an <Error> body
            raise StorageError("STORAGE_REJECTED", "storage did not complete the multipart upload")
        return r   # an earlier change reads x-amz-version-id; earlier callers ignore it

    def abort_multipart(self, key: str, upload_id: str) -> None:
        self.request("DELETE", key, {"uploadId": upload_id})

    def head_size(self, key: str) -> Optional[int]:
        """The stored object's size in bytes; None when it is not there.
        asked for as it is stored (Accept-Encoding: identity). httpx offers gzip by itself, and a
        storage front that compresses text on the way out then answers HEAD without a Content-Length (or
        with the compressed one): a .txt looked like "-1 bytes" while an archive of any size was fine.
        If the HEAD still carries no usable length, one byte is asked for and the total read from Content-Range."""
        plain = {"accept-encoding": "identity"}
        r = self.request("HEAD", key, extra=plain)
        if r.status_code == 404:
            return None
        length = r.headers.get("content-length")
        if length is not None and length.isdigit() and not r.headers.get("content-encoding"):
            return int(length)
        r = self.request("GET", key, extra=plain | {"range": "bytes=0-0"})
        if r.status_code == 404:
            return None
        total = (r.headers.get("content-range") or "").rpartition("/")[2]
        if total.isdigit():
            return int(total)
        if r.status_code == 200 and not r.headers.get("content-encoding"):   # no ranges here: the whole object came
            return len(r.content)
        return -1

    def delete(self, key: str) -> None:
        self.request("DELETE", key)
