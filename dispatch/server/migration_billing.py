"""After cutover keep the same book. Never expose the general-purpose hosted relay."""
import json
import threading
import time

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from common import config, site_spec
from server import migration_data as data, mirror_storage, self_host_release, site_link_wire as wire, site_relay
from server import site_migration, site_identity as sites
from server.site_messages import Reports

PATH = "/v1/site-move/accounting"
LOCK = threading.Lock()
SEEN = {}
REPORTS = Reports()


def allowed(message):
    if message == {"op": "site_plan"}:
        return True
    if message.get("op") not in {wire.HOSTS, wire.BALANCE, wire.EVENTS, wire.RATES, wire.IDE_MEMBERS,
                                 "site_usage", "site_usage_rows", "site_usage_mix", "site_health"}:
        return False
    wire.validate(message)
    return True


def send(message, limit, wait):
    from cryptography.hazmat.primitives import serialization
    info = mirror_storage.moved_site()
    base = config.get("AGENT_RUNTIME_SITE_LINK_URL")
    if not info or not base.startswith("https://") or not allowed(message):
        raise PermissionError
    key = serialization.load_pem_private_key((config.ENV_FILE.parent / "site.key").read_bytes(), password=None)
    body = site_migration.envelope(key, info["key_id"], message)
    # Keep only the validated payload, never the signed envelope.
    if self_host_release.on():
        REPORTS.record(json.dumps(message))
    sampled = time.monotonic_ns()
    try:
        with httpx.stream("POST", base + PATH, json=body, follow_redirects=False, trust_env=False,
                          timeout=wait) as response:
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes():
                data.check(len(raw) + len(chunk) <= limit + 128)
                raw.extend(chunk)
    except httpx.HTTPError as exc:
        raise ConnectionError from exc
    reply = json.loads(raw)
    data.check(reply["nonce"] == body["nonce"])
    result = reply["result"]
    if message["op"] == site_relay.SETTLEMENT_BALANCE:
        # Different hosts do not share a monotonic clock. A fresh HTTPS
        # challenge bounds the observation from below by this send time.
        result["sampled_ns"] = sampled
    return result


def mount(s):
    pass
