"""成员与接入 has exactly one 邀请成员 button, the form's own submit.

Synthetic only: the page talks to an in-process FastAPI app through Playwright routes, every other host is
aborted, and mail goes to a recording stub (nothing is sent, no real invitation leaves the test).
Set AR_SHOT_DIR=<dir> to also save desktop / phone screenshots (fake example.org addresses only)."""
import json
import os
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from pool_helpers import join_public_worker
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from page_source import chinese

HTML = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
ACCENT = "rgb(79, 70, 229)"   # --accent


def test_one_invite_button_in_markup():
    assert "mInviteOpen" not in HTML   # markup, CSS, script: the scroll-only header button is gone, not hidden
    view = HTML[HTML.index('<section id="membersView"'):HTML.index("</section>", HTML.index('id="membersView"'))]
    assert view.count(">邀请成员</button>") == 1
    form = view[view.index('<form class="madd" id="mAdd"'):view.index("</form>", view.index('id="mAdd"'))]
    assert '<button class="primary" type="submit">邀请成员</button>' in form
    for field in ('id="mEmail"', 'id="mRole"', 'id="mProjects"', 'id="mInvite"'):
        assert form.index(field) < form.index(">邀请成员</button>"), field
    head = view[view.index('class="head mhead"'):view.index('<form class="madd"')]
    assert 'id="mSearch"' in head and "<button" not in head
    assert 'state === "done" ? "已邀请" : "邀请成员"' in HTML
    assert "确认角色和项目后可重新邀请，原链接仍有效。" in HTML and "点「邀请」" not in HTML
    css = re.search(r"#mAdd button\[type=submit\] \{[^}]*\}", HTML).group(0)
    assert "background: var(--accent)" in css and "color: #fff" in css


def _app_route(c, headers, log, fail):
    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        if req.method == "POST" and url.path in ("/v1/invitations", "/v1/members"):
            log.append((url.path, json.loads(req.post_data or "{}")))
            if fail:
                fail.pop()
                return route.fulfill(status=503, content_type="application/json",
                                     body=json.dumps({"detail": {"error_code": "BUSY", "message": "稍后再试"}}))
        h = {k: v for k, v in req.headers.items() if k == "content-type"}
        r = c.request(req.method, url.path + ("?" + url.query if url.query else ""),
                      content=req.post_data_buffer, headers={**h, **headers})
        route.fulfill(status=r.status_code, body=r.content, content_type=r.headers.get("content-type", "text/plain"))
    return respond


@pytest.fixture()
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    if not shutil.which("google-chrome") and not shutil.which("chrome"):
        pytest.skip("needs Chrome")
    with sync_api.sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome")
        yield b
        b.close()


