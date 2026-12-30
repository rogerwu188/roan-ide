"""the update endpoints that installed ROAN IDE builds ask ide.example.com for.

ROAN IDE 0.1.3 was packaged with `publish: null`; its updater hard-codes ide.example.com as a GitHub-style release host:

  GET  /releases.atom                          Atom feed; each <entry> must carry
                                               href="https://github.com/roan/roan/releases/tag/v<version>" (the 0.1.3
                                               parser only accepts that link, and only tags of the form v<version>)
  GET  /releases/download/<tag>/latest-mac.yml readiness probe + electron-updater generic feed of the chosen tag
  HEAD /releases/download/<tag>/<asset>        readiness probe of every file the manifest names
  GET  /releases/download/<tag>/<asset>        the zip / exe electron-updater downloads (sha512 checked client side)
  HEAD /releases/latest                        stable fallback: a 3xx whose Location is .../roan/roan/releases/tag/<tag>
  GET  /releases/latest/download/<file>        the feed set before a check resolves a tag

Windows builds of that line ask for the `stable` channel (stable.yml), the release only has latest.yml: aliased.

The packages live in the public download directory (ROAN_IDE_RELEASE_BASE, default the S3 roan-ide/ directory:
latest/ and <version>/); the GitHub Release (ROAN_IDE_GITHUB_DOWNLOAD, tag ide-v<version>) is the fallback for a
version directory without the file. The server only redirects: it never carries package bytes.
"""
import os
import re
import time
from datetime import datetime, timezone
from html import escape
from typing import Optional
from urllib.parse import quote

import httpx
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from common import deployment

DEFAULT_RELEASE_BASE = deployment.IDE_RELEASE_BASE
DEFAULT_GITHUB_DOWNLOAD = deployment.IDE_GITHUB_DOWNLOAD
# The only release link the 0.1.3 Atom / latest-release parsers accept (updater-release-feed-fetch.ts,
# updater-latest-stable-release.ts). It is parsed for the tag, never opened.
LEGACY_TAG_URL = "https://github.com/roan/roan/releases/tag/"
MANIFESTS = ("latest-mac.yml", "latest.yml")
ALIASES = {"stable.yml": "latest.yml"}  # Windows x64 `stable` channel -> the one Windows manifest the release has
VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")
TAG_RE = re.compile(r"(?:ide-)?v(" + VERSION_RE.pattern + r")")
FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ +-]{0,199}")
TIMEOUT = 5.0
TTL_OK, TTL_FAIL = 60.0, 10.0

_cache: dict = {}


def release_base() -> str:
    return (os.environ.get("ROAN_IDE_RELEASE_BASE") or DEFAULT_RELEASE_BASE).strip().rstrip("/")


def github_download() -> str:
    return (os.environ.get("ROAN_IDE_GITHUB_DOWNLOAD") or DEFAULT_GITHUB_DOWNLOAD).strip().rstrip("/")


def _cached(key, ttl_ok=TTL_OK, ttl_fail=TTL_FAIL):
    def wrap(fn):
        async def run(*args):
            hit = _cache.get((key, args))
            if hit and hit[0] > time.monotonic():
                return hit[1]
            value = await fn(*args)
            _cache[(key, args)] = (time.monotonic() + (ttl_ok if value else ttl_fail), value)
            return value
        return run
    return wrap


def clear_cache() -> None:
    _cache.clear()


async def _http(method: str, url: str) -> Optional[httpx.Response]:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
            return await client.request(method, url)
    except httpx.HTTPError:
        return None


@_cached("exists", ttl_ok=300.0, ttl_fail=30.0)
async def exists(url: str) -> bool:
    response = await _http("HEAD", url)
    return response is not None and 200 <= response.status_code < 300


@_cached("manifest")
async def manifest(url: str) -> Optional[dict]:
    """The top-level version / releaseDate of an electron-builder latest*.yml, or None."""
    response = await _http("GET", url)
    if response is None or response.status_code != 200:
        return None
    fields = {}
    for key in ("version", "releaseDate"):
        match = re.search(rf"^{key}:[ \t]*['\"]?([^'\"\r\n]+?)['\"]?[ \t]*$", response.text, re.M)
        if match:
            fields[key] = match.group(1)
    if not VERSION_RE.fullmatch(fields.get("version", "")):
        return None
    return fields


