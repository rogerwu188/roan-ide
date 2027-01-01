"""Per-launch egress. The only route out of an isolated network.

A public connection is to the numeric address we checked. Model requests are
rebuilt here, with a worker-selected origin, path, headers and credentials.
The executor cannot choose the destination of an authenticated request.
"""
import asyncio
import contextlib
import errno
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from urllib.parse import urlsplit

import httpx

from adapters import model_gateway


def public_address(value):
    addr = ipaddress.ip_address(value)
    if addr.version == 4 and (addr == ipaddress.ip_address("168.63.129.16")
                              or addr in ipaddress.ip_network("192.0.0.0/24")):
        return False
    if addr.version == 6:
        # Exclude transition, NAT64, link/unique-local and scoped addresses.
        if (addr not in ipaddress.ip_network("2000::/3") or addr.sixtofour or addr.teredo
                or addr.scope_id):
            return False
    return (addr.is_global and not addr.is_multicast and not addr.is_reserved
            and not addr.is_loopback and not addr.is_link_local and not addr.is_unspecified)


def public_target(host, port):
    if not host or "%" in host or not 0 < port < 65536:
        raise ValueError()
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for family, _, _, _, address in answers:
        if not public_address(address[0]):
            raise ValueError()
        # A station may itself have a globally routable address.
        with socket.socket(family) as local:
            try:
                local.bind((address[0], 0))
            except OSError as exc:
                if exc.errno != errno.EADDRNOTAVAIL:
                    raise
            else:
                raise ValueError()
    return answers[0][4][0]


def _json(path):
    try:
        obj = json.loads(path.read_text())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _keychain(service):
    if sys.platform == "darwin":
        result = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                                capture_output=True, timeout=8, stdin=subprocess.DEVNULL)
        if not result.returncode:
            return json.loads(result.stdout)
    return {}


def credentials(task, origin):
    """Only called on the worker, never from the sandbox. No redirects or login endpoints."""
    claude = task["adapter"] == "claude_code"
    if grant := task.get(model_gateway.FEATURE):
        if not grant["base_url"].startswith("/w/model/") or not grant["token"]:
            raise ValueError()
        base = origin.rstrip("/") + grant["base_url"]
        return base + "/v1", {"authorization": "Bearer " + grant["token"]}
    if claude:
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        env = _json(home / "settings.json").get("env", {}) | os.environ
        base = env.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1"
        if token := env.get("ANTHROPIC_AUTH_TOKEN"):
            return base, {"authorization": "Bearer " + token}
        if key := env.get("ANTHROPIC_API_KEY"):
            return base, {"x-api-key": key}
        token = env.get("CLAUDE_CODE_OAUTH_TOKEN")
        if not token:
            auth = _json(home / ".credentials.json") or _keychain("Claude Code-credentials")
            token = auth["claudeAiOauth"]["accessToken"]
        return base, {"authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20"}
    if task["adapter"] != "codex":
        raise ValueError()
    from worker import probe
    home = probe.codex_home()
    auth = _json(home / "auth.json")
    settings = home / "config.toml"
    conf = probe.codex_config(settings.read_text()) if settings.is_file() else {}
    provider = conf.get("model_provider") or "openai"
    prov = conf.get("providers", {}).get(provider, {})
    base = prov.get("base_url") or os.getenv("OPENAI_BASE_URL") or conf.get("openai_base_url")
    if base or task.get("codex_local_api") or auth.get("OPENAI_API_KEY") or not auth.get("tokens"):
        key = os.getenv(prov.get("env_key") or "OPENAI_API_KEY") or os.getenv("CODEX_API_KEY") or auth.get("OPENAI_API_KEY")
        if key:
            return (base or "https://api.openai.com/v1").rstrip("/"), {"authorization": "Bearer " + key}
        if base or task.get("codex_local_api"):
            raise ValueError()
    if not auth:
        auth = _keychain("Codex Auth")
    tokens = auth["tokens"]
    headers = {"authorization": "Bearer " + tokens["access_token"], "originator": "codex_cli_rs"}
    if tokens.get("account_id"):
        headers["chatgpt-account-id"] = tokens["account_id"]
    return "https://chatgpt.com/backend-api/codex", headers


