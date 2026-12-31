"""Verify raw webhook bytes before dispatch. Provider credentials are never forwarded as headers."""
import hmac
import re
import time

from server.ide_cloud import check, field, parse, sha

ADAPTERS = ("generic", "github", "linear")


def signed(ok):
    check(ok, 401, "invalid_signature")


def recent(stamp):
    signed(isinstance(stamp, str) and re.fullmatch("[0-9]{1,12}", stamp)
           and abs(int(stamp) - time.time()) <= 300)
    return stamp.encode()


def verify(adapter, secret, headers, raw):
    def mac(data, header, prefix="sha256="):
        expected = prefix + hmac.digest(secret.encode(), data, "sha256").hex()
        signed(hmac.compare_digest(expected.encode(), headers.get(header, "").encode()))

    kind, delivery = "message", ""
    if adapter == "generic":
        stamp = recent(headers.get("x-roan-timestamp"))
        mac(stamp + b"." + raw, "x-roan-signature")
        delivery = headers.get("x-roan-delivery", "")
    elif adapter == "github":
        mac(raw, "x-hub-signature-256")
        kind = field(headers, "x-github-event")
        delivery = field(headers, "x-github-delivery")
    elif adapter == "linear":
        mac(raw, "linear-signature", "")
        delivery = headers.get("linear-delivery", "")
    else:
        signed(False)

    data = parse(raw)
    if adapter == "github" and kind == "ping":
        return {"ok": True}
    if adapter == "linear":
        ts = data.get("webhookTimestamp")
        signed(type(ts) is int and abs(ts - time.time() * 1000) <= 60000)
        kind = field(data, "type")
    check(len(delivery) <= 200)
    return kind, delivery or sha(raw), data
