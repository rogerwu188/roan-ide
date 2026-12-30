"""Inviting members needs no terminal (Maintainer, 2026-12-28): members may join before the first machine does.

Synthetic only: an in-process app, machines joined through the real enroll/register path, mail replaced by a
recorder; nothing leaves the test."""
import json
import os
import re
import shutil
from urllib.parse import urlsplit

import pytest

from pool_helpers import join_public_worker
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401

INV, MEM, GATE = "/v1/invitations", "/v1/members", "/v1/pool/summary"


@pytest.fixture()
def app(runtime, monkeypatch):
    s, c = runtime
    sent = []
    monkeypatch.setattr(s.mailer, "configured", lambda: True)
    monkeypatch.setattr(s, "mail_later", lambda to, kind, parts: sent.append((to, kind)))
    return s, c, sent


def counts(s):
    return (s.db.one("SELECT COUNT(*) n FROM invitations")["n"], s.db.one("SELECT COUNT(*) n FROM members")["n"])


def gate(c, headers=ADMIN):
    """The page's answer and the server's: public_total >= 1 (one definition)."""
    return c.get(GATE, headers=headers).json()["public_total"]


EVERY_INVITE = [
    (INV, {"email": "a@example.org"}),                                  # mail (default invite=true)
    (INV, {"email": "a@example.org", "invite": False}),                 # link only: still an invitation
    (MEM, {"email": "a@example.org", "role": "admin"}),                 # invite omitted = true
    (MEM, {"email": "a@example.org", "role": "admin", "invite": True}),
    (MEM, {"email": "a@example.org", "role": "owner", "invite": True, "projects": ["default"]}),
    (MEM, {"email": "a@example.org", "role": "member", "invite": True}),
]


@pytest.mark.parametrize("path,body", EVERY_INVITE)
def test_empty_pool_can_invite(app, path, body):
    s, c, sent = app
    assert gate(c) == 0
    r = c.post(path, headers=ADMIN, json=body)
    assert r.status_code == 201, r.text
    assert sent == ([("a@example.org", "invite")] if body.get("invite", True) else [])


def test_explicit_no_invite_setup_still_works(app):
    s, c, sent = app
    r = c.post(MEM, headers=ADMIN, json={"email": "direct@example.org", "role": "member", "invite": False})
    assert r.status_code == 201 and r.json()["invited"] is False and "invite_url" not in r.json()
    assert sent == [] and s.db.one("SELECT COUNT(*) n FROM invitations")["n"] == 0


@pytest.mark.parametrize("role", ["member", "owner"])
def test_auth_before_pool(app, role):
    s, c, _ = app
    h = login(s, c, role, ["default"])
    for path, body in EVERY_INVITE:                                       # signed out or not an admin
        assert c.post(path, json=body).status_code == 401
        assert c.post(path, headers=h, json=body).status_code == 403
    assert c.get(GATE).status_code == 401
    join_public_worker(c, ADMIN)
    assert c.post(INV, headers=h, json={"email": "x@example.org", "invite": False}).status_code == 403


def test_old_invite_and_accounts_survive_an_empty_pool(app):
    s, c, _ = app
    join_public_worker(c, ADMIN, host="dev")
    old = c.post(INV, headers=ADMIN, json={"email": "late@example.org", "invite": False}).json()["invite_url"]
    again = c.post(INV, headers=ADMIN, json={"email": "late@example.org", "invite": False}).json()["invite_url"]
    member = login(s, c, "member", ["default"])
    assert c.put("/v1/machines/dev/pool", headers=ADMIN, json={"state": "removed", "confirm_host": "dev"}).is_success
    assert gate(c) == 0
    pending = c.get(MEM, headers=ADMIN).json()["pending_invites"]
    assert [p["email"] for p in pending] == ["late@example.org"]          # nothing cancelled
    assert c.get("/v1/me", headers=member).is_success                     # accounts untouched
    assert c.patch("/v1/members/member@example.org", headers=ADMIN, json={"role": "owner", "projects": ["default"]}).is_success
    c.cookies.clear()
    joined = c.post("/v1/auth/accept-invite", json={"token": old.split("#invite=")[1]})   # accepting needs no machine
    assert joined.status_code == 200, joined.text
    assert s.db.one("SELECT role FROM members WHERE email='late@example.org'")["role"] == "member"
    assert again


