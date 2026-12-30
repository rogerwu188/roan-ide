"""ide.roan.example.com serves the update paths ROAN IDE 0.1.3's updater asks for (redirects only)."""
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from server import ide_releases

IDE = {"Host": "ide.roan.example.com"}
S3 = "https://s3.example.com/roan-ide"
GH = "https://github.example.com/o/r/releases/download"
MAC_YML = """version: 0.1.4
files:
  - url: ROAN-IDE-0.1.4-mac-arm64.zip
    sha512: abc==
    size: 1
path: ROAN-IDE-0.1.4-mac-x64.zip
sha512: def==
releaseDate: '2026-12-19T02:09:55.446Z'
"""
WIN_YML = MAC_YML.replace("2026-12-19T02:09:55.446Z", "2026-12-19T02:10:58.684Z")

# The 0.1.3 parser (ide/src/main/updater/releases/updater-release-feed-fetch.ts), verbatim.
ENTRY_RE = re.compile(r"<entry>([\s\S]*?)</entry>")
TAG_HREF_RE = re.compile(r'href="https://github\.com/roan/roan/releases/tag/([^"]+)"')
UPDATED_RE = re.compile(r"<updated>([^<]+)</updated>")


class FakeRemote:
    def __init__(self, files):
        self.files, self.calls = files, []

    async def __call__(self, method, url):
        self.calls.append((method, url))
        if url not in self.files:
            return httpx.Response(404)
        if self.files[url] is None:
            return None  # unreachable
        return httpx.Response(200, text=self.files[url])


@pytest.fixture
def remote(monkeypatch):
    monkeypatch.setenv("ROAN_IDE_RELEASE_BASE", S3 + "/")
    monkeypatch.setenv("ROAN_IDE_GITHUB_DOWNLOAD", GH)
    fake = FakeRemote({f"{S3}/latest/latest-mac.yml": MAC_YML, f"{S3}/latest/latest.yml": WIN_YML,
                       f"{S3}/0.1.4/latest-mac.yml": MAC_YML, f"{S3}/0.1.4/latest.yml": WIN_YML,
                       f"{S3}/0.1.4/ROAN-IDE-0.1.4-mac-arm64.zip": ""})
    monkeypatch.setattr(ide_releases, "_http", fake)
    ide_releases.clear_cache()
    yield fake
    ide_releases.clear_cache()


@pytest.fixture
def c():
    from server.app import app
    session = TestClient(app, follow_redirects=False)  # no lifespan: the IDE host needs no DB
    yield session
    session.close()


def test_atom_parses_like_the_0_1_3_updater(c, remote):
    r = c.get("/releases.atom", headers=IDE)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/atom+xml")
    entries = ENTRY_RE.findall(r.text)
    assert len(entries) == 1
    assert TAG_HREF_RE.search(entries[0]).group(1) == "v0.1.4"  # normalizeTagToVersion strips only "v"
    assert UPDATED_RE.search(entries[0]).group(1) == "2026-12-19T02:09:55Z"
    import xml.etree.ElementTree as ET
    root = ET.fromstring(r.text)
    assert root.tag == "{http://www.w3.org/2005/Atom}feed"
    for child in ("id", "title", "updated"):
        assert root.find(f"{{http://www.w3.org/2005/Atom}}{child}") is not None


def test_atom_lists_every_platform_version_newest_first(c, remote):
    remote.files[f"{S3}/latest/latest-mac.yml"] = MAC_YML.replace("0.1.4", "0.1.10")
    tags = [TAG_HREF_RE.search(e).group(1) for e in ENTRY_RE.findall(c.get("/releases.atom", headers=IDE).text)]
    assert tags == ["v0.1.10", "v0.1.4"]


def test_atom_unavailable_is_5xx_not_an_empty_feed(c, remote):
    remote.files = {}
    r = c.get("/releases.atom", headers=IDE)
    assert r.status_code == 503 and "<entry>" not in r.text


