"""Normalize model image inputs in memory. Only the scheduler contacts public HTTPS hosts."""
import asyncio
import base64
import http.client
import re
import socket
import ssl
from urllib.parse import urlsplit

from server import project_repositories

MIMES = ("image/jpeg", "image/png", "image/webp", "image/gif")


class InvalidImage(ValueError):
    pass


def source(part: dict, anthropic: bool) -> dict:
    """Validate the wire shape before allowing any network I/O."""
    if anthropic and part.get("type") == "image":
        obj = part.get("source")
        if isinstance(obj, dict) and obj.get("type") == "base64":
            if obj.get("media_type") in MIMES and isinstance(obj.get("data"), str):
                return {"media_type": obj["media_type"], "data": obj["data"]}
        url = obj.get("url") if isinstance(obj, dict) and obj.get("type") == "url" else None
    elif not anthropic and part.get("type") == "image_url":
        obj = part.get("image_url")
        url = obj.get("url") if isinstance(obj, dict) else None
        if isinstance(url, str) and url.startswith("data:"):
            header, sep, data = url.partition(",")
            if sep and header.endswith(";base64") and header[5:-7] in MIMES:
                return {"media_type": header[5:-7], "data": data}
    else:
        raise InvalidImage
    if not isinstance(url, str) or not re.fullmatch(r"https://[^\s\x00-\x1f\x7f\\]{1,8192}", url, re.I):
        raise InvalidImage
    return {"url": url}


def download(url: str, limit: int) -> bytes:
    parts = urlsplit(url)
    host = parts.hostname
    if not host or parts.scheme != "https" or parts.username is not None or "%" in host or parts.fragment:
        raise InvalidImage
    port = parts.port or 443
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or any(not project_repositories.public_ip(addr[4][0]) for addr in addresses):
        raise InvalidImage
    # Connect to the already checked numeric address. Keep the original name for TLS and Host.
    # No environment proxies, cookies, authorization, automatic redirects or decompression.
    family, kind, proto, _, address = addresses[0]
    conn = http.client.HTTPSConnection(host, port, timeout=8)
    try:
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(8)
            sock.connect(address)
            conn.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            conn.request("GET", path, headers={"Accept": ", ".join(MIMES)})
            with conn.getresponse() as response:
                if response.status != 200 or (response.length or 0) > limit:
                    raise InvalidImage
                return response.read(limit + 1)
    finally:
        conn.close()


def image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise InvalidImage


async def normalize(messages: list, max_bytes: int) -> None:
    for message in messages:
        for image in message.get("images", []):
            limit = max_bytes
            try:
                if "url" in image:
                    raw = await asyncio.wait_for(asyncio.to_thread(download, image["url"], limit), 15)
                else:
                    if len(image["data"]) > 4 * ((limit + 2) // 3):
                        raise InvalidImage
                    raw = base64.b64decode(image["data"], validate=True)
                mime = image_type(raw)
                if len(raw) > limit or mime != image.get("media_type", mime):
                    raise InvalidImage
            except (ValueError, OSError, http.client.HTTPException) as exc:
                raise InvalidImage from exc
            if "url" in image:
                image.clear()
                image.update(media_type=mime, data=base64.b64encode(raw).decode("ascii"))
            image["type"] = "base64"