def version_key(version: str) -> tuple:
    core, _, pre = version.partition("-")
    # semver: numeric pre-release fields compare as numbers (rc.10 is newer than rc.2) and sort before words
    fields = tuple((0, int(p), "") if p.isdecimal() else (1, 0, p) for p in pre.split("."))
    return tuple(int(n) for n in core.split(".")) + ((1,) if not pre else (0, fields))


def _iso(value: Optional[str]) -> Optional[str]:
    try:
        stamp = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def published() -> list:
    """[{version, updated}] newest first, from the latest/ manifests of the download directory."""
    found: dict = {}
    for name in MANIFESTS:
        info = await manifest(f"{release_base()}/latest/{name}")
        if not info:
            continue
        updated = _iso(info.get("releaseDate"))
        known = found.setdefault(info["version"], updated)
        if updated and (not known or updated < known):
            found[info["version"]] = updated  # the first platform that shipped it
    return [{"version": v, "updated": found[v]} for v in sorted(found, key=version_key, reverse=True)]


def atom(releases: list) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries = []
    for release in releases:
        version, updated = escape(release["version"]), release["updated"] or now
        entries.append(
            "  <entry>\n"
            f"    <id>tag:{deployment.IDE_HOST},2026:release/v{version}</id>\n"
            f"    <updated>{updated}</updated>\n"
            f'    <link rel="alternate" type="text/html" href="{LEGACY_TAG_URL}v{version}"/>\n'
            f"    <title>ROAN IDE {version}</title>\n"
            f'    <content type="text">ROAN IDE {version}</content>\n'
            "    <author><name>ROAN</name></author>\n"
            "  </entry>\n")
    updated = max((r["updated"] for r in releases if r["updated"]), default=now)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="en-US">\n'
            f"  <id>https://{deployment.IDE_HOST}/releases</id>\n"
            f'  <link type="text/html" rel="alternate" href="https://{deployment.IDE_HOST}/"/>\n'
            f'  <link type="application/atom+xml" rel="self" href="https://{deployment.IDE_HOST}/releases.atom"/>\n'
            "  <title>ROAN IDE releases</title>\n"
            f"  <updated>{updated}</updated>\n" + "".join(entries) + "</feed>\n")


def _not_found() -> Response:
    return PlainTextResponse("Not Found", status_code=404)


def _redirect(url: str) -> Response:
    # 302 like GitHub's release downloads; never cached, the target moves with every release
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


def _file(name: str) -> Optional[str]:
    name = ALIASES.get(name, name)
    return name if FILE_RE.fullmatch(name) and ".." not in name else None


async def releases_atom(request: Request) -> Response:
    releases = await published()
    if not releases:  # never an empty feed: the updater would read it as "nothing newer"; 5xx makes it retry
        return PlainTextResponse("release feed unavailable", status_code=503, headers={"Retry-After": "60"})
    return Response(atom(releases), media_type="application/atom+xml; charset=utf-8",
                    headers={"Cache-Control": "no-store"})


async def latest_release(request: Request) -> Response:
    if request.method != "HEAD":
        return _redirect("/")  # a person opening the address gets the download page
    releases = [r for r in await published() if "-" not in r["version"]]
    if not releases:
        return PlainTextResponse("release feed unavailable", status_code=503, headers={"Retry-After": "60"})
    return _redirect(f"{LEGACY_TAG_URL}v{releases[0]['version']}")


async def latest_download(request: Request) -> Response:
    name = _file(request.path_params["name"])
    return _redirect(f"{release_base()}/latest/{quote(name)}") if name else _not_found()


async def tag_download(request: Request) -> Response:
    tag = TAG_RE.fullmatch(request.path_params["tag"])
    name = _file(request.path_params["name"])
    if not tag or not name:
        return _not_found()
    version = tag.group(1)
    direct = f"{release_base()}/{quote(version)}/{quote(name)}"
    if await exists(direct):
        return _redirect(direct)
    return _redirect(f"{github_download()}/ide-v{quote(version)}/{quote(name)}")


routes = [
    Route("/releases.atom", releases_atom, methods=["GET", "HEAD"]),
    Route("/releases/latest", latest_release, methods=["GET", "HEAD"]),
    Route("/releases/latest/download/{name}", latest_download, methods=["GET", "HEAD"]),
    Route("/releases/download/{tag}/{name}", tag_download, methods=["GET", "HEAD"]),
]
