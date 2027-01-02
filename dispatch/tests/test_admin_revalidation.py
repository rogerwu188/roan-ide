"""Offline /admin shell checks. No scheduler lifespan, database, sign-in or external service."""
import asyncio
import gzip
import hashlib
import json
import os
import re
import threading
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from server import app as server


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_admin_cached", None)
    monkeypatch.setattr(server.config, "ENV_FILE", tmp_path / "missing.env")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", server.PRIMARY_HOST)
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "test")
    monkeypatch.setenv("AGENT_RUNTIME_S3_ENDPOINT", "https://storage.example")
    for key in server.login_links.DEFAULTS:
        monkeypatch.delenv(key, raising=False)
    c = TestClient(server.app)
    yield c
    c.close()


def revalidate(client, previous, **headers):
    return client.get("/admin", headers={"If-None-Match": previous.headers["etag"], **headers})


def test_simultaneous_build_then_no_render_read_hash_or_compression(client, monkeypatch):
    builds, packs = [], []
    render, pack = server._render_admin, server._admin_gzip
    loop_thread = threading.get_ident()

    def build(inputs):
        assert threading.get_ident() != loop_thread
        builds.append(inputs)
        return render(inputs)

    def compress(body):
        assert threading.get_ident() != loop_thread
        packs.append(len(body))
        return pack(body)

    monkeypatch.setattr(server, "_render_admin", build)
    monkeypatch.setattr(server, "_admin_gzip", compress)

    async def concurrent():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver") as c:
            return await asyncio.gather(*(c.get("/admin", headers={"Accept-Encoding": "gzip"}) for _ in range(4)))

    first, *rest = asyncio.run(concurrent())
    assert first.status_code == 200 and first.headers["content-encoding"] == "gzip"
    assert all(r.content == first.content and r.headers == first.headers for r in rest)
    assert len(builds) == 1 and packs == [len(first.content)]

    def unexpected(*args, **kwargs):
        pytest.fail("a warm request repeated work on the shell")

    monkeypatch.setattr(server, "_read_regular", unexpected)
    monkeypatch.setattr(server.i18n, "_read", unexpected)
    monkeypatch.setattr(server, "_admin_gzip", unexpected)
    monkeypatch.setattr(server.hashlib, "sha256", unexpected)
    assert revalidate(client, first).status_code == 304
    assert client.get("/admin", headers={"Accept-Encoding": "identity"}).content == first.content
    assert client.get("/admin", headers={"Accept-Encoding": "gzip"}).content == first.content
    handoff = client.get("/admin?key=single-use", headers={"If-None-Match": first.headers["etag"]})
    assert handoff.content == first.content and handoff.headers["cache-control"] == "no-store"
    assert "etag" not in handoff.headers and "content-encoding" not in handoff.headers


def test_brand_logo_login_and_menu_invalidate_immediately(client, monkeypatch):
    brand = server.site_brand.Brand(name="North", login="full")
    monkeypatch.setattr(server.site_brand, "_current", brand)
    first = client.get("/admin")
    assert "<title>North</title>" in first.text and 'id="loginFoot"' in first.text

    def change(previous, **values):
        nonlocal brand
        brand = replace(brand, **values)
        monkeypatch.setattr(server.site_brand, "_current", brand)
        result = revalidate(client, previous)
        assert result.status_code == 200 and result.headers["etag"] != previous.headers["etag"]
        assert revalidate(client, result).status_code == 304
        return result

    renamed = change(first, name="South")
    assert "<title>South</title>" in renamed.text and 'content="North"' not in renamed.text
    logo = change(renamed, logo="data:image/png;base64,YQ==")
    old_url = server.site_brand.logo_url(brand)
    assert old_url in logo.text
    new_logo = change(logo, logo="data:image/png;base64,Yg==")
    assert old_url not in new_logo.text and server.site_brand.logo_url(brand) in new_logo.text
    simple = change(new_logo, login="simple")
    assert 'id="loginFoot"' not in simple.text
    hidden = change(simple, api_entry=False)
    assert '<meta name="ar-api-off" content="1">' in hidden.text and '<meta name="ar-api-off" content="1">' not in simple.text
    assert server.site_brand.menu({"role": "admin"}) == {"api_entry": False}
    assert server.site_brand.menu({"role": "member"}) == {}


def test_change_during_render_never_publishes_previous_brand(client, monkeypatch):
    render = server._render_admin
    old, new = server.site_brand.Brand("First"), server.site_brand.Brand("Second")
    monkeypatch.setattr(server.site_brand, "_current", old)

    def changing(inputs):
        if inputs.brand == old:
            monkeypatch.setattr(server.site_brand, "_current", new)
        return render(inputs)

    monkeypatch.setattr(server, "_render_admin", changing)
    current = client.get("/admin")
    assert "<title>Second</title>" in current.text and 'content="First"' not in current.text
    assert revalidate(client, current).status_code == 304