async def pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def tunnel(reader, writer, remote, upstream):
    streams = [asyncio.create_task(pipe(reader, upstream)), asyncio.create_task(pipe(remote, writer))]
    try:
        await asyncio.gather(*streams)
    finally:
        for stream in streams:
            stream.cancel()
        upstream.close()


class Broker:
    def __init__(self, task, origin):
        self.task = task
        self.origin = origin
        self.prefix = "/" + secrets.token_hex(24)
        self.active = set()
        self.dispatch = None

    def close(self):
        self.server.close()
        for client in self.active:
            client.cancel()

    async def forward(self, path, headers, reader, writer, *, dispatch=False):
        paths = ("/messages", "/messages/count_tokens") if self.task["adapter"] == "claude_code" else (
            "/responses", "/responses/compact")
        if not 0 < (size := int(headers["content-length"])) <= 64 << 20:
            raise ValueError()
        if dispatch and self.dispatch and path == "/mcp":
            base, auth = self.origin.rstrip("/"), {"authorization": "Bearer " + self.dispatch}
            send = {"accept": "application/json, text/event-stream"}
        elif not dispatch and path in paths:
            base, auth = await asyncio.to_thread(credentials, self.task, self.origin)
            send = {k: v for k, v in headers.items() if k in (
                "anthropic-version", "anthropic-beta", "accept", "user-agent", "openai-beta", "content-encoding")}
        else:
            raise ValueError()
        body = await reader.readexactly(size)
        if beta := auth.pop("anthropic-beta", ""):
            send["anthropic-beta"] = ",".join(dict.fromkeys([beta, *filter(None, send.get("anthropic-beta", "").split(","))]))
        send.update(auth)
        send["content-type"] = "application/json"
        async with httpx.AsyncClient(trust_env=False, timeout=600, follow_redirects=False) as client:
            async with client.stream("POST", base + path, content=body, headers=send) as response:
                if not response.is_success:
                    # No raw upstream error, account data, cookies or redirect headers.
                    writer.write(f"HTTP/1.1 {response.status_code} Error\r\nConnection: close\r\n\r\n".encode())
                    return
                mime = "text/event-stream" if "event-stream" in response.headers.get("content-type", "") else "application/json"
                writer.write(f"HTTP/1.1 {response.status_code} OK\r\nContent-Type: {mime}\r\nConnection: close\r\n\r\n".encode())
                async for chunk in response.aiter_bytes():
                    writer.write(chunk)
                    await writer.drain()

    async def serve(self, reader, writer):
        self.active.add(asyncio.current_task())
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 20)
            line, *rest = head.decode("latin1").strip().split("\r\n")
            method, target, version = line.split()
            headers = {}
            for item in rest:
                key, value = item.split(":", 1)
                headers[key.lower()] = value.strip()
            if method == "POST" and target.startswith(self.prefix + "/v1/"):
                await self.forward(target.split("?", 1)[0][len(self.prefix + "/v1"):], headers, reader, writer)
                return
            if method == "POST" and target == self.prefix + "/mcp":
                await self.forward("/mcp", headers, reader, writer, dispatch=True)
                return
            connect = method == "CONNECT"
            url = urlsplit("//" + target if connect else target)
            if (not connect and url.scheme != "http") or url.username is not None:
                raise ValueError()
            port = url.port or (443 if connect else 80)
            address = await asyncio.to_thread(public_target, url.hostname, port)
            remote, upstream = await asyncio.wait_for(asyncio.open_connection(address, port), 15)
            if connect:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                path = (url.path or "/") + ("?" + url.query if url.query else "")
                lines = [f"{method} {path} {version}", "Connection: close"]
                lines.extend(f"{k}: {v}" for k, v in headers.items() if k not in (
                    "proxy-authorization", "proxy-connection", "connection"))
                upstream.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin1"))
            await tunnel(reader, writer, remote, upstream)
        except Exception:
            with contextlib.suppress(OSError, RuntimeError):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
        finally:
            self.active.discard(asyncio.current_task())
            writer.close()
