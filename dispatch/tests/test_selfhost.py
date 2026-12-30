"""Self-managed package contract and UI tests. No external services or privileged commands."""
import ast
import base64
import io
import json
import socket
import sqlite3
import sys
import tarfile
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import app, self_update, smtp_mail

HERE = Path(__file__).resolve().parents[1] / "deploy/selfhost"
sys.path.insert(0, str(HERE))
import archives
import bootstrap
import ctl
import onboarding
import support
import units
sys.path.remove(str(HERE))


def test_installed_version(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "CODE_ROOT", tmp_path)
    monkeypatch.setattr(app, "db", None)
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "self")
    path = tmp_path / "VERSION"
    assert app.read_version()["version"] is None
    path.write_text("0.5.182\n")
    assert app.read_version() == {"version": "0.5.182", "version_at": None}
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "hosted")
    assert app.read_version()["version"] is None
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "self")
    path.write_text("invalid")
    assert app.read_version()["version"] is None


def test_self_only_admin(monkeypatch, tmp_path):
    monkeypatch.setattr(self_update, "BASE", tmp_path)
    (tmp_path / "requests").mkdir()
    support.write(tmp_path / "status.json", dict(state="available", current="1.0.0", latest="1.0.1"))
    assert not any(getattr(r, "path", "") == self_update.PATH for r in app.app.routes)
    local = FastAPI()
    local.include_router(self_update.router(app.admin_auth))
    with TestClient(local) as client:
        local.dependency_overrides[app.api_auth] = lambda: {"role": "member"}
        assert client.get(self_update.PATH).status_code == 403
        assert client.post(self_update.PATH + "?version=1.0.1").status_code == 403
        local.dependency_overrides[app.api_auth] = lambda: {"role": "admin"}
        assert client.get(self_update.PATH).json()["latest"] == "1.0.1"
        assert client.post(self_update.PATH + "?version=2.0.0").status_code == 409
        assert client.post(self_update.PATH + "?version=1.0.1").status_code == 202
        assert client.post(self_update.PATH + "?version=1.0.1").status_code == 409
        assert client.get(self_update.PATH).json()["state"] == "upgrading"


def test_panel_not_on_hosted(monkeypatch):
    root = HERE.parents[1]
    path = root / "server/static/admin.html"
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "my.example.org")
    inputs = app._admin_inputs(root, path, "a" * 40)
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "hosted")
    assert b"self-update" not in app._render_admin(inputs)[0].body
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "self")
    body = app._render_admin(inputs)[0].body
    for marker in (b"const selfUpdate =", b"selfUpdate.poll(enter)", b"selfUpdate.clear()", b"/v1/settings/self-update"):
        assert body.count(marker) == 1


def test_activation_contract_and_private_key(monkeypatch, tmp_path):
    monkeypatch.setattr(onboarding, "SITE", tmp_path)
    monkeypatch.setattr(onboarding, "version", lambda: "2.0.0")
    requests = []

    def fake(url, out, limit, body):
        assert url == "https://main.example.org/v1/site-link/activate"
        assert body.keys() == {"hostname", "public_key", "code", "version"}
        assert body["version"] == "2.0.0"
        requests.append(body)
        out.write(json.dumps(dict(site="acme", instance="instance1", key_id="k", server_time_ns=100,
                                  hostname="wrong.example.org" if len(requests) == 1 else body["hostname"])).encode())

    monkeypatch.setattr(onboarding, "fetch", fake)
    args = ("https://main.example.org", "my.example.org", "secret-code")
    with pytest.raises(bootstrap.Problem, match="activation"):
        onboarding.activate(*args)
    assert not (tmp_path / "activation.json").exists()
    onboarding.activate(*args)
    onboarding.activate(*args)
    assert len(requests) == 2 and requests[0] == requests[1]
    private = tmp_path / "site.key"
    assert private.stat().st_mode & 0o777 == 0o600
    key = serialization.load_pem_private_key(private.read_bytes(), password=None)
    assert key.public_key().public_bytes_raw() == base64.b64decode(requests[0]["public_key"])
    assert "secret-code" not in (tmp_path / "activation.json").read_text()


def test_validate_and_dns(monkeypatch, tmp_path):
    monkeypatch.setattr(onboarding, "ENV", tmp_path / "server.env")
    args = dict(domain="my.example.org", admin="me@example.org", mail_from="no@example.org", code="123")
    assert onboarding.validate(args)["domain"] == args["domain"]
    for extra in ({"admin": "invalid"}, {"domain": "agents.roan.example.com"}, {"smtp_port": "65536"},
                  {"code": ""}, {"smtp_user": "me\nAGENT_RUNTIME_SITE_MODE=hosted"}):
        with pytest.raises(bootstrap.Problem, match="invalid"):
            onboarding.validate(args | extra)

    def missing(*a):
        raise socket.gaierror()

    monkeypatch.setattr(socket, "getaddrinfo", missing)
    monkeypatch.setattr(onboarding, "check_ports", lambda *a: None)
    monkeypatch.setattr(onboarding, "activate", lambda *a: pytest.fail("activation before ACME"))
    with pytest.raises(bootstrap.Problem, match="dns"):
        onboarding.configure(args, "https://main.example.org")


