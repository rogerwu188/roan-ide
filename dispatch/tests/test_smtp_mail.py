"""Loopback only. A disposable certificate exercises the actual SSL and STARTTLS clients."""
import base64
import email
import ipaddress
import json
import socketserver
import ssl
import stat
import threading
from datetime import datetime, timedelta, timezone
from email import policy

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from server import mailer, smtp_mail
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401

PASSWORD = "private-test-credential"
URL = "/v1/settings/smtp"
TO = "member@example.org"


@pytest.fixture
def tls(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem, private = tmp_path / "site.pem", tmp_path / "test.key"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem, private)
    return ctx


@pytest.fixture
def smtp(runtime, tmp_path, tls, monkeypatch):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            conn = self.request
            conn.settimeout(3)
            if self.server.hang:
                self.server.done.wait(3)
                return
            if self.server.mode == "SSL":
                conn = tls.wrap_socket(conn, server_side=True)
            stream = conn.makefile("rb")
            conn.sendall(b"220 ready\r\n")
            authenticated = False
            try:
                while line := stream.readline():
                    cmd = line.split()[0].upper()
                    if cmd == b"EHLO":
                        reply = b"250-localhost\r\n250 AUTH PLAIN" if isinstance(conn, ssl.SSLSocket) else (
                            b"250-localhost\r\n250 STARTTLS" if self.server.upgrade else b"250 localhost")
                    elif cmd == b"STARTTLS":
                        conn.sendall(b"220 go\r\n")
                        stream.close()
                        conn = tls.wrap_socket(conn, server_side=True)
                        stream = conn.makefile("rb")
                        continue
                    elif cmd == b"AUTH":
                        assert isinstance(conn, ssl.SSLSocket)
                        authenticated = base64.b64decode(line.split()[-1]) == b"\0test\0" + PASSWORD.encode()
                        reply = b"235 ok" if authenticated else b"535 rejected " + PASSWORD.encode()
                    elif cmd == b"DATA":
                        assert authenticated
                        conn.sendall(b"354 send\r\n")
                        content = b"".join(iter(stream.readline, b".\r\n"))
                        self.server.messages.append(email.message_from_bytes(content, policy=policy.default))
                        reply = b"250 ok"
                    elif cmd == b"QUIT":
                        conn.sendall(b"221 bye\r\n")
                        return
                    else:
                        reply = b"250 ok"
                    conn.sendall(reply + b"\r\n")
            finally:
                stream.close()
                conn.close()

    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "self")
    monkeypatch.setenv("AGENT_RUNTIME_SMTP_FILE", str(tmp_path / "config/smtp.json"))
    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        server.mode, server.hang, server.upgrade = "STARTTLS", False, True
        server.done, server.messages = threading.Event(), []
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield server, dict(host="127.0.0.1", port=server.server_address[1], username="test",
                               password=PASSWORD, encryption="STARTTLS", sender="no-reply@example.org")
        finally:
            server.done.set()
            server.shutdown()
            thread.join(4)


