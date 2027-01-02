"""First boot, run by systemd under the unprivileged site account."""
import base64
import hmac
import io
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bootstrap import check_ports, fetch, origin
from support import ETC, LANG, LANGS, ROOT, SITE, Problem, installation, link_settings, read, tr, version, write
from common import deployment, site_spec
from server import smtp_mail

FIELDS = ("domain", "admin", "mail_from", "code", "smtp_host", "smtp_port", "smtp_user", "smtp_password")
CERT = SITE / "acme"
ENV = SITE / "server.env"
PORT = 8791


def validate(values):
    try:
        if any(not isinstance(x, str) or len(x) > 1024 or not x.isprintable()
               for x in values.values()):
            raise ValueError
        domain = values["domain"].strip().lower()
        if (not site_spec.DOMAIN.fullmatch(domain) or len(domain) > 253 or
                domain == deployment.PRIMARY_HOST):
            raise ValueError
        sender = site_spec.admin_email(values["mail_from"].strip())
        admin = site_spec.admin_email(values["admin"].strip())
        host = values.get("smtp_host", "").strip()
        if host and not (site_spec.DOMAIN.fullmatch(host.lower()) or host == "localhost"):
            raise ValueError
        port = int(values.get("smtp_port") or "587")
        if not 1 <= port <= 65535 or (not host and (values.get("smtp_user") or values.get("smtp_password"))):
            raise ValueError
        smtp = None
        if host:
            smtp = smtp_mail.parse(dict(host=host, port=port,
                                        encryption=values.get("smtp_encryption") or ("SSL" if port == 465 else "STARTTLS"),
                                        username=values.get("smtp_user"), password=values.get("smtp_password"),
                                        sender=sender))
        return dict(domain=domain, admin=admin, mail_from=sender, smtp=smtp)
    except (KeyError, TypeError, ValueError, smtp_mail.Problem):
        raise Problem("invalid") from None