def test_language_files_and_panel_follow_atomic_replacement(client, monkeypatch, tmp_path):
    static = tmp_path / "server/static"
    words = static / "i18n"
    words.mkdir(parents=True)
    (static / "admin.html").write_text("__I18N_VERSIONS__|/*__LOCAL_PROJECT_JS__*/")
    monkeypatch.setattr(server, "CODE_ROOT", tmp_path)
    for lang, word in (("en", "hello"), ("es", "hola"), ("ko", "안녕")):
        (words / f"{lang}.json").write_text(json.dumps({"x": word}))
    first = client.get("/admin", headers={"Accept-Language": "es"})
    versions = json.loads(first.text.split("|")[0])
    assert set(versions) == {"en", "es", "ko"}
    for lang, word in (("es", "hola"), ("ko", "안녕"), ("en", "hello")):
        headers = {"Accept-Language": lang, "X-AR-Lang": lang}
        assert revalidate(client, first, **headers).status_code == 304
        r = client.get(f"/admin/i18n/{lang}.json?v={versions[lang]}", headers=headers)
        assert r.json() == {"x": word} and "immutable" in r.headers["cache-control"]
    # Same size and mtime, but a new file. Both the shell and the dictionary must change.
    old = words / "es.json"
    staged = words / "new"
    staged.write_text(json.dumps({"x": "buen"}))
    os.utime(staged, ns=(old.stat().st_atime_ns, old.stat().st_mtime_ns))
    staged.replace(old)
    changed = revalidate(client, first)
    updated = json.loads(changed.text.split("|")[0])
    assert changed.status_code == 200 and updated["es"] != versions["es"] and updated["ko"] == versions["ko"]
    assert client.get("/admin/i18n/es.json").json() == {"x": "buen"}
    (words / "ko.json").unlink()
    removed = revalidate(client, changed)
    assert removed.status_code == 200 and "ko" not in json.loads(removed.text.split("|")[0])
    panel = static / "local-project.js"
    panel.write_text("added")
    added = revalidate(client, removed)
    assert added.status_code == 200 and added.text.endswith("|added")
    panel.write_text("edited")
    assert revalidate(client, added).text.endswith("|edited")


def test_cache_limits_and_host_aliases(client, monkeypatch):
    first = client.get("/admin", headers={"Accept-Encoding": "gzip"})
    shell = server._admin_cached
    assert len(shell.body) + len(shell.packed) <= server._ADMIN_BYTES < 10_000_000
    for n in range(server._ADMIN_TAGS + 2):
        alias = client.head("/admin", headers={"Host": f"alias-{n}.example", "If-None-Match": first.headers["etag"]})
        assert alias.status_code == 200 and server._admin_cached is shell
    assert len(shell.tags) == server._ADMIN_TAGS
    assert revalidate(client, first).status_code == 304
    monkeypatch.setattr(server, "_admin_cached", None)
    monkeypatch.setattr(server, "_ADMIN_BYTES", len(first.content))
    assert client.get("/admin").content == first.content and server._admin_cached.packed is None
    monkeypatch.setattr(server, "_admin_cached", None)
    monkeypatch.setattr(server, "_ADMIN_BYTES", 1)
    assert client.get("/admin").content == first.content and server._admin_cached is None