@pytest.mark.parametrize(("port", "encryption", "kind"), [(465, "SSL", "daily"), (587, "STARTTLS", "export")])
def test_installed_mail_survives_restore(tmp_path, monkeypatch, port, encryption, kind):
    site, backups = tmp_path / "site", tmp_path / "backups"
    site.mkdir()
    backups.mkdir()
    link = dict(site="example", hostname="customer.example.org")
    support.write(site / "activation.json", link)
    for module in (onboarding, archives):
        monkeypatch.setattr(module, "SITE", site)
        monkeypatch.setattr(module, "ENV", site / "server.env")
    monkeypatch.setattr(archives, "DATA", site / "data")
    monkeypatch.setattr(archives, "BACKUPS", backups)
    monkeypatch.setattr(onboarding, "check_ports", lambda *a: None)
    monkeypatch.setattr(onboarding, "certificate", lambda *a: None)
    monkeypatch.setattr(onboarding, "activate", lambda *a: link)
    main = "https://main.example.org"
    fields = dict(domain=link["hostname"], admin="admin@example.org", mail_from="mail@example.org",
                  code="once", smtp_host="smtp.example.org", smtp_port=str(port), smtp_user="test",
                  smtp_password="private-test-password")
    onboarding.configure(fields, main)
    assert fields["smtp_password"] not in onboarding.ENV.read_text()
    env = support.cloudctl.read_env(onboarding.ENV)
    monkeypatch.setenv("AGENT_RUNTIME_SMTP_FILE", env["AGENT_RUNTIME_SMTP_FILE"])
    mail = smtp_mail.read()
    assert mail.encryption == encryption and mail.sender == fields["mail_from"]
    assert mail.password == fields["smtp_password"] and smtp_mail.path() == site / "smtp.json"
    with closing(sqlite3.connect(archives.DATA / "runtime.db")) as db:
        for table in support.cloudctl.CORE_TABLES:
            db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY)")
    archive = archives.backup(kind)
    smtp_mail.path().unlink()
    with archive.open("rb") as stream:
        archives.restore(stream, kind == "export", main)
    assert smtp_mail.read() == mail


def test_web_token(monkeypatch):
    import httpx
    values = []
    monkeypatch.setattr(onboarding, "configure", lambda args, main: values.append(args) or "https://my.example.org/admin")
    with HTTPServer(("127.0.0.1", 0), onboarding.Form) as http:
        http.main = "https://main.example.org"
        http.token = "one-time"
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{http.server_port}"
            with httpx.Client(base_url=url, trust_env=False) as client:
                for lang in support.LANGS:
                    page = client.get("/" + lang)
                    assert 'id="setupLang"' in page.text
                    assert page.text == onboarding.page(lang)
                    assert http.token not in page.text
                    assert page.headers["cache-control"] == "no-store"
                headers = {"X-Setup": http.token, "Origin": url}
                for bad in ({"Origin": "https://other.example.org"}, {"X-Setup": "no"}):
                    assert client.post("/en", headers=headers | bad, json={}).status_code == 403
                assert not values
                assert client.post("/en", headers=headers, json={"code": "ok"}).json()["url"].startswith("https://")
                assert values == [{"code": "ok"}]
        finally:
            http.shutdown()
            thread.join()


@pytest.mark.parametrize("name", ["../server.env", "/etc/passwd", "data/runtime.db-wal", "data/../site.key", "site.key"])
def test_archive_rejects_paths(tmp_path, name):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        tar.addfile(tarfile.TarInfo(name))
    stream.seek(0)
    with pytest.raises(bootstrap.Problem, match="archive"):
        archives.extract(stream, tmp_path, True, "https://main.example.org")
    assert not list(tmp_path.iterdir())


def test_backup_s3_multipart(tmp_path, monkeypatch):
    monkeypatch.setattr(archives, "SITE", tmp_path)
    support.write(tmp_path / "activation.json", {"site": "alpha"})
    archive = tmp_path / "daily.tar.gz"
    archive.write_bytes(b"example")
    actions = []

    class S3(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
            actions.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<Upload><UploadId>id</UploadId></Upload>" if len(actions) == 1
                             else b"<CompleteMultipartUploadResult/>")

        def do_PUT(self):
            actions.append(self.path)
            assert self.rfile.read(int(self.headers["Content-Length"])) == b"example"
            self.send_response(200)
            self.send_header("ETag", '"abc"')
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), S3) as http:
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        try:
            cfg = dict(endpoint=f"http://127.0.0.1:{http.server_port}", bucket="test", access="a", secret="s",
                       region="us-east-1")
            archives.upload(archive, cfg)
            assert len(actions) == 3 and all(p.startswith("/test/roan-self/alpha/daily.tar.gz?") for p in actions)
        finally:
            http.shutdown()
            thread.join()


