from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Error, expect, sync_playwright

from ide_sharing_helpers import runtime, site  # noqa: F401
from test_ide_artifacts import DATA, URL
from test_ide_skills import SHARES, archive, publish, share

ADMIN = "/v1/admin/ide-shares"


def test_takedown_and_privacy(site):
    s, c = site.s, site.c
    c.post(URL, headers=site.owner, json=DATA | dict(title="private"))
    page = c.post(URL, headers=site.owner, json=DATA | dict(public=True)).json()["shareUrl"]
    publish(site, archive())
    first, second = share(site), share(site, "v1")
    grant = c.post(SHARES + "/" + first["id"] + "/download-grants", json={}).json()["grant"]["url"]
    assert c.get(ADMIN, headers=site.web).status_code == 403
    assert c.get(ADMIN, headers=site.other).status_code == 403
    listing = c.get(ADMIN, headers=site.admin).json()["shares"]
    assert len(listing) == 3 and {row["url"] for row in listing} == {first["url"], second["url"], page}
    for target in (page, first["url"]):
        path = ADMIN + "/" + target.rsplit("/", 1)[1]
        assert c.delete(path, headers=site.web).status_code == 403
        assert c.delete(path, headers={"Cookie": site.admin["Cookie"]}).status_code == 403
        assert c.delete(path, headers=site.admin).json() == {"ok": True}
        assert c.get(target).status_code == c.delete(path, headers=site.admin).status_code == 404
    assert c.get(grant).status_code == 404
    assert c.get(second["url"]).status_code == 200
    assert len(c.get(ADMIN, headers=site.admin).json()["shares"]) == 1
    assert all(not x["shareUrl"] for x in c.get(URL, headers=site.owner).json()["artifacts"])
    audit = s.db.all("SELECT * FROM audit_log WHERE action='ide.unshare'")
    assert len(audit) == 2 and first["id"] not in str(audit)
    for lang, label in (("en", "Install in ROAN IDE"), ("ko", "ROAN IDE에서 설치"), ("es", "Instalar en ROAN IDE")):
        assert label in c.get(second["url"], headers={"Accept-Language": lang}).text


def test_browser_sandbox_and_admin_action(site):
    c = site.c
    data = DATA | dict(title="<img src=/untrusted>", public=True, content="""
        <h1>Visible</h1><script>document.querySelector('h1').textContent=document.cookie;
        fetch('/v1/me'); top.location='/admin';</script>
        <img src="/leak"><img src="https://example.org/leak"><iframe src="https://example.org/admin"></iframe>
        <style>body{background:url(https://example.org/leak)}</style>
        <form action="https://example.org/v1/tasks"><button>submit</button></form>""")
    link = c.post(URL, headers=site.owner, json=data).json()["shareUrl"]
    requests = []

    def handle(route):
        req, url = route.request, urlsplit(route.request.url)
        requests.append(url.path)
        if url.netloc != "example.org" or url.path in ("/favicon.ico", "/leak", "/untrusted") or "stream" in url.path:
            return route.abort()
        headers = {k: v for k, v in req.headers.items() if k in ("accept", "content-type", "x-ar-session", "x-ar-lang")}
        result = c.request(req.method, req.url, headers=headers | {"Cookie": site.admin["Cookie"]},
                           content=req.post_data_buffer)
        response_headers = {k: v for k, v in result.headers.items() if k not in ("content-encoding", "content-length")}
        route.fulfill(body=result.content, status=result.status_code, headers=response_headers)

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome")
        except Error as exc:
            if "not found" in str(exc) or "Executable doesn't exist" in str(exc):
                pytest.skip("Desktop Chrome required")
            raise
        try:
            ctx = browser.new_context(locale="zh-CN")
            ctx.route("**/*", handle)
            page = ctx.new_page()
            page.set_default_timeout(12000)
            page.goto(link)
            frame = page.frame_locator("iframe")
            expect(frame.locator("h1")).to_have_text("Visible")
            frame.locator("button").click()
            assert page.url == link
            assert set(requests) <= {urlsplit(link).path, "/favicon.ico"}
            page.goto("https://example.org/admin#settings/files")
            page.locator("#ideShareLoad").click()
            rows = page.locator("#ideShareRows")
            expect(rows).to_contain_text(data["title"])
            assert "/untrusted" not in requests
            page.on("dialog", lambda dialog: dialog.accept())
            rows.locator("button").click()
            expect(page.locator("#ideShareStatus")).to_contain_text("链接已下架")
            assert c.get(link).status_code == 404
        finally:
            browser.close()
