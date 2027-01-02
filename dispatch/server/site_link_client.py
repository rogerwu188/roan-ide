"""Customer-initiated, authenticated HTTPS. Only this installation's signing key is durable."""
import asyncio
import base64
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from common import config, deployment, site_spec
from server import mirror_storage, releases, site_link_wire as wire, site_identity as sites
from server.ha_gate import uptime
from server.site_messages import Reports

DAY = 86400
MAX_RANGE = 2_000_000_000
_active = None


def credentials():
    return config.ENV_FILE.parent / "private" / "site-link.json"


def installation():
    # The installer keeps the activation reply separate from the PEM key.
    path = config.get("AGENT_RUNTIME_SITE_LINK_FILE")
    return json.loads((Path(path) if path else credentials()).read_text())


def endpoint(primary):
    base = config.get("AGENT_RUNTIME_SITE_LINK_URL") or "https://" + primary
    url = urlsplit(base)
    if (not url.hostname or url.username is not None or url.query or url.fragment
            or url.path.rstrip("/") or not (url.scheme == "https" or
            url.scheme == "http" and url.hostname == "127.0.0.1")):
        raise ValueError("invalid primary URL")
    return base.rstrip("/")


def identity(data, primary):
    site = sites.Site(data["site"], data["hostname"], data["instance"])
    if (not sites.NAME.fullmatch(site.name) or site.name == "main" or site.hostname == primary
            or site.hostname != config.get("AGENT_RUNTIME_PUBLIC_HOST")
            or not site_spec.DOMAIN.fullmatch(site.hostname) or not site_spec.ID.fullmatch(site.instance)
            or not site_spec.ID.fullmatch(data["key_id"])):
        raise ValueError("invalid installation")
    return site


def local_site(primary):
    if config.standalone():
        return None
    try:
        return identity(installation(), primary)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def local_identity():
    """Local storage and branding need an owner, never a billing registration."""
    data = json.loads((config.ENV_FILE.parent / "local.json").read_text())
    site = sites.Site(data["site"], data["hostname"], data["instance"])
    if (not site.name.startswith("local-") or not sites.NAME.fullmatch(site.name)
            or "self-" + site.name != config.get("AGENT_RUNTIME_PROJECT")
            or site.hostname != config.get("AGENT_RUNTIME_PUBLIC_HOST") or not site_spec.ID.fullmatch(site.instance)):
        raise ValueError("invalid local installation")
    return site


_connect_lock = threading.Lock()


def connect(primary, code):
    """Reuse installer activation. Switch on the next boot, retaining the local project and its members."""
    from deploy.selfhost import onboarding
    with _connect_lock:
        env = config.ENV_FILE
        directory = env.parent
        if (not config.standalone() or mirror_storage.moved_site() or not code or code.startswith("move_")
                or config.parse_env_file(env).get("AGENT_RUNTIME_STANDALONE") != "1"):
            raise ValueError("not a local installation")
        site = local_identity()
        local = directory / "local.json"
        info = onboarding.read(local)
        main = info.get("main") or endpoint(primary)
        try:
            data = onboarding.activate(main, site.hostname, code, directory=directory)
        except onboarding.Problem:
            raise ValueError("activation failed") from None
        identity(data, primary)
        # A restore must never turn a connected site back into a local installation.
        onboarding.write(local, dict(info, connected=True, main=main))
        lines = [s for s in env.read_text().splitlines() if not s.startswith("AGENT_RUNTIME_STANDALONE=")]
        lines.extend(f"AGENT_RUNTIME_{k}={v}" for k, v in onboarding.link_settings(directory, main).items())
        onboarding.write(env, "\n".join(lines) + "\n")
        return data