def _shot(page, name):
    out = os.environ.get("AR_SHOT_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.locator("#membersCard").screenshot(path=str(Path(out) / name))


def _open(browser, c, headers, log, fail, width=1440):
    page = browser.new_page(viewport={"width": width, "height": 1000})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", _app_route(c, headers, log, fail))
    page.goto("http://testserver/admin#members")
    return page, errors


def test_admin_invite_flow(runtime, browser, monkeypatch):
    from playwright.sync_api import expect
    s, c = runtime
    sent = []
    monkeypatch.setattr(s.mailer, "configured", lambda: True)
    monkeypatch.setattr(s.mailer, "send", lambda to, *a, **k: sent.append(to) or "stub")
    admin = login(s, c, "admin", [])
    join_public_worker(c, ADMIN)   # one real synthetic public machine
    log, fail = [], []
    page, errors = _open(browser, c, admin, log, fail)
    expect(page.locator("#mList .mrow").first).to_be_visible()

    expect(page.get_by_role("button", name="邀请成员", exact=True)).to_have_count(1)
    invite = page.locator("#mAdd button[type=submit]")   # by role name it stops matching once it reads 邀请中
    expect(invite).to_have_count(1)                                    # the only one on the page
    expect(page.locator("#membersView button").filter(has_text="邀请")).to_have_count(1)
    expect(invite).to_have_attribute("type", "submit")
    assert invite.evaluate("b => b.form && b.form.id") == "mAdd"
    expect(page.locator("#mAdd")).to_be_visible()                     # the form is always there
    expect(invite).to_be_enabled()
    expect(invite).to_have_css("background-color", ACCENT)
    expect(invite).to_have_css("color", "rgb(255, 255, 255)")
    email, btn = page.locator("#mEmail").bounding_box(), invite.bounding_box()
    assert abs((email["y"] + email["height"] / 2) - (btn["y"] + btn["height"] / 2)) <= 1   # same row, centred
    assert abs(email["height"] - btn["height"]) <= 1
    _shot(page, "members-desktop.png")

    # search still filters, independent of the form
    page.fill("#mSearch", "nobody-here")
    expect(page.locator("#mNone")).to_be_visible()
    page.fill("#mSearch", "")
    expect(page.locator("#mNone")).to_be_hidden()

    # click + rapid repeats while the request is in flight: one POST, 邀请中 then 已邀请
    held = []
    page.route("**/v1/invitations", lambda route: held.append(route))
    page.fill("#mEmail", "one@example.org")
    with page.expect_request("**/v1/invitations"):
        invite.click()
    expect(invite).to_have_text("邀请中")
    expect(invite).to_be_disabled()
    expect(invite).not_to_have_css("background-color", "rgb(241, 241, 243)")   # not the grey dead look
    invite.click(force=True)
    invite.dblclick(force=True)
    page.locator("#mEmail").press("Enter")
    page.locator("#mAdd").evaluate("f => { f.requestSubmit(); f.requestSubmit(); }")
    page.wait_for_timeout(200)
    assert len(held) == 1 and [p for p, _ in log] == []
    page.unroute("**/v1/invitations")
    _app_route(c, admin, log, fail)(held[0])
    expect(invite).to_have_text("已邀请")
    expect(invite).to_be_disabled()
    assert [b["email"] for _, b in log] == ["one@example.org"] and log[0][1]["invite"] is True
    expect(page.locator("#mHint")).to_have_text("邀请邮件已排队 · 72 小时有效")
    expect(page.locator("#mList .mrow").filter(has_text="one@example.org")).to_contain_text("待接受")
    page.locator("#mAdd").evaluate("f => f.requestSubmit()")   # 已邀请 blocks a resubmit
    page.wait_for_timeout(200)
    assert len(log) == 1

    # a new address re-arms it; Enter in the email field submits exactly once, without the mail box ticked
    page.fill("#mEmail", "two@example.org")
    expect(invite).to_have_text("邀请成员")
    expect(invite).to_be_enabled()
    page.uncheck("#mInvite")
    with page.expect_response("**/v1/invitations"):
        page.locator("#mEmail").press("Enter")
    expect(invite).to_have_text("已邀请")
    assert len(log) == 2 and log[1][1] == {"email": "two@example.org", "role": "member", "invite": False, "projects": []}
    expect(page.locator("#mHint")).to_have_text("复制邀请链接 · 72 小时有效")
    expect(page.locator("#mInvite")).to_be_checked()                 # the form resets to its defaults

    # a failure leaves the button usable; the retry goes through once
    fail.append(1)
    page.fill("#mEmail", "three@example.org")
    invite.click()
    expect(page.locator("#mHint")).to_have_class(re.compile(r"\berr\b"))
    expect(invite).to_have_text("邀请成员")
    expect(invite).to_be_enabled()
    expect(page.locator("#mEmail")).to_have_value("three@example.org")
    with page.expect_response("**/v1/invitations"):
        invite.click()
    expect(invite).to_have_text("已邀请")
    assert [b["email"] for _, b in log] == ["one@example.org", "two@example.org", "three@example.org", "three@example.org"]

    # an admin / owner goes through /v1/members, still from the same button
    page.fill("#mEmail", "boss@example.org")
    page.select_option("#mRole", "admin")
    with page.expect_response("**/v1/members"):
        invite.click()
    expect(page.locator("#mHint")).to_contain_text("已添加 boss@example.org")
    assert log[-1][0] == "/v1/members" and log[-1][1]["role"] == "admin"

    # 重新发送 from a pending row: same form, same button
    row = page.locator("#mList .mrow.pendingInvite").filter(has_text="one@example.org")
    row.locator(".mdots").click()
    row.get_by_role("menuitem", name="重新邀请").click()
    expect(page.locator("#mEmail")).to_have_value("one@example.org")
    expect(page.locator("#mHint")).to_contain_text("确认角色和项目后可重新邀请，原链接仍有效。")
    expect(invite).to_be_enabled()
    assert "two@example.org" not in sent   # 发邀请邮件 unticked: no mail, not even to the stub
    assert not errors


def test_invite_phone(runtime, browser, monkeypatch):
    from playwright.sync_api import expect
    s, c = runtime
    monkeypatch.setattr(s.mailer, "configured", lambda: False)
    admin = login(s, c, "admin", [])
    join_public_worker(c, ADMIN)   # one real synthetic public machine
    log = []
    page, errors = _open(browser, c, admin, log, [], width=375)
    expect(page.get_by_role("button", name="邀请成员", exact=True)).to_have_count(1)
    invite = page.locator("#mAdd button[type=submit]")   # by role name it stops matching once it reads 邀请中
    expect(invite).to_have_count(1)
    expect(invite).to_be_visible()
    expect(invite).to_have_css("background-color", ACCENT)
    card = page.locator("#membersCard").bounding_box()
    for sel in ("#mEmail", "#mRole", "#mAdd .chk", "#mAdd button[type=submit]", "#mSearch"):
        b = page.locator(sel).bounding_box()
        assert b["x"] >= card["x"] - 0.5 and b["x"] + b["width"] <= card["x"] + card["width"] + 0.5, sel
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, "members-phone.png")
    page.fill("#mEmail", "phone@example.org")
    with page.expect_response("**/v1/invitations"):
        invite.click()
    expect(invite).to_have_text("已邀请")
    assert len(log) == 1
    assert not errors


@pytest.mark.parametrize("role", ["member", "owner"])
def test_non_admin_has_no_invite(runtime, browser, monkeypatch, role):
    from playwright.sync_api import expect
    s, c = runtime
    monkeypatch.setattr(s.mailer, "configured", lambda: False)
    headers = login(s, c, role, ["default"])
    page, errors = _open(browser, c, headers, [], [])
    page.wait_for_load_state("networkidle")
    # Both stored roles have a member session. The site-wide invitation
    # form is still restricted to administrators.
    expect(page.locator("#navMembers")).to_be_visible()
    expect(page.locator("#memberTeam")).to_be_visible()
    expect(page.locator("#mAdd")).to_be_hidden()
    expect(page.locator("#navMembers.locked")).to_have_count(0)
    expect(page.get_by_role("button", name="邀请成员", exact=True)).to_have_count(0)   # none visible / accessible
    assert c.post("/v1/invitations", headers=headers,
                  json={"email": "x@example.org", "role": "member", "invite": False}).status_code == 403
    assert c.post("/v1/members", headers=headers,
                  json={"email": "x@example.org", "role": "member", "invite": False}).status_code == 403
    assert not errors