def activate(main, domain, code, *, replace=None, directory=None):
    directory = directory or SITE
    private = directory / "site.key"
    record = directory / "activation.json"
    if record.exists() and not replace:
        if read(record)["hostname"] != domain or not private.exists():
            raise Problem("activation")
        return read(record)
    if not private.exists():
        pem = subprocess.check_output(["openssl", "genpkey", "-algorithm", "ED25519"], timeout=10)
        write(private, pem.decode())
    der = subprocess.check_output(["openssl", "pkey", "-in", private, "-pubout", "-outform", "DER"], timeout=10)
    if len(der) != 44 or not der.startswith(bytes.fromhex("302a300506032b6570032100")):
        raise Problem("activation")
    public = der[-32:]
    body = dict(code=code, hostname=domain, public_key=base64.b64encode(public).decode(), version=version())
    out = io.BytesIO()
    try:
        moving = code.startswith("move_")
        if moving:
            body["revision"] = (ROOT / ".release").read_text().strip()
        endpoint = "/v1/site-move/claim" if moving else "/v1/site-link/activate"
        fetch(origin(main) + endpoint, out, 8192, body)
        reply = json.loads(out.getvalue())
        if moving:
            source = reply.pop("source")
            if (not site_spec.DOMAIN.fullmatch(source) or source == domain
                    or not site_spec.ID.fullmatch(reply["key_id"]) or not site_spec.ID.fullmatch(reply["instance"])
                    or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", reply["site"])
                    or reply["site"] in ("main", "samplesite")):
                raise ValueError
        if (not isinstance(reply, dict) or reply.keys() != {"site", "instance", "hostname", "key_id", "server_time_ns"}
                or reply["hostname"] != domain or type(reply["server_time_ns"]) is not int
                or reply["server_time_ns"] <= 0
                or any(not isinstance(reply[k], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", reply[k])
                       for k in ("site", "instance", "key_id"))):
            raise ValueError
    except (Problem, ValueError, TypeError, OSError, KeyError, AttributeError):
        raise Problem("activation") from None
    if replace and (not moving or source != replace["source"] or any(
            reply[k] != replace[k] for k in ("site", "instance", "hostname"))):
        raise Problem("activation")
    if moving:
        write(SITE / "move-origin.json", dict(reply, source=source, revision=body["revision"]))
        write(SITE / "move.json", dict(stage="waiting"))
    write(record, reply)
    return reply


def certificate(domain, renew=False):
    args = ["certbot", "--non-interactive", "--config-dir", CERT, "--work-dir", SITE / "work",
            "--logs-dir", SITE / "logs", "--cert-name", domain]
    if renew:
        args.extend(["renew", "--no-random-sleep-on-renew", "--http-01-address", "127.0.0.1",
                     "--http-01-port", "8792"])
    else:
        args.extend(["certonly", "--standalone", "-d", domain, "--agree-tos",
                     "--register-unsafely-without-email", "--keep-until-expiring"])
    try:
        socket.getaddrinfo(domain, 443)
        subprocess.run(args, check=True, timeout=240, stdout=subprocess.DEVNULL)
        live = CERT / "live" / domain
        write(SITE / "https.pem", (live / "fullchain.pem").read_text() + (live / "privkey.pem").read_text())
    except (OSError, subprocess.SubprocessError):
        raise Problem("dns") from None


def configure(values, main, *, storage=None):
    if ENV.exists():
        raise Problem("existing")
    cfg = validate(values)
    domain = cfg["domain"]
    code = values.get("code", "").strip()
    if domain == urlsplit(main).hostname or (code and not main):
        raise Problem("invalid")
    check_ports((80, 443, 8790))
    certificate(domain)
    options = storage_options({"kind": "local"} if storage is None else storage)
    if code or (SITE / "activation.json").exists():
        link = activate(main, domain, code)
        settings = link_settings(SITE, main)
    else:
        if (SITE / "move-origin.json").exists() or (SITE / "move.json").exists():
            raise Problem("activation")
        local = SITE / "local.json"
        if not local.exists():
            info = dict(hostname=domain, site="local-" + secrets.token_hex(10), instance=secrets.token_hex(16))
            if main and main != "https://" + deployment.PRIMARY_HOST:
                info["main"] = origin(main)
            write(local, info)
        settings = dict(STANDALONE=1)
        link = installation(SITE)
        if link["hostname"] != domain or link.get("connected"):
            raise Problem("existing")
    # No shared administrator key, tunnel, vendor login or hosted-site credentials.
    env = dict(SITE_MODE="self", PUBLIC_HOST=domain, HOST="127.0.0.1", PORT="8790",
               SERVER_URL="http://127.0.0.1:8790", DB=SITE / "data/runtime.db",
               PROJECT=("pool-" if (SITE / "move-origin.json").exists() else "self-") + link["site"],
               INITIAL_ADMINS="" if (SITE / "move-origin.json").exists() else cfg["admin"], MAIL_FROM=cfg["mail_from"],
               **settings,
               LOCAL_STORAGE_DIR=SITE / "data/files", SMTP_FILE=SITE / "smtp.json", **options)
    # The customer’s mail settings must survive the data directory swap during migration.
    if cfg["smtp"]:
        write(env["SMTP_FILE"], vars(cfg["smtp"]))
    (SITE / "data/files").mkdir(mode=0o700, parents=True, exist_ok=True)
    write(SITE / "haproxy.cfg", (ROOT / "deploy/selfhost/haproxy.cfg").read_text().replace("@HOST@", domain))
    write(ENV, "".join(f"AGENT_RUNTIME_{key}={value}\n" for key, value in env.items()) + "ROAN_SITE_PROVISIONING=0\n")
    return "https://" + domain + "/admin"


def storage_options(storage, test=False):
    from common.object_store import Creds, S3
    from server.local_store import private_dir
    if not isinstance(storage, dict) or not all(
            isinstance(v, str) and len(v) <= 1024 and v.isprintable() and v == v.strip() for v in storage.values()):
        raise ValueError
    if storage["kind"] == "local":
        root = Path(storage.get("path") or SITE / "data/local-files")
        if not root.is_absolute() or ".." in root.parts or root in (SITE, SITE / "data") or str(root).endswith(("'", '"')):
            raise ValueError
        (SITE / "data").mkdir(mode=0o700, exist_ok=True)
        private_dir(root, True)
        with tempfile.TemporaryFile(dir=root) as stream:
            probe = secrets.token_bytes(32)
            stream.write(probe)
            stream.seek(0)
            if stream.read() != probe:
                raise ValueError
        return dict(ATTACHMENT_STORE="local", LOCAL_DIR=root)
    if storage["kind"] != "s3":
        raise ValueError
    endpoint, bucket, region = (storage[k] for k in ("endpoint", "bucket", "region"))
    access, secret = storage["access_key"], storage["secret_key"]
    if (not re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]+)?/?", endpoint)
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
            or not re.fullmatch(r"[a-zA-Z0-9-]+", region) or not access or not secret):
        raise ValueError
    client = S3(endpoint, bucket, Creds(access, secret), region, timeout=10)
    key, probe = "orchestrator-files/setup-" + secrets.token_hex(16), secrets.token_bytes(32)
    client.request("PUT", key, body=probe)
    try:
        if client.request("GET", key).content != probe:
            raise ValueError
    finally:
        client.delete(key)
    path = SITE / "s3.env"
    if not test:
        write(path, f"AWS_ACCESS_KEY_ID={access}\nAWS_SECRET_ACCESS_KEY={secret}\n")
    return dict(ATTACHMENT_STORE="s3", S3_ENDPOINT=endpoint, S3_BUCKET=bucket, S3_REGION=region, S3_CREDS=path)