# ---- the page

def _route(c, headers, log, gate_override):
    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        if req.method == "POST" and url.path in (INV, MEM):
            log.append((url.path, json.loads(req.post_data or "{}")))
        if url.path == GATE and gate_override:
            kind = gate_override[0]
            if kind == "hold":
                return gate_override.append(route)
            if kind == "fail":
                return route.fulfill(status=503, content_type="application/json", body='{"error_code":"DOWN"}')
            if kind == "ok":
                return route.fulfill(status=200, content_type="application/json",
                                     body='{"public_total":1,"public_online":1,"public_usable":1,"private_usable":0,"at":"x"}')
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


def _open(browser, c, headers, log, gate_override, width=1440):
    page = browser.new_page(viewport={"width": width, "height": 1000})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", _route(c, headers, log, gate_override))
    page.goto("http://testserver/admin#members")
    return page, errors


def _resend(page, email):
    row = page.locator("#mList .mrow.pendingInvite").filter(has_text=email)
    row.locator(".mdots").click()
    row.get_by_role("menuitem", name="重新邀请").click()


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("summary", [[], ["fail"]])                       # no machine yet, or its status is unknown
def test_page_invites_without_a_terminal(app, browser, width, summary):
    from playwright.sync_api import expect
    s, c, sent = app
    admin = login(s, c, "admin", [])
    log = []
    page, errors = _open(browser, c, admin, log, summary, width)
    invite = page.locator("#mAdd button[type=submit]")
    expect(invite).to_be_enabled()
    expect(page.locator("#membersView")).not_to_contain_text("终端。")
    page.fill("#mEmail", "first@example.org")
    with page.expect_response("**/v1/invitations"):
        invite.click()
    expect(invite).to_have_text("已邀请")
    assert sent == [("first@example.org", "invite")]
    assert [b["email"] for _, b in log] == ["first@example.org"]
    _resend(page, "first@example.org")
    expect(page.locator("#mHint")).to_contain_text("确认角色和项目后可重新邀请，原链接仍有效。")
    expect(invite).to_be_enabled()
    assert not errors


def test_resend_from_pending_row_while_sending_and_after_success(app, browser):
    from playwright.sync_api import expect
    s, c, _ = app
    admin = login(s, c, "admin", [])
    join_public_worker(c, ADMIN)
    assert c.post(INV, headers=ADMIN, json={"email": "old@example.org", "invite": False}).status_code == 201
    log = []
    page, errors = _open(browser, c, admin, log, [])
    invite = page.locator("#mAdd button[type=submit]")
    expect(invite).to_be_enabled()
    held = []
    page.route("**/v1/invitations", lambda route: held.append(route))
    page.fill("#mEmail", "new@example.org")
    with page.expect_request("**/v1/invitations"):
        invite.click()
    expect(invite).to_have_text("邀请中")
    _resend(page, "old@example.org")                                     # while sending: nothing reset
    expect(page.locator("#mHint")).to_have_text("邀请发送中，请稍后重试。")
    expect(invite).to_have_text("邀请中")
    expect(invite).to_be_disabled()
    expect(page.locator("#mEmail")).to_have_value("new@example.org")
    page.unroute("**/v1/invitations")
    _route(c, admin, log, [])(held[0])
    expect(invite).to_have_text("已邀请")
    _resend(page, "old@example.org")                                     # after a success: works as before
    expect(page.locator("#mEmail")).to_have_value("old@example.org")
    expect(page.locator("#mHint")).to_contain_text("确认角色和项目后可重新邀请，原链接仍有效。")
    expect(invite).to_have_text("邀请成员")
    expect(invite).to_be_enabled()
    with page.expect_response("**/v1/invitations"):
        invite.click()
    expect(invite).to_have_text("已邀请")
    assert [b["email"] for _, b in log] == ["new@example.org", "old@example.org"]
    assert s.db.one("SELECT COUNT(*) n FROM invitations WHERE email='old@example.org'")["n"] == 2   # both links live
    assert not errors
