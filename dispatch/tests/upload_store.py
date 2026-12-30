"""A local object store for upload tests: PUT only, bodies are hashed block by block and thrown away, so its own memory
stays small. rate: bytes per second for each connection; total: for all connections together. Never real storage."""
import hashlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Store:
    def __init__(self, rate=0, total=0, block=64 << 10):
        self.rate, self.total = rate, total
        self.lock = threading.Lock()
        self.busy = self.most = 0
        self.asked, self.stored = [], {}       # every path asked for; path -> [(size, sha256)]
        self.refuse = {}                       # path -> list of what to do with its next requests
        self.first_wave = None                 # optional barrier to measure simultaneous transfers even on a busy host
        self.arrived = 0                       # body bytes
        store = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_PUT(self):
                with store.lock:
                    store.busy += 1
                    store.most = max(store.most, store.busy)
                    store.asked.append(self.path)
                    barrier = store.first_wave
                    if barrier and len(store.asked) >= barrier.parties:
                        store.first_wave = None
                    act = store.refuse.get(self.path) or [None]
                    act = act.pop(0)
                try:
                    if barrier:
                        barrier.wait(timeout=20)
                    self.serve(act)
                finally:
                    with store.lock:
                        store.busy -= 1

            def serve(self, act):
                left = size = int(self.headers["Content-Length"])      # a chunked body would fail here
                h, start, got = hashlib.sha256(), time.monotonic(), 0
                while left:
                    data = self.rfile.read(min(block, left))
                    if not data:
                        return
                    left -= len(data)
                    got += len(data)
                    h.update(data)
                    with store.lock:
                        store.arrived += len(data)
                        rate = min(x for x in (store.rate, store.total / store.busy if store.total else 0) if x) \
                            if store.rate or store.total else 0
                    if act == "cut" and got >= size // 2:              # the line goes dead in the middle
                        self.close_connection = True
                        self.connection.close()
                        return
                    if rate:
                        time.sleep(max(0, start + got / rate - time.monotonic()) if not store.total else len(data) / rate)
                code = act if isinstance(act, int) else 200
                if code == 200:
                    with store.lock:
                        store.stored.setdefault(self.path, []).append((size, h.hexdigest()))
                self.send_response(code)
                self.send_header("ETag", f'"{self.path}"')
                self.send_header("Content-Length", "0")
                self.end_headers()

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *a):
                pass

        self.server = Server(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Site:
    """The server's three upload routes, without a server. down(): what it answers now (None: normal)."""

    def __init__(self, store, part, down=lambda: None):
        self.store, self.part, self.down = store, part, down
        self.files, self.done, self.refused = {}, {}, 0

    async def post(self, path, body):
        import httpx
        if code := self.down():
            self.refused += 1
            return httpx.Response(code)
        if path.endswith("/attachments"):
            aid, size = "a%d" % len(self.files), body["size"]
            self.files[aid] = body
            up = ({"multipart": True, "part_size": self.part, "parts": -(-size // self.part)} if size > self.part
                  else {"url": f"{self.store.url}/{aid}"})
            return httpx.Response(201, json={"id": aid, "name": body["name"], "upload": up})
        aid = path.split("/")[-2]
        if path.endswith("/parts"):
            return httpx.Response(200, json={"urls": {str(n): f"{self.store.url}/{aid}/{n}" for n in body["numbers"]}})
        self.done[aid] = body["parts"]
        return httpx.Response(200, json={})