def test_ubuntu_compatibility_and_service_limits():
    for file in [*HERE.glob("*.py"), Path(self_update.__file__)]:
        ast.parse(file.read_text(), feature_version=(3, 10))
    for key, options in support.MESSAGES.items():
        assert len(options) == 4 and all(options), key
    all_units = units.render("zh")
    for service in ("site", "https", "setup", "renew"):
        text = all_units[f"roan-{service}.service"]
        assert "User=roan-self" in text and "NoNewPrivileges=yes" in text
    assert "CAP_NET_BIND_SERVICE" not in all_units["roan-site.service"]
    assert "cloudflare" not in str(all_units).lower()
    assert "Persistent=true" in all_units["roan-backup.timer"]
    with pytest.raises(bootstrap.Problem):
        ctl.parse(["configure", "--days", "0"])


def test_wizard_roundtrip(tmp_path, monkeypatch):
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.setattr(onboarding, "SITE", site)
    monkeypatch.setattr(onboarding, "ENV", site / "server.env")
    monkeypatch.setattr(onboarding, "certificate", lambda domain: None)
    monkeypatch.setattr(onboarding, "check_ports", lambda *args: None)
    monkeypatch.setattr(onboarding, "activate", lambda *args: {"site": "example"})
    sent = []
    monkeypatch.setattr(smtp_mail, "send", lambda cfg, email, *args: sent.append((cfg.encryption, email)))
    main = "https://main.example.org"
    data = dict(hostname="my.example.org", email="owner@example.org", code="single-use",
                mail=dict(sender="notify@example.org", username="notify", password="example",
                          host="smtp.example.org", port=1465, encryption="SSL"),
                storage=dict(kind="local", path=""))
    for lang in support.LANGS:
        assert "/v1/self-setup/" in onboarding.page(lang)
    onboarding.test_step(dict(data, step="mail"), main, "en")
    assert sent == [("SSL", data["email"])]
    onboarding.test_step(dict(data, step="storage"), main, "en")
    with pytest.raises(ValueError):
        onboarding.storage_options(dict(kind="local", path="relative"), test=True)
    assert onboarding.wizard(data, main) == "https://my.example.org/admin"
    env = support.cloudctl.read_env(onboarding.ENV)
    assert env["AGENT_RUNTIME_INITIAL_ADMINS"] == data["email"]
    assert env["AGENT_RUNTIME_LOCAL_DIR"] == str(site / "data/local-files")
    assert env["AGENT_RUNTIME_SITE_LINK_URL"] == main
    assert json.loads((site / "smtp.json").read_text())["encryption"] == "SSL"
    assert data["code"] not in onboarding.ENV.read_text()


def test_custom_primary_cannot_be_used_as_site_domain(monkeypatch, tmp_path):
    monkeypatch.setattr(onboarding, "ENV", tmp_path / "server.env")
    monkeypatch.setattr(onboarding.deployment, "PRIMARY_HOST", "")
    fields = dict(domain="team.example.org", admin="me@example.org", mail_from="mail@example.org", code="once")
    with pytest.raises(bootstrap.Problem, match="invalid"):
        onboarding.configure(fields, "https://team.example.org")
    with pytest.raises(ValueError):
        onboarding.test_step(dict(step="domain", hostname=fields["domain"]), "https://team.example.org", "en")
    with pytest.raises(SystemExit):
        ctl.parse(["install", "--key", "0" * 64, "--source", "https://pkg.example.org"])


def test_update_never_uses_commit_as_version(monkeypatch, tmp_path):
    monkeypatch.setattr(self_update, "BASE", tmp_path)
    (tmp_path / "requests").mkdir()
    api = FastAPI()
    api.include_router(self_update.router(lambda: None, lambda: "0.5.194"))
    with TestClient(api) as client:
        path = self_update.PATH
        assert client.get(path).json()["current"] == "0.5.194"
        support.write(tmp_path / "status.json", dict(state="available", current="abc1234", latest="abc1235"))
        assert client.get(path).json() == dict(state="failed", current="0.5.194", latest="未知版本")
        assert client.post(path + "?version=abc1235").status_code == 409
        support.write(tmp_path / "status.json", dict(state="available", current="0.5.193", latest="0.5.195"))
        assert client.get(path).json() == dict(state="available", current="0.5.194", latest="0.5.195")
        assert client.post(path + "?version=0.5.195").status_code == 202
