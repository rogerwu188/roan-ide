"""Keep the pending invitation menu live across a late project response."""
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from page_source import chinese

pw = pytest.importorskip("playwright.sync_api")
HTML = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text())


@pytest.mark.parametrize("width", [1440, 375])
def test_pending_menu_survives_late_projects(width):
    held, writes, errors = [], [], []
    pending = dict(email="pending@example.invalid", expires_at="2099-01-01T00:00:00Z")
    member = dict(email="member@example.invalid", role="member", projects=[], name="演示成员")

    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        if req.method != "GET":
            writes.append(url.path)
            return route.abort()
        if url.path == "/admin":
            return route.fulfill(content_type="text/html", body=HTML)
        if url.path == "/v1/projects":
            held.append(route)
            return
        data = {
            "/v1/me": dict(role="admin", via="session", email="admin@example.invalid"),
            "/v1/members": dict(members=[member], pending_invites=[pending], project="demo", mail_configured=True),
            "/v1/pool/summary": dict(public_total=0, public_online=0, public_usable=0, private_usable=0),
        }.get(url.path, dict(tasks=[], clients=[], sessions=[], workers=[], machines=[], dispatchers=[]))
        route.fulfill(json=data)

    with pw.sync_playwright() as driver:
        with driver.chromium.launch(executable_path=shutil.which("google-chrome")) as browser:
            page = browser.new_page(viewport={"width": width, "height": 920})
            page.route("**/*", respond)
            page.on("pageerror", lambda e: errors.append(e.message))
            page.goto("http://testserver/admin#members")
            pw.expect(page.locator("#mAdd button[type=submit]")).to_be_enabled()
            page.fill("#mEmail", "typing@example.invalid")
            row = page.locator("#mList .pendingInvite")
            dots = row.locator(".mdots")
            resend = row.get_by_role("menuitem", name="重新邀请")
            dots.click()
            pw.expect(resend).to_be_visible()
            assert held
            held.pop(0).fulfill(json={"projects": [{"name": "late"}]})
            # Synchronize on the project picker, not a timing estimate.
            pw.expect(page.locator('#mList .mpick input[value="late"]')).to_have_count(1)
            pw.expect(dots).to_be_focused(timeout=1000)
            pw.expect(dots).to_have_attribute("aria-expanded", "true")
            resend.click(timeout=2000)
            pw.expect(page.locator("#mHint")).to_have_text("确认角色和项目后可重新邀请，原链接仍有效。")
            pw.expect(page.locator("#mEmail")).to_have_value(pending["email"])
            assert not writes and not errors
