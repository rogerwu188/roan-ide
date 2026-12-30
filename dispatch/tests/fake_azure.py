"""A strict stand-in for one Azure OpenAI resource (v1 API). No account, no network beyond loopback.

What is documented and what it checks:
- https://<resource>.openai.azure.com/openai/v1/responses, `model` = the deployment name, no api-version
- the key in `api-key` (or as a Bearer token); anything else: 401
- GET /openai/v1/models lists the base models of the resource with their version, never the deployments
- an unknown deployment: 404 DeploymentNotFound
"""
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_ID = "gpt-6.3-astra-2026-12-08"
USAGE = dict(input_tokens=100000, output_tokens=2000, total_tokens=102000,
             input_tokens_details=dict(cached_tokens=80000), output_tokens_details=dict(reasoning_tokens=500))


def sse(*events):
    return "".join(f"event: {e['type']}\r\ndata: {json.dumps(e)}\r\n\r\n" for e in events).encode()


def answer(text="azure-ok", usage=USAGE):
    msg = dict(type="message", id="msg_1", role="assistant", status="completed",
               content=[dict(type="output_text", text=text, annotations=[])])
    done = dict(id="resp_1", object="response", status="completed", model=BASE_ID, output=[msg], usage=usage)
    return done, sse(dict(type="response.created", response=dict(done, status="in_progress", output=[], usage=None)),
                     dict(type="response.output_item.added", output_index=0, item=dict(msg, content=[], status="in_progress")),
                     dict(type="response.output_text.delta", item_id="msg_1", output_index=0, content_index=0, delta=text),
                     dict(type="response.output_item.done", output_index=0, item=msg),
                     dict(type="response.completed", response=done))


class FakeAzure:
    """deployments: the names that exist. calls: (method, path, model, key ok). fail: status, body to answer next.
    rule(body) -> None, or (status, body[, headers]): an answer that depends on the request. delay: seconds a
    response takes. seen: (lower-case headers, body) of every Responses request. open/peak: requests at one time."""

    def __init__(self, *deployments, usage=USAGE):
        self.key, self.deployments, self.calls, self.fail, self.usage = secrets.token_hex(20), set(deployments), [], None, usage
        self.lists = {}
        self.rule, self.delay, self.seen, self.open, self.peak, self.lock = None, 0, [], 0, 0, threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def out(self, code, body, kind="application/json", headers=None):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(raw)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass   # discovery timed out

            def refused(self, body):
                known = outer.key in (self.headers.get("api-key"), (self.headers.get("authorization") or "").removeprefix("Bearer "))
                outer.calls.append((self.command, self.path, (body or {}).get("model"), known))
                if not known:
                    self.out(401, dict(error=dict(code="401", message="Access denied due to invalid subscription key or wrong API endpoint.")))
                return not known

            def do_GET(self):
                if self.refused(None):
                    return
                if self.path in outer.lists:
                    return self.out(*outer.lists[self.path])
                if self.path.split("?")[0] != "/openai/v1/models":
                    return self.out(404, dict(error=dict(code="404", message="Resource not found")))
                ids = [BASE_ID, "gpt-6.2-astra-2026-10-01", "text-embedding-3-large-1", "dall-e-3-3.0"]
                self.out(200, dict(object="list", data=[dict(id=i, object="model", lifecycle_status="generally-available") for i in ids]))

            def do_POST(self):
                with outer.lock:
                    outer.open += 1
                    outer.peak = max(outer.peak, outer.open)
                try:
                    self.answer_post()
                finally:
                    with outer.lock:
                        outer.open -= 1

            def answer_post(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if self.refused(body):
                    return
                if self.path.split("?")[0] != "/openai/v1/responses":
                    return self.out(404, dict(error=dict(code="404", message="Resource not found")))
                outer.seen.append(({k.lower(): v for k, v in self.headers.items()}, body))
                if outer.delay:
                    time.sleep(outer.delay)
                if outer.rule and (said := outer.rule(body)):
                    kind = "text/event-stream" if isinstance(said[1], bytes) else "application/json"
                    return self.out(said[0], said[1], kind, said[2] if len(said) > 2 else None)
                if outer.fail:
                    code, data = outer.fail
                    return self.out(code, data)
                if body.get("model") not in outer.deployments:
                    return self.out(404, dict(error=dict(code="DeploymentNotFound",
                                                         message="The API deployment for this resource does not exist.")))
                done, stream = answer(usage=outer.usage)
                if body.get("tool_choice") == "required":   # 测试连接 asks for one command first
                    call = dict(type="function_call", id="fc_1", call_id="call_1", name="exec_command", arguments='{"cmd":"echo ok"}', status="completed")
                    done = done | dict(output=[call])
                    stream = sse(dict(type="response.created", response=dict(done, status="in_progress", output=[], usage=None)),
                                 dict(type="response.output_item.done", output_index=0, item=call),
                                 dict(type="response.completed", response=done))
                self.out(200, stream, "text/event-stream") if body.get("stream") else self.out(200, done)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
