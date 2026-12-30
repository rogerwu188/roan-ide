"""A local stand-in for the object storage that serves large files without holding them in memory.

Path-style PUT / GET / HEAD / DELETE and multipart uploads, Range requests, a speed limit per connection and
connections cut part-way. An object made of zero bytes is kept as its length only, so a file above 1 GB costs
nothing. Signatures are not checked here (fake_s3.py does that). Never used against real storage."""
import hashlib
import re
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

BLOCK = 256 * 1024
ZERO = bytes(BLOCK)


def zeros_sha(size: int) -> str:
    h = hashlib.sha256()
    for at in range(0, size, BLOCK):
        h.update(ZERO[:min(BLOCK, size - at)])
    return h.hexdigest()


class Zeros:
    """`size` zero bytes."""

    def __init__(self, size: int):
        self.size = size

    def __len__(self):
        return self.size

    def slice(self, lo: int, hi: int) -> bytes:
        return ZERO[:hi - lo]


class Data(Zeros):
    def __init__(self, body: bytes):
        super().__init__(len(body))
        self.body = body

    def slice(self, lo: int, hi: int) -> bytes:
        return self.body[lo:hi]


def held(body: bytes):
    return Zeros(len(body)) if len(body) > BLOCK and body.count(0) == len(body) else Data(body)


class SlowStore:
    def __init__(self, rate: int = 0, bucket: str = "example-bucket"):
        self.rate = rate              # bytes per second for each GET (0: no limit)
        self.put_delay = 0.0          # seconds before each PUT is answered
        self.cuts = []                # each entry: the next GET is cut after this many bytes
        self.fail = []                # each entry: the next GET is answered with this status
        self.ranges = True            # False: Range is ignored, the whole object is sent
        self.bucket = bucket
        self.objects, self.uploads = {}, {}
        self.gets = []                # (key, first byte asked for)
        self.sent = 0                 # body bytes sent by GETs
        store = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def answer(self, code, body=b"", **headers):
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def handle_any(self):
                url = urlsplit(self.path)
                query = dict(parse_qsl(url.query, keep_blank_values=True))
                key = unquote(url.path).lstrip("/").partition("/")[2]
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.command == "POST" and "uploads" in query:
                    uid = uuid.uuid4().hex
                    store.uploads[uid] = {}
                    return self.answer(200, f"<R><UploadId>{uid}</UploadId></R>".encode())
                if self.command == "PUT":
                    time.sleep(store.put_delay)
                    etag = '"' + hashlib.md5(body).hexdigest() + '"'
                    if "uploadId" in query:
                        store.uploads[query["uploadId"]][int(query["partNumber"])] = held(body)
                    else:
                        store.objects[key] = held(body)
                    return self.answer(200, ETag=etag)
                if self.command == "POST":
                    parts = [p for _, p in sorted(store.uploads.pop(query["uploadId"]).items())]
                    if all(type(p) is Zeros for p in parts):
                        store.objects[key] = Zeros(sum(map(len, parts)))
                    else:
                        store.objects[key] = Data(b"".join(p.slice(at, min(at + BLOCK, len(p))) for p in parts
                                                           for at in range(0, len(p), BLOCK)))
                    return self.answer(200, b"<CompleteMultipartUploadResult/>")
                if self.command == "DELETE":
                    if "uploadId" in query:
                        store.uploads.pop(query["uploadId"], None)
                    else:
                        store.objects.pop(key, None)
                    return self.answer(204)
                obj = store.objects.get(key)
                if obj is None:
                    return self.answer(404)
                if self.command == "HEAD":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(obj)))
                    return self.end_headers()
                self.send_object(key, obj)

            def send_object(self, key, obj):
                if store.fail:
                    return self.answer(store.fail.pop(0))
                lo, hi, code = 0, len(obj), 200
                asked = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                if asked and store.ranges:
                    lo, code = int(asked[1]), 206
                    hi = min(hi, int(asked[2]) + 1) if asked[2] else hi
                    if lo >= len(obj):
                        return self.answer(416)
                store.gets.append((key, lo))
                self.send_response(code)
                if code == 206:
                    self.send_header("Content-Range", f"bytes {lo}-{hi - 1}/{len(obj)}")
                self.send_header("Content-Length", str(hi - lo))
                self.end_headers()
                cut = store.cuts.pop(0) if store.cuts and hi - lo > 1 else None
                start, at = time.monotonic(), lo
                try:
                    while at < hi:
                        end = min(at + BLOCK, hi, lo + cut if cut is not None else hi)
                        self.wfile.write(obj.slice(at, end))
                        store.sent += end - at
                        at = end
                        if cut is not None and at - lo >= cut:
                            self.wfile.flush()
                            self.connection.shutdown(socket.SHUT_RDWR)
                            self.close_connection = True
                            return
                        if store.rate:
                            time.sleep(max(0, (at - lo) / store.rate - (time.monotonic() - start)))
                except OSError:
                    self.close_connection = True

            do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def url(self, key: str) -> str:
        return f"{self.endpoint}/{self.bucket}/{key}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
