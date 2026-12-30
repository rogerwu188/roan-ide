"""A small local S3 for tests: path-style, one bucket, in memory. It checks every request's
SigV4 signature (presigned query or Authorization header) and presigned-URL expiry the way S3 does, so a
signing bug fails the tests. Supports PUT / GET / HEAD / DELETE objects and multipart uploads
(POST ?uploads, PUT ?partNumber&uploadId, POST ?uploadId, DELETE ?uploadId). Sends CORS headers like a
bucket configured for the /admin origin would. Never used against real storage."""
import base64
import hashlib
import hmac
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, quote, unquote, urlsplit
import xml.etree.ElementTree as ET


def _q(s):
    return quote(s, safe="-_.~")


def _key(secret, day, region):
    k = ("AWS4" + secret).encode()
    for v in (day, region, "s3", "aws4_request"):
        k = hmac.digest(k, v.encode(), "sha256")
    return k


class FakeS3:
    def __init__(self, access, secret, bucket="example-bucket", region="us-east-1", *, r2=False):
        self.access, self.secret, self.bucket, self.region = access, secret, bucket, region
        self.objects, self.uploads, self.log = {}, {}, []
        self.r2, self.etags = r2, {}
        if r2:
            self.region = "auto"
        self.fail_next = 0  # tests: answer the next n requests with 500
        self.need_md5 = True    # cloud space always sends one; R2 itself takes a PUT without (attachments)
        self.cors = True    # False: no rule lets a page of another address use the bucket (R2 then answers 403)
        self.preflights = 0
        self.throttle = 0   # bytes per second for request bodies (0 = no limit)
        # a front that compresses on the way out when the client offers gzip (HEAD then has no
        # Content-Length); no_head_length: HEAD never says the length (the size must come from a ranged GET)
        self.compress = False
        self.no_head_length = False
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", headers=None):
                self.send_response(code)
                self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "*")
                self.send_header("Access-Control-Expose-Headers", "ETag")
                headers = dict(headers or {})
                omit = headers.pop("X-Omit-Length", None)
                for k, v in headers.items():
                    self.send_header(k, v)
                if not omit:
                    self.send_header("Content-Length", str(len(body)))
                else:
                    self.close_connection = True
                self.end_headers()
                if self.command != "HEAD":
                    if hasattr(body, "chunks"):
                        for chunk in body.chunks():
                            self.wfile.write(chunk)
                    else:
                        self.wfile.write(body)

            def do_OPTIONS(self):
                fake.preflights += 1
                if not fake.cors:
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "*")
                self.send_header("Access-Control-Allow-Methods", "GET, PUT, HEAD")
                self.send_header("Access-Control-Allow-Headers", "content-type")
                self.send_header("Access-Control-Expose-Headers", "ETag")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def handle_any(self):
                n = int(self.headers.get("Content-Length") or 0)
                if fake.throttle and n:  # screenshots: read slowly so the browser shows upload progress
                    import time
                    chunks, left = [], n
                    while left:
                        c = self.rfile.read(min(left, 256 * 1024))
                        chunks.append(c)
                        left -= len(c)
                        time.sleep(len(c) / fake.throttle)
                    body = b"".join(chunks)
                else:
                    body = self.rfile.read(n) if n else b""
                code, out, hdrs = fake.handle(self.command, self.path, dict(self.headers.items()), body)
                self._send(code, out, hdrs)

            do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.endpoint = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    # ---- signature check
    def _verify(self, method, path, query, headers, body):
        h = {k.lower(): v for k, v in headers.items()}
        if "X-Amz-Signature" in query:
            sig = query.pop("X-Amz-Signature")
            cred, stamp = query["X-Amz-Credential"], query["X-Amz-Date"]
            signed = query["X-Amz-SignedHeaders"].split(";")
            t = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - t).total_seconds() > int(query["X-Amz-Expires"]):
                return "expired"
            payload = "UNSIGNED-PAYLOAD"
        else:
            auth = h.get("authorization", "")
            if not auth.startswith("AWS4-HMAC-SHA256 "):
                return "no auth"
            parts = dict(p.strip().split("=", 1) for p in auth[len("AWS4-HMAC-SHA256 "):].split(","))
            cred, signed, sig, stamp = parts["Credential"], parts["SignedHeaders"].split(";"), parts["Signature"], h["x-amz-date"]
            payload = h.get("x-amz-content-sha256", "")
            if payload != hashlib.sha256(body).hexdigest():
                return "payload hash"
        access, day, region, svc, term = cred.split("/")
        if access != self.access or region != self.region or svc != "s3" or term != "aws4_request":
            return "credential"
        qs = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(query.items()))
        canon_h = "".join(f"{n}:{h[n].strip()}\n" for n in signed)
        canonical = "\n".join((method, path, qs, canon_h, ";".join(signed), payload))
        scope = f"{day}/{region}/s3/aws4_request"
        to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()))
        good = hmac.new(_key(self.secret, day, region), to_sign.encode(), "sha256").hexdigest()
        return None if hmac.compare_digest(good, sig) else "signature"

    def handle(self, method, raw_path, headers, body):
        u = urlsplit(raw_path)
        query = dict(parse_qsl(u.query, keep_blank_values=True))
        self.log.append((method, unquote(u.path), sorted(k for k in query if not k.startswith("X-Amz-"))))
        if self.fail_next:
            self.fail_next -= 1
            return 500, b"<Error><Code>InternalError</Code></Error>", {}
        digest = hashlib.md5(body, usedforsecurity=False) if method == "PUT" else None
        if self.r2:
            h = {k.lower(): v for k, v in headers.items()}
            if (any(k.startswith("x-amz-") and k not in {"x-amz-date", "x-amz-content-sha256"} for k in h)
                    or any(k.lower() == "tagging" or k.lower().startswith("x-amz-checksum-") for k in query)):
                return 400, b"<Error><Code>InvalidRequest</Code></Error>", {}
            if method == "PUT" and (self.need_md5 or "content-md5" in h) and h.get("content-md5") != base64.b64encode(digest.digest()).decode():
                return 400, b"<Error><Code>BadDigest</Code></Error>", {}
        err = self._verify(method, u.path, dict(query), headers, body)
        if err:
            return 403, f"<Error><Code>SignatureDoesNotMatch</Code><Message>{err}</Message></Error>".encode(), {}
        path = unquote(u.path)
        bucket, _, key = path.lstrip("/").partition("/")
        if bucket == self.bucket and method == "GET" and "list-type" in query and not key:
            listing = ET.Element("ListBucketResult")
            for obj in list(self.objects):
                if obj.startswith(query.get("prefix", "")):
                    ET.SubElement(ET.SubElement(listing, "Contents"), "Key").text = obj
                    break
            return 200, ET.tostring(listing), {}
        if bucket == self.bucket and method == "GET" and "uploads" in query and not key:
            listing = ET.Element("ListMultipartUploadsResult")
            for uid, upload in self.uploads.items():
                if upload["key"].startswith(query.get("prefix", "")):
                    item = ET.SubElement(listing, "Upload")
                    ET.SubElement(item, "Key").text = upload["key"]
                    ET.SubElement(item, "UploadId").text = uid
            return 200, ET.tostring(listing), {}
        if bucket != self.bucket or not key:
            return 404, b"<Error><Code>NoSuchBucket</Code></Error>", {}
        if method == "POST" and "uploads" in query:
            uid = uuid.uuid4().hex
            self.uploads[uid] = {"key": key, "parts": {}, "mime": headers.get("Content-Type") or headers.get("content-type")}
            return 200, f"<InitiateMultipartUploadResult><UploadId>{uid}</UploadId></InitiateMultipartUploadResult>".encode(), {}
        if "uploadId" in query:
            up = self.uploads.get(query["uploadId"])
            if not up or up["key"] != key:
                return 404, b"<Error><Code>NoSuchUpload</Code></Error>", {}
            if method == "PUT":
                etag = '"' + digest.hexdigest() + '"'
                up["parts"][int(query["partNumber"])] = (etag, body)
                return 200, b"", {"ETag": etag}
            if method == "POST":
                want = [(int(p.findtext("PartNumber")), p.findtext("ETag")) for p in ET.fromstring(body).findall("Part")]
                if any(up["parts"].get(n, ("",))[0] != e for n, e in want):
                    return 400, b"<Error><Code>InvalidPart</Code></Error>", {}
                if self.r2:
                    lengths = [len(up["parts"][n][1]) for n, _ in want]
                    if (not want or [n for n, _ in want] != list(range(1, len(want) + 1))
                            or any(size < 5 << 20 or size != lengths[0] for size in lengths[:-1])):
                        return 400, b"<Error><Code>InvalidPart</Code></Error>", {}
                raw = b"".join(bytes.fromhex(e.strip('"')) for _, e in want)
                digest = hashlib.md5(raw, usedforsecurity=False).hexdigest()
                self.etags[key] = f'"{digest}-{len(want)}"'
                self.objects[key] = (b"".join(up["parts"][n][1] for n, _ in want), up["mime"])
                del self.uploads[query["uploadId"]]
                return 200, (f"<CompleteMultipartUploadResult><Key>k</Key><ETag>{self.etags[key]}</ETag>"
                             "</CompleteMultipartUploadResult>").encode(), {}
            if method == "DELETE":
                del self.uploads[query["uploadId"]]
                return 204, b"", {}
        if method == "PUT":
            self.etags[key] = '"' + digest.hexdigest() + '"'
            self.objects[key] = (body, headers.get("Content-Type") or headers.get("content-type"))
            return 200, b"", {"ETag": '"' + digest.hexdigest() + '"'}
        if method in ("GET", "HEAD"):
            if key not in self.objects:
                return 404, b"<Error><Code>NoSuchKey</Code></Error>", {}
            data, mime = self.objects[key]
            lower = {k.lower(): v for k, v in headers.items()}
            out = {"Content-Type": mime or "application/octet-stream", "ETag": self.etags.get(key, ""),
                   **({"X-Len": str(len(data))} if method == "HEAD" else {})}
            if self.compress and "gzip" in lower.get("accept-encoding", ""):
                import gzip
                if method == "HEAD":
                    return 200, b"", out | {"Content-Encoding": "gzip", "X-Omit-Length": "1"}
                return 200, gzip.compress(data), out | {"Content-Encoding": "gzip"}
            if method == "HEAD" and self.no_head_length:
                return 200, b"", out | {"X-Omit-Length": "1"}
            rng = lower.get("range", "")
            if method == "GET" and rng.startswith("bytes="):
                a, _, b = rng[6:].partition("-")
                lo, hi = int(a or 0), min(int(b) if b else len(data) - 1, len(data) - 1)
                return 206, data[lo:hi + 1], out | {"Content-Range": f"bytes {lo}-{hi}/{len(data)}"}
            return 200, data, out
        if method == "DELETE":
            self.objects.pop(key, None)
            self.etags.pop(key, None)
            return 204, b"", {}
        return 405, b"", {}
