"""A local stand-in for AWS SES v2 SendEmail (tests and screenshots only, never AWS). Checks the SigV4
header signature (service ses) and keeps the messages it accepted."""
import hashlib
import hmac
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeSES:
    def __init__(self, access, secret, region="us-west-2"):
        self.access, self.secret, self.region = access, secret, region
        self.sent, self.rejected = [], 0
        self.fail_next = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                code, out = fake.handle(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def handle(self, path, h, body):
        if self.fail_next:
            self.fail_next -= 1
            return 500, {"__type": "InternalFailure"}
        if path != "/v2/email/outbound-emails":
            return 404, {"__type": "NotFound"}
        try:
            auth = h["authorization"].removeprefix("AWS4-HMAC-SHA256 ")
            parts = dict(p.strip().split("=", 1) for p in auth.split(","))
            access, day, region, svc, term = parts["Credential"].split("/")
            signed = parts["SignedHeaders"].split(";")
            ph = hashlib.sha256(body).hexdigest()
            assert access == self.access and region == self.region and svc == "ses" and term == "aws4_request"
            assert h.get("x-amz-content-sha256") == ph
            canonical = "\n".join(("POST", path, "", "".join(f"{n}:{h[n].strip()}\n" for n in signed), ";".join(signed), ph))
            scope = f"{day}/{region}/ses/aws4_request"
            to_sign = "\n".join(("AWS4-HMAC-SHA256", h["x-amz-date"], scope, hashlib.sha256(canonical.encode()).hexdigest()))
            k = ("AWS4" + self.secret).encode()
            for v in (day, region, "ses", "aws4_request"):
                k = hmac.digest(k, v.encode(), "sha256")
            assert hmac.compare_digest(hmac.new(k, to_sign.encode(), "sha256").hexdigest(), parts["Signature"])
        except (KeyError, ValueError, AssertionError):
            self.rejected += 1
            return 403, {"__type": "SignatureDoesNotMatchException"}
        msg = json.loads(body)
        self.sent.append({"to": msg["Destination"]["ToAddresses"], "from": msg["FromEmailAddress"],
                          "subject": msg["Content"]["Simple"]["Subject"]["Data"],
                          "text": msg["Content"]["Simple"]["Body"]["Text"]["Data"]})
        return 200, {"MessageId": uuid.uuid4().hex}