def test_shell_revalidation_and_legacy_get(client):
    first = client.get("/admin#members", headers={"Accept-Encoding": "identity"})
    assert first.status_code == 200 and first.headers["content-type"] == "text/html; charset=utf-8"
    assert int(first.headers["content-length"]) == len(first.content) > 0
    assert first.headers["x-admin-source-sha256"] == hashlib.sha256(server.ADMIN_HTML.read_bytes()).hexdigest()
    assert "__INSTALL_CURL__" not in first.text and "__DEFAULT_PROJECT_LABEL__" not in first.text
    assert re.fullmatch(r'W/"[0-9a-f]{64}"', first.headers["etag"])
    assert set(first.headers["cache-control"].split(", ")) == {
        "private", "no-cache", "max-age=0", "must-revalidate", "no-transform"}
    assert first.headers["vary"] == "Accept-Encoding"
    assert "frame-ancestors 'none'" in first.headers["content-security-policy"]
    assert first.headers["x-frame-options"] == "DENY"
    assert first.headers["referrer-policy"] == "no-referrer"
    assert first.headers["x-content-type-options"] == "nosniff"
    assert "set-cookie" not in first.headers
    assert "content-encoding" not in first.headers

    # A normal reload can carry cookies and revalidate across content codings.
    reload = revalidate(client, first, **{"Cache-Control": "max-age=0", "Accept-Encoding": "gzip",
                                         "Cookie": "theme=dark"})
    assert reload.status_code == 304 and reload.content == b""
    assert "content-length" not in reload.headers and "set-cookie" not in reload.headers
    for name in (*server.ADMIN_HEADERS, "etag", "vary", "x-admin-release", "x-admin-runtime-release",
                 "x-admin-source-sha256"):
        assert reload.headers[name] == first.headers[name]

    legacy = client.get("/admin", headers={"If-Modified-Since": "Wed, 31 Dec 2099 23:59:59 GMT"})
    assert legacy.status_code == 200 and legacy.content == first.content
    assert legacy.headers["etag"] == first.headers["etag"]
    head = client.head("/admin", headers={"Accept-Encoding": "identity"})
    assert head.status_code == 200 and head.headers["content-length"] == first.headers["content-length"]
    assert client.head("/admin", headers={"If-None-Match": head.headers["etag"]}).status_code == 304


def test_gzip_wire_bytes_and_conditional_requests(client, monkeypatch):
    plain = client.get("/admin", headers={"Accept-Encoding": "identity"})
    accept = {"Accept-Encoding": "gzip, deflate, br, zstd"}
    with client.stream("GET", "/admin", headers=accept) as first:
        wire = b"".join(first.iter_raw())  # .content is transparently decompressed by httpx
    assert first.status_code == 200 and first.headers["content-encoding"] == "gzip"
    assert int(first.headers["content-length"]) == len(wire) < len(plain.content) * 0.30
    assert gzip.decompress(wire) == plain.content
    print(f"/admin identity={len(plain.content)} B gzip={len(wire)} B")
    for name in (*server.ADMIN_HEADERS, "etag", "vary", "x-admin-release", "x-admin-runtime-release",
                 "x-admin-source-sha256"):
        assert first.headers[name] == plain.headers[name]
    head = client.head("/admin", headers=accept)
    assert head.status_code == 200 and head.content == b"" and head.headers == first.headers
    wrong = accept | {"If-None-Match": 'W/"wrong"', "Cookie": "theme=light"}
    with client.stream("GET", "/admin", headers=wrong) as miss:
        assert miss.status_code == 200 and miss.headers == first.headers
        assert b"".join(miss.iter_raw()) == wire

    def unexpected_compression(body):
        pytest.fail("a conditional hit must not compress the shell")

    monkeypatch.setattr(server, "_admin_gzip", unexpected_compression)
    for method in ("GET", "HEAD"):
        hit = client.request(method, "/admin", headers=accept | {"If-None-Match": first.headers["etag"]})
        assert hit.status_code == 304 and hit.content == b""
        assert "content-encoding" not in hit.headers and "content-length" not in hit.headers
        for name in ("etag", "cache-control", "vary", "content-security-policy"):
            assert hit.headers[name] == first.headers[name]


@pytest.mark.parametrize("accept, gzip_ok, protect", [
    ("", False, True), ("identity", False, True), ("br", False, False),
    ("GZip; Q=0.5, br", True, True), ("*;q=0.8", True, True),
    ("gzip;q=0.2, identity;q=0.8", False, True),
    ("gzip;q=0", False, True), ("gzip;q=0, *;q=1", False, False),
    ("br, gzip;q=0.000", False, False), ("gzip, identity;q=0", True, True),
    ("gzip;q=bad, br", False, False), ("xgzip", False, False),
])
def test_coding_negotiation(client, accept, gzip_ok, protect):
    headers = {"Accept-Encoding": accept}
    r = client.get("/admin", headers=headers)
    assert r.status_code == 200 and r.headers.get("content-encoding") == ("gzip" if gzip_ok else None)
    assert ("no-transform" in r.headers["cache-control"]) == protect
    hit = revalidate(client, r, **headers)
    assert hit.status_code == 304 and hit.headers["cache-control"] == r.headers["cache-control"]


def test_missing_repeated_and_unacceptable_codings(client):
    client.headers.pop("accept-encoding", None)
    first = client.get("/admin")
    assert first.status_code == 200 and "content-encoding" not in first.headers
    repeated = client.get("/admin", headers=[("Accept-Encoding", "*"), ("Accept-Encoding", "gzip;q=0")])
    assert "content-encoding" not in repeated.headers and repeated.content == first.content
    for accept in ("*;q=0", "br, identity;q=0, gzip;q=0"):
        r = revalidate(client, first, **{"Accept-Encoding": accept})
        assert r.status_code == 406 and r.headers["cache-control"] == "no-store"
        assert "etag" not in r.headers and "content-encoding" not in r.headers and not r.content