@pytest.mark.parametrize("mode", ["SSL", "STARTTLS"])
def test_smtp_login_invite_reminder_and_test(smtp, runtime, mode):
    server, settings = smtp
    server.mode = settings["encryption"] = mode
    s, c = runtime
    assert not mailer.configured()
    assert c.get("/v1/members", headers=ADMIN).json()["smtp"]
    r = c.post(URL + "/test", headers=ADMIN | {"X-AR-Lang": "es"}, json=settings | {"to": TO})
    assert r.is_success and PASSWORD not in r.text and not smtp_mail.path().exists()
    assert "Prueba de correo" in server.messages[0]["Subject"]
    r = c.put(URL, headers=ADMIN, json=settings)
    assert r.is_success and PASSWORD not in r.text
    assert stat.S_IMODE(smtp_mail.path().stat().st_mode) == 0o600
    assert mailer.configured()
    public = c.get(URL, headers=ADMIN)
    assert public.json() == {k: v for k, v in settings.items() if k != "password"}
    assert "password" not in public.text and PASSWORD not in repr(smtp_mail.read())
    assert c.put(URL, headers=ADMIN, json=public.json() | {"password": ""}).is_success
    assert c.post(URL + "/test", headers=ADMIN, json={"to": TO}).is_success
    for parts in (mailer.code_mail("123456", 10, "en"), mailer.invite_mail("https://example.org", "A", "成员", lang="ko"),
                  mailer.digest_mail([dict(id="t_1", submitter="A", title="report", project="demo",
                                           arrived="2026-12-29T11:00:00Z", action="请查看消息并回复。")])):
        assert mailer.send(TO, *parts)
        sent = server.messages[-1]
        assert sent["From"] == settings["sender"] and sent["To"] == TO and sent["Subject"] == parts[0]
        assert sent.get_body(preferencelist=("html",)) and PASSWORD not in str(sent)
    assert mailer.send(TO, "receipt", "text", "<p>html</p>", attachments=[("receipt-1.pdf", b"%PDF-1.7", "application/pdf")])
    [file] = server.messages[-1].iter_attachments()
    assert (file.get_filename(), file.get_content_type(), file.get_content()) == ("receipt-1.pdf", "application/pdf", b"%PDF-1.7")
    assert server.messages[-1].get_body(preferencelist=("html",)) and server.messages[-1].get_body(preferencelist=("plain",))
    assert len(server.messages) == 6
    assert not s.db.one("SELECT 1 FROM meta WHERE value LIKE ?", "%" + PASSWORD + "%")


def test_smtp_guard_and_failures(smtp, runtime, monkeypatch, capsys):
    server, data = smtp
    s, c = runtime
    member = login(s, c, "member", [])
    for method, route in (("GET", URL), ("PUT", URL), ("POST", URL + "/test")):
        assert c.request(method, route, headers=member, json=data).status_code == 403
        assert c.request(method, route, json=data).status_code == 401
    for patch in ({"port": []}, {"password": [PASSWORD]}, {"encryption": "plain"}, {"sender": "foo\nbcc:a@b.c"}):
        r = c.put(URL, headers=ADMIN, json=data | patch)
        assert r.status_code == 400 and PASSWORD not in r.text
    assert c.put(URL, headers=ADMIN, json=data).is_success
    bad = data | {"to": TO, "password": "wrong-password"}
    r = c.post(URL + "/test", headers=ADMIN, json=bad)
    assert r.status_code == 502 and r.json()["error_code"] == "MAIL_AUTH"
    assert PASSWORD not in r.text and bad["password"] not in r.text
    assert json.loads(smtp_mail.path().read_text())["password"] == PASSWORD
    r = c.post(URL + "/test", headers=ADMIN, json=bad | {"password": "", "host": "other.example.org"})
    assert r.status_code == 400
    server.upgrade = False
    assert c.post(URL + "/test", headers=ADMIN, json={"to": TO}).json()["error_code"] == "MAIL_TLS"
    server.hang = True
    monkeypatch.setattr(smtp_mail, "TIMEOUT", 0.15)
    r = c.post(URL + "/test", headers=ADMIN, json={"to": TO})
    assert r.status_code == 504 and r.json()["error_code"] == "MAIL_TIMEOUT"
    assert not server.messages
    smtp_mail.path().chmod(0o644)
    assert not mailer.configured()
    assert c.get(URL, headers=ADMIN).status_code == 503
    assert PASSWORD not in str(capsys.readouterr())


def test_smtp_off_for_hosted(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_MAIL_BACKEND", "smtp")
    assert not smtp_mail.enabled()
    assert "smtp" not in c.get("/v1/members", headers=ADMIN).json()
    assert c.get(URL, headers=ADMIN).status_code == 404
    assert c.put(URL, headers=ADMIN, json={}).status_code == 404
    assert c.post(URL + "/test", headers=ADMIN, json={"to": TO}).status_code == 404
