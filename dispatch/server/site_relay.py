"""Share the systemd attachment socket with rates, cloud-space control messages, the plan, model sources and brand of a site.

Attachment operations retain their original peer, storage and dispatch checks.
Rate lookups require a pinned deployment but never select or probe storage.
"""
import asyncio
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import select
import socket
import sqlite3
import stat

from common import config
from server import activation, attachment_relay as relay, cloud_desktop, mirror_storage as ms


SETTLEMENT_EVENTS = "settlement_events_v1"
SETTLEMENT_FRAME_LIMIT = 128 * 1024
SETTLEMENT_BALANCE = "settlement_balance_v2"


@contextmanager
def _channel(wait):
    if config.standalone() or ms.remote_accounting():
        raise ConnectionError("no local primary")
    # No site control message changes the attachment diagnostics.
    entry = Path(relay.SOCKET).lstat()
    relay.require(stat.S_ISSOCK(entry.st_mode) and entry.st_uid == relay.LISTENER_OWNER
                  and not entry.st_mode & 7)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(wait)
        channel.connect(relay.SOCKET)
        relay.check_listener(channel)
        yield channel


def _exchange(message, limit, wait=1):
    if ms.moved_site():
        from server.migration_billing import send
        return send(message, limit, wait)
    if ms.remote_accounting():
        from server import site_link_client
        return site_link_client.client().exchange(message, wait=max(wait, 5))
    with _channel(wait) as channel:
        channel.sendall(json.dumps(message).encode() + b"\n")
        with channel.makefile("rb") as stream:
            reply = json.loads(stream.readline(limit))
            if isinstance(reply, dict) and set(reply) == {"echo"}:
                relay.require(re.fullmatch("[0-9a-f]{48}", reply["echo"]))
                channel.sendall(reply["echo"].encode() + b"\n")
                reply = json.loads(stream.readline(limit))
    if reply == {"error": "BUSY"}:
        raise TimeoutError()
    relay.require(isinstance(reply, dict) and set(reply) == {"result"})
    return reply["result"]


def send_usage(message):
    return _exchange(message, 1024)


def ide_members(message):
    from server import site_link_wire as wire
    if wire.validate(message) != wire.IDE_MEMBERS:
        raise ValueError("invalid IDE report")
    return _exchange(message, 1024, wait=5)


def cloud_space(message):
    return _exchange(message, 16384)


def site_brand():
    from server.site_brand import REPLY_BYTES, REQUEST as message
    return _exchange(message, REPLY_BYTES)


def site_brand_save(message):
    from server.site_brand import REPLY_BYTES
    return _exchange(message, REPLY_BYTES, wait=10)   # the primary decodes the logo first


async def fetch_models(message):
    if ms.remote_accounting():
        from server import site_link_client
        client = site_link_client.client()
        return await asyncio.to_thread(client.exchange, message), client, None
    entry = Path(relay.SOCKET).lstat()
    relay.require(stat.S_ISSOCK(entry.st_mode) and entry.st_uid == relay.LISTENER_OWNER
                  and not entry.st_mode & 7)
    reader, writer = await asyncio.open_unix_connection(relay.SOCKET, limit=relay.MAX_FRAME)
    try:
        relay.check_listener(writer.get_extra_info("socket"))
        writer.write(json.dumps(message).encode() + b"\n")
        reply = json.loads(await reader.readline())
        if isinstance(reply, dict) and set(reply) == {"echo"}:
            relay.require(re.fullmatch("[0-9a-f]{48}", reply["echo"]))
            writer.write(reply["echo"].encode() + b"\n")
            reply = json.loads(await reader.readline())
        relay.require(isinstance(reply, dict) and set(reply) == {"result"})
        return reply["result"], reader, writer
    except BaseException:
        writer.close()
        raise