def test_if_none_match_weak_comparison_and_lists(client):
    first = client.get("/admin")
    weak = first.headers["etag"]
    strong = weak.removeprefix("W/")
    for value in (weak, strong, "*", f' "other,tag",\t{strong} , W/"last"', f', , {weak}, '):
        r = client.get("/admin", headers={"If-None-Match": value})
        assert r.status_code == 304 and r.content == b"", value
    r = client.get("/admin", headers=[("If-None-Match", '"other"'), ("If-None-Match", weak)])
    assert r.status_code == 304 and r.content == b""
    for value in ('"other"', '"*"', strong.strip('"'), weak.upper(), "w/" + strong,
                  "W/" + weak, weak + "suffix", '"other", *', f'"bad, {weak}, "bad"', weak + ', "unfinished'):
        r = client.get("/admin", headers={"If-None-Match": value})
        assert r.status_code == 200 and r.content == first.content, value


def test_only_plain_shell_is_revalidated(client):
    tag = client.get("/admin").headers["etag"]
    for path, status in (("/admin?key=1", 200), ("/admin?next=/connect/ide", 200),
                         ("/admin/connect/ide", 400), ("/v1/ide/downloads", 200)):
        r = client.get(path, headers={"If-None-Match": tag, "Accept-Encoding": "gzip"})
        assert r.status_code == status and r.headers["cache-control"] == "no-store"
        assert "etag" not in r.headers and "content-encoding" not in r.headers
    assert "etag" not in client.get("/v1/version", headers={"If-None-Match": "*"}).headers


def test_filled_bytes_and_storage_policy_invalidate(client, monkeypatch):
    first = client.get("/admin")
    monkeypatch.setenv("ROAN_SIGNUP_URL", "https://signup.example/apply")
    links = revalidate(client, first)
    assert links.status_code == 200 and "https://signup.example/apply" in links.text
    assert links.headers["x-admin-source-sha256"] == first.headers["x-admin-source-sha256"]
    monkeypatch.setattr(server.install_pkg, "INSTALL_CURL", "synthetic-install-command")
    install = revalidate(client, links)
    assert install.status_code == 200 and "synthetic-install-command" in install.text
    monkeypatch.setattr(server, "SITE_EXISTING", True)   # only such a site shows DEFAULT_LABEL
    monkeypatch.setattr(server, "DEFAULT_LABEL", "Label & Co")
    label = revalidate(client, install)
    assert label.status_code == 200 and "Label &amp; Co" in label.text
    monkeypatch.setenv("AGENT_RUNTIME_S3_ENDPOINT", "https://new-storage.example")
    storage = revalidate(client, label)
    assert storage.status_code == 200 and storage.content == label.content
    csp = storage.headers["content-security-policy"]
    assert "https://storage.example" not in csp and "connect-src 'self' https://new-storage.example;" in csp
    assert "img-src data: 'self' https://new-storage.example; media-src https://new-storage.example;" in csp
    assert revalidate(client, storage).status_code == 304


def test_site_isolation_even_with_identical_mirror_html(client, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "SITE_EXISTING", True)
    main = client.get("/admin", headers={"Host": server.PRIMARY_HOST})
    assert 'href="/try?from=login-hero"' in main.text
    # Keep the first DNS label (also used in inquiry links) identical across the mirrors.
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "mirror.a.example")
    a = revalidate(client, main, Host="mirror.a.example")
    assert a.status_code == 200 and 'href="/try?from=login-hero"' not in a.text
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "mirror.b.example")
    b = revalidate(client, a, Host="mirror.b.example")
    assert b.status_code == 200 and b.content == a.content
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "other-pool")
    other = revalidate(client, b)
    assert other.status_code == 200 and other.content == b.content
    monkeypatch.setattr(server.config, "ENV_FILE", tmp_path / "other-site" / "missing.env")
    site = revalidate(client, other)
    assert site.status_code == 200 and site.content == b.content
    alias = revalidate(client, site, Host=server.PRIMARY_HOST)
    assert alias.status_code == 200 and alias.content == b.content  # Host never selects the label