def test_latest_download_redirects_to_the_latest_directory(c, remote):
    for name, target in [("latest-mac.yml", "latest-mac.yml"), ("latest.yml", "latest.yml"),
                         ("stable.yml", "latest.yml"), ("ROAN-IDE-0.1.4-mac-arm64.zip", "ROAN-IDE-0.1.4-mac-arm64.zip")]:
        for method in ("GET", "HEAD"):
            r = c.request(method, f"/releases/latest/download/{name}?noCache=1", headers=IDE)
            assert r.status_code == 302 and r.headers["location"] == f"{S3}/latest/{target}"
            assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("tag", ["v0.1.4", "ide-v0.1.4"])
def test_tag_download_prefers_the_version_directory(c, remote, tag):
    r = c.get(f"/releases/download/{tag}/latest-mac.yml", headers=IDE)
    assert r.status_code == 302 and r.headers["location"] == f"{S3}/0.1.4/latest-mac.yml"
    r = c.head(f"/releases/download/{tag}/ROAN-IDE-0.1.4-mac-arm64.zip", headers=IDE)
    assert r.status_code == 302 and r.headers["location"] == f"{S3}/0.1.4/ROAN-IDE-0.1.4-mac-arm64.zip"
    r = c.get(f"/releases/download/{tag}/stable.yml", headers=IDE)  # 0.1.3 Windows channel
    assert r.status_code == 302 and r.headers["location"] == f"{S3}/0.1.4/latest.yml"


def test_tag_download_falls_back_to_the_github_release(c, remote):
    r = c.get("/releases/download/v0.1.3/latest-mac.yml", headers=IDE)
    assert r.status_code == 302 and r.headers["location"] == f"{GH}/ide-v0.1.3/latest-mac.yml"
    assert ("HEAD", f"{S3}/0.1.3/latest-mac.yml") in remote.calls
    remote.files[f"{S3}/0.1.4/x.zip"] = None  # S3 unreachable: still answers
    r = c.get("/releases/download/v0.1.4/x.zip", headers=IDE)
    assert r.headers["location"] == f"{GH}/ide-v0.1.4/x.zip"


def test_tag_download_probe_is_cached(c, remote):
    for _ in range(3):
        c.head("/releases/download/v0.1.4/latest-mac.yml", headers=IDE)
    assert remote.calls.count(("HEAD", f"{S3}/0.1.4/latest-mac.yml")) == 1


@pytest.mark.parametrize("path", ["/releases/download/0.1.4/latest-mac.yml", "/releases/download/vx/latest-mac.yml",
                                  "/releases/download/v0.1.4/..", "/releases/download/v0.1.4/.hidden",
                                  "/releases/download/v0.1.4/a%2F..%2Fb", "/releases/latest/download/%2e%2e",
                                  "/releases/download/v0.1.4/a/b"])
def test_bad_paths_are_404(c, remote, path):
    assert c.get(path, headers=IDE).status_code == 404
    assert remote.calls == []


def test_latest_release_head_names_the_tag_the_0_1_3_fallback_parses(c, remote):
    r = c.head("/releases/latest", headers=IDE)
    assert r.status_code == 302
    assert re.fullmatch(r"https://github\.com/roan/roan/releases/tag/v0\.1\.4", r.headers["location"])
    r = c.get("/releases/latest", headers=IDE)
    assert r.status_code == 302 and r.headers["location"] == "/"


def test_only_the_ide_host_serves_release_paths(c, remote):
    for headers in ({}, {"Host": "agents.roan.example.com"}):
        assert c.get("/releases.atom", headers=headers).status_code == 404
    assert remote.calls == []


def test_version_key_orders_semver():
    versions = ["0.1.4", "0.1.11", "0.1.8", "0.1.10", "0.1.10-rc.10", "0.1.10-rc.2", "1.0.0", "0.2.0"]
    assert sorted(versions, key=ide_releases.version_key) == [
        "0.1.4", "0.1.8", "0.1.10-rc.2", "0.1.10-rc.10", "0.1.10", "0.1.11", "0.2.0", "1.0.0"]
