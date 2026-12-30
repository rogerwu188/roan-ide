"""An invited member starts in a connected tool, with no in-browser dispatch."""
import pytest
from playwright.sync_api import expect, sync_playwright

from pool_helpers import join_public_worker
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_workbench_layout import route

DESKTOP, PHONE = {"width": 1280, "height": 800}, {"width": 390, "height": 844}
def invited(s, c, email):
    """The real path: an admin invites (the public pool has a machine), the invitee accepts in the browser."""
    r = c.post("/v1/invitations", headers=ADMIN, json={"email": email, "invite": False})
    assert r.status_code == 201, r.text
    joined = c.post("/v1/auth/accept-invite", json={"token": r.json()["invite_url"].split("#invite=")[1]})
    assert joined.status_code == 200, joined.text
    token = joined.cookies.get(s.SESSION_COOKIE)
    c.cookies.clear()   # only the page carries the session
    assert token
    return {"Cookie": s.SESSION_COOKIE + "=" + token, "X-AR-Session": "1"}


def open_page(pw, c, auth, viewport):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))   # auth is read per request: swapping it = another account
    page.goto("http://testserver/admin")
    return browser, page, errors


def tasks_of(s, email):
    return s.db.all("SELECT project, prompt FROM tasks WHERE submitter_email=?", email)


def fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["1280x800", "390x844"])
def test_invitee_opens_tool_setup(runtime, viewport):
    s, c = runtime
    join_public_worker(c, ADMIN)
    auth = invited(s, c, "new@example.org")
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, viewport)
        try:
            expect(page.locator("#startCard")).to_be_visible()
            expect(page.locator("#startWebGo,#bPrompt,#composer")).to_have_count(0)
            expect(page.locator("#startCard")).not_to_contain_text("直接在网页派单")
            expect(page.locator("#startCard")).not_to_contain_text("不接工具也能用")
            fits(page)
            page.click("#startJoinGo")
            expect(page.locator("#wbClientsDrawer")).to_be_visible()
            assert not tasks_of(s, "new@example.org") and not errors
        finally:
            browser.close()