def test_step(body, main, lang):
    step = body["step"]
    if step == "code":
        if not body.get("code", "").strip():
            return
        out = io.BytesIO()
        fetch(origin(main) + "/v1/site-link/check", out, 1024, {"code": body["code"].strip()})
        if json.loads(out.getvalue()) != {"ok": True}:
            raise ValueError
    elif step == "domain":
        domain = body["hostname"].lower()
        if not site_spec.DOMAIN.fullmatch(domain) or domain in (deployment.PRIMARY_HOST, urlsplit(main).hostname) or len(domain) > 253:
            raise ValueError
        socket.getaddrinfo(domain, 443)
        check_ports((80, 443, 8790))
    elif step == "admin":
        site_spec.admin_email(body["email"])
    elif step == "mail":
        mail = smtp_mail.parse(body["mail"])
        title = tr(lang, "test_mail")
        smtp_mail.send(mail, site_spec.admin_email(body["email"]), title, title)
    elif step == "storage":
        storage_options(body["storage"], test=True)
    else:
        raise ValueError


def wizard(body, main):
    mail = smtp_mail.parse(body["mail"])
    values = dict(domain=body["hostname"], admin=body["email"], code=body.get("code", ""), mail_from=mail.sender,
                  smtp_host=mail.host, smtp_port=str(mail.port), smtp_user=mail.username,
                  smtp_password=mail.password, smtp_encryption=mail.encryption)
    return configure(values, main, storage=body["storage"])


def page(lang):
    from server import self_host_ui
    return self_host_ui.page("self-setup.html", lang)


class Form(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass

    def reply(self, status, data, mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data.encode())))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data.encode())

    def do_GET(self):
        lang = self.path[1:] if self.path[1:] in LANGS else LANG
        self.reply(200, page(lang), "text/html")

    def do_POST(self):
        lang = self.headers.get("X-Setup-Lang", self.path[1:])
        lang = lang if lang in LANGS else LANG
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 16384:
                raise ValueError
            body = self.rfile.read(size)
            if (not hmac.compare_digest(self.headers.get("X-Setup", "").encode(), self.server.token.encode())
                    or self.headers.get("Origin") != "http://127.0.0.1:" + str(self.server.server_port)):
                return self.reply(403, "{}")
            values = json.loads(body)
            if self.path == "/v1/self-setup/test":
                test_step(values, self.server.main, lang)
                return self.reply(200, '{"ok":true}')
            if self.path == "/v1/self-setup/complete":
                url = wizard(values, self.server.main)
            elif self.path[1:] in LANGS and isinstance(values, dict) and not values.keys() - set(FIELDS):
                # Already open installer tabs may still submit the original form.
                url = configure(values, self.server.main)
            else:
                raise ValueError
        except Problem as exc:
            step = {"dns": "domain", "activation": "code"}.get(exc.args[0])
            return self.reply(400, json.dumps({"error": tr(lang, *exc.args), "step": step}))
        except Exception:
            return self.reply(400, json.dumps({"error": tr(lang, "failed")}))
        if (SITE / "move.json").exists():
            from common.move_text import words
            self.reply(200, json.dumps({"ok": True, "url": url, "pending": words(lang, "pending")}))
        else:
            self.reply(200, json.dumps({"ok": True, "url": url}))


def start():
    settings = read(ETC / "setup.json")
    if settings.get("values"):
        try:
            configure(settings["values"], settings["main"])
        except Problem as exc:
            write(SITE / "setup-result", exc.args)
            sys.exit(tr(LANG, *exc.args))
        except Exception:
            write(SITE / "setup-result", ["failed"])
            sys.exit(tr(LANG, "failed"))
        return
    with HTTPServer(("127.0.0.1", PORT), Form) as server:
        server.token, server.main = settings["token"], settings["main"]
        while not ENV.exists():
            server.handle_request()


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["renew"]:
        certificate(installation(SITE)["hostname"], renew=True)
    else:
        start()