def activate(primary, code, hostname, version):
    if not config.self_managed() or mirror_storage.moved_site() or hostname != config.get("AGENT_RUNTIME_PUBLIC_HOST"):
        raise ValueError("check site mode and hostname")
    if config.standalone():
        return connect(primary, code)
    if config.get("AGENT_RUNTIME_SITE_LINK_FILE"):
        # A second key would retire the installer's key, which installation() keeps reading.
        raise ValueError("use the installer to activate this site")
    key = Ed25519PrivateKey.generate()
    message = dict(code=code, hostname=hostname, version=version,
                   public_key=base64.b64encode(key.public_key().public_bytes_raw()).decode())
    wire.activation(message)
    path = credentials()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out, httpx.Client(trust_env=False, timeout=10) as https:
            sent = time.time_ns()
            response = https.post(endpoint(primary) + wire.BASE + "activate", json=message)
            received = time.time_ns()
            response.raise_for_status()
            data = response.json()
            identity(data, primary)
            if set(data) != {"site", "instance", "hostname", "key_id", "server_time_ns"}:
                raise ValueError("invalid activation")
            offset = data["server_time_ns"] - (sent + received) // 2
            json.dump(dict(data, offset=offset, private_key=base64.b64encode(key.private_bytes_raw()).decode()), out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return data




def bind(db, primary):
    global _active
    _active = db.plan.link = None
    mirror_storage._hosted_env = None
    db.plan.remote = mirror_storage.uses_site_link()
    if db.settlement_site and config.self_managed() and not db.plan.remote:
        from server import site_amounts
        site_amounts.prepare(db, imported=True)
    if db.plan.remote and db.settlement_site:
        data = installation()
        if identity(data, primary) != db.settlement_site:
            raise ValueError("site changed during startup")
        from server import site_amounts
        site_amounts.prepare(db)
        _active = db.plan.link = Client(db, primary, data)


def client():
    if _active is None or not mirror_storage.uses_site_link():
        raise ConnectionError("site not activated")
    return _active


def accounting_time(local):
    return local + _active.offset if _active and mirror_storage.uses_site_link() else local


class Client:
    def __init__(self, db, primary, data):
        self.db, self.site, self.kid = db, identity(data, primary), data["key_id"]
        self.reports = Reports()
        self.url = endpoint(primary)
        self.version = releases.installed(Path(__file__).resolve().parents[1]) or ""
        self.hosted = mirror_storage.remote_hosted()
        if not self.hosted and config.get("AGENT_RUNTIME_SITE_LINK_FILE"):
            pem = Path(config.get("AGENT_RUNTIME_SITE_LINK_KEY")).read_bytes()
            self.key = serialization.load_pem_private_key(pem, password=None)
            if not isinstance(self.key, Ed25519PrivateKey):
                raise ValueError("invalid installation key")
        else:
            self.key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(data["private_key"], validate=True))
        self.meta = "site_link:" + self.kid
        saved = db.one("SELECT value FROM meta WHERE key=?", self.meta)
        state = json.loads(saved["value"]) if saved else {}
        self.offset = state.get("offset", data.get("offset", 0))
        self.retired = state.get("retired", False)
        self.last = state.get("last", 0)
        self.clock_error = state.get("clock_error", False)
        elapsed = time.time() - self.last
        self.deadline = uptime() + DAY - elapsed if self.last and elapsed >= 0 else 0

    def offline(self):
        return self.retired or uptime() >= self.deadline

    def save(self):
        state = dict(offset=self.offset, last=self.last, retired=self.retired, clock_error=self.clock_error)
        self.db.run("INSERT OR REPLACE INTO meta VALUES(?,?)", self.meta, json.dumps(state))

    def headers(self, method, path, body):
        stamp, nonce = str(time.time_ns() + self.offset), secrets.token_hex(16)
        signature = self.key.sign(wire.signed(method, path, stamp, nonce, body))
        return {"X-Site": self.site.name, "X-Site-Key": self.kid, "X-Site-Time": stamp,
                "X-Site-Nonce": nonce, "X-Site-Signature": base64.b64encode(signature).decode(),
                "Content-Type": "application/json"}

    def check(self, response):
        if response.status_code == 403 and response.json().get("error_code") == "SITE_RETIRED":
            with self.db.conn.transaction():
                self.retired = True
                self.save()
            self.db.lease_wakeup.notify()
        if response.status_code != 200:
            raise ConnectionError("site link unavailable")
        reply = response.json()
        if (type(reply) is not dict or set(reply) != {"result", "server_time_ns"}
                or type(reply["server_time_ns"]) is not int or not 0 < reply["server_time_ns"] < 2**63
                or type(reply["result"]) is not dict):
            raise ValueError("invalid site response")
        return reply

    def observe(self, sent, received, elapsed, server, timed):
        # server - received <= offset <= server - sent. Reject a wall-clock
        # step during the sample, too. Long polls are never clock samples.
        width = received - sent
        good = 0 <= width <= MAX_RANGE and 0 <= elapsed <= MAX_RANGE and abs(width - elapsed) < 100_000_000
        with self.db.conn.transaction():
            if good and not server - received <= self.offset <= server - sent:
                # Keep a still-plausible calibration. Network jitter alone
                # must not move a short task's booking behind its metering.
                self.offset = server - (sent + received) // 2
            if timed:
                if not good and not self.clock_error:
                    logging.warning("对账已暂停，请检查服务器时间及网络，凭证将保留等待重发。")
                self.clock_error = not good
        return good

    def exchange(self, message, wait=5):
        if self.retired:
            raise ConnectionError("installation retired")
        if message.get("op") == "site_brand_save":
            message = dict(message, by="mirror")
        if message.get("op") == "site_plan" and self.version:
            message = dict(message, version=self.version)
        try:
            op = wire.validate(message, hosted=self.hosted)
        except (AttributeError, TypeError, KeyError, ArithmeticError, RecursionError) as exc:
            raise ValueError("invalid site message") from exc
        body = json.dumps(message, separators=(",", ":"), allow_nan=False).encode()
        if len(body) > wire.MAX_BODY:
            raise ValueError("site message too large")
        path = wire.BASE + "exchange"
        try:
            from server.site_models import private_transport
            with private_transport(), httpx.Client(trust_env=False, timeout=wait) as https:
                headers = self.headers("POST", path, body)
                start, sent = time.monotonic_ns(), time.time_ns()
                if not self.hosted:
                    self.reports.record(body)
                response = https.post(self.url + path, headers=headers, content=body)
                received, elapsed = time.time_ns(), time.monotonic_ns() - start
        except httpx.HTTPError:
            raise ConnectionError("site link unavailable") from None
        if response.status_code == 401:
            # An expired signature is never an acknowledgement. Calibrate the next try.
            try:
                stamp = response.json()["server_time_ns"]
                if type(stamp) is int and 0 < stamp < 2**63:
                    self.observe(sent, received, elapsed, stamp, False)
            except (ValueError, KeyError, TypeError):
                pass
        reply = self.check(response)
        result, stamp = reply["result"], reply["server_time_ns"]
        timed = op in wire.TIMED
        if timed and "through" in result and (type(result["through"]) is not int
                                                or not stamp - MAX_RANGE <= result["through"] <= stamp):
            raise ValueError("invalid settlement watermark")
        good = self.observe(sent, received, elapsed, stamp, timed)
        if timed and not good:
            self.save()
            raise TimeoutError("check server clocks")
        with self.db.conn.transaction():
            if self.retired:
                raise ConnectionError("installation retired")
            wake = self.offline()
            self.last, self.deadline = time.time(), uptime() + DAY
            self.save()
        if wake:
            self.db.lease_wakeup.notify()
        return result

    async def read(self, size):
        """Reader interface used by the existing plan and policy update loops."""
        path = wire.BASE + "watch"
        try:
            from server.site_models import private_transport
            with private_transport():
                async with httpx.AsyncClient(trust_env=False, timeout=53) as https:
                    response = await https.get(self.url + path, headers=self.headers("GET", path, b""))
            await asyncio.to_thread(self.check, response)
        except (httpx.HTTPError, OSError, ValueError):
            await asyncio.sleep(2)
        return b""


if __name__ == "__main__":
    import argparse
    import getpass
    config.load_env()
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["activate"])
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    activate(deployment.PRIMARY_HOST, getpass.getpass("激活码: "), config.get("AGENT_RUNTIME_PUBLIC_HOST"), args.version)