def test_release_switch_source_runtime_and_fallback(client, monkeypatch, tmp_path):
    client.headers["Accept-Encoding"] = "gzip"
    client.headers["Host"] = server.PRIMARY_HOST
    code, selected = tmp_path / "running", tmp_path / "selected"
    for root, commit in ((code, "a" * 40), (selected, "b" * 40)):
        (root / "server/static").mkdir(parents=True)
        (root / "server/static/admin.html").write_bytes(b"<body>same<!-- LOGIN_TRIAL --></body>")
        (root / ".release").write_text(commit)
    monkeypatch.setattr(server, "CODE_ROOT", code)
    monkeypatch.setattr(server, "ADMIN_HTML", code / "server/static/admin.html")
    monkeypatch.setattr(server, "SERVER_VERSION", server.release_info(code))
    old = client.get("/admin")
    current = tmp_path / "current"
    current.symlink_to(selected)
    new = revalidate(client, old)
    assert new.status_code == 200 and new.content == old.content
    assert new.headers["x-admin-release"] == "b" * 40 and new.headers["x-admin-runtime-release"] == "a" * 40
    assert revalidate(client, new).status_code == 304
    # An identical gzip payload cannot validate the wrong release on rollback.
    current.unlink()
    rollback = revalidate(client, new)
    assert rollback.status_code == 200 and rollback.headers["etag"] == old.headers["etag"]
    assert rollback.headers["content-encoding"] == "gzip" and rollback.content == old.content
    current.symlink_to(selected)
    monkeypatch.setitem(server.SERVER_VERSION, "commit", "c" * 40)
    runtime = revalidate(client, new)
    assert runtime.status_code == 200 and runtime.content == new.content
    page = selected / "server/static/admin.html"
    page.write_bytes(b"<body>edit</body>")
    edit = revalidate(client, runtime)
    assert edit.status_code == 200 and edit.content == page.read_bytes()
    assert edit.headers["x-admin-source-sha256"] != runtime.headers["x-admin-source-sha256"]
    read_regular = server._read_regular

    def failed_static_read(path, *args):
        if path == page:
            raise OSError("synthetic read failure after release selection")
        return read_regular(path, *args)

    monkeypatch.setattr(server, "_read_regular", failed_static_read)
    # An unchanged file is no longer read. Force a cold read of the selected release.
    page.write_bytes(b"<body>new edit</body>")
    fallback = revalidate(client, edit)
    assert fallback.status_code == 200 and fallback.content == old.content
    assert 'href="/try?from=login-hero"' in fallback.text
    assert fallback.headers["x-admin-release"] == "c" * 40
    assert revalidate(client, fallback).status_code == 304
    monkeypatch.setattr(server, "ADMIN_HTML", tmp_path / "unavailable")
    unavailable = client.get("/admin", headers={"If-None-Match": "*"})
    assert unavailable.status_code == 503 and unavailable.headers["retry-after"]
    assert 'href="/try?from=login-hero"' not in unavailable.text


@pytest.mark.skipif(not os.getenv("ADMIN_CACHE_BROWSER"), reason="optional local Chrome cache check")
def test_browser_reload_and_revisit(client):
    """Use loopback because Playwright request interception disables the browser's HTTP cache."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from playwright.sync_api import sync_playwright

    hits = []

    class Shell(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path != "/admin":  # no API, login, images or other services
                self.send_response(204)
                self.end_headers()
                return
            # Forward the actual gzip stream with its original encoding and length.
            with client.stream("GET", self.path, headers=list(self.headers.items())) as r:
                body = b"".join(r.iter_raw())
            self.send_response(r.status_code)
            for name, value in r.headers.items():
                self.send_header(name, value)
            self.end_headers()
            # Chrome sends each HTTP/1.1 header as "name: value\r\n", then a blank line.
            request_bytes = len(self.raw_requestline) + sum(len(k) + len(v) + 4 for k, v in self.headers.items()) + 2
            hits.append((self.headers.get("If-None-Match"), r.status_code, len(body),
                         r.headers.get("etag"), r.headers.get("content-encoding")))
            print(f"GET /admin request={request_bytes} B status={r.status_code} body={len(body)} B")
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Shell) as httpd, sync_playwright() as pw:
        url = f"http://127.0.0.1:{httpd.server_port}/admin#members"
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            browser = pw.chromium.launch(channel="chrome", args=[
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            ])
            page = browser.new_page(java_script_enabled=False, service_workers="block")
            page.goto(url)
            page.reload()
            page.goto("about:blank")
            page.goto(url)
            assert page.locator("#login").count() == 1
            browser.close()
        finally:
            httpd.shutdown()
            thread.join()
    condition, status, size, tag, coding = hits[0]
    assert condition is None and status == 200 and size > 0 and coding == "gzip"
    assert re.fullmatch(r'W/"[0-9a-f]{64}"', tag)
    assert hits[1:] == [(tag, 304, 0, tag, None)] * 2
