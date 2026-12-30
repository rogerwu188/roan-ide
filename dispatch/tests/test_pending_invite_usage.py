"""Synthetic usage responses must not act like clicks outside an open invitation menu."""
import pytest

from test_trial_ui import HOME, browser, pw, ui  # noqa: F401


@pytest.mark.parametrize("width", [1440, 375])
def test_delayed_usage_keeps_resend_open(ui, width):
    page, state, calls = ui
    page.set_viewport_size({"width": width, "height": 900})
    state["role"] = "admin"
    projects, usage = [], []
    pending = dict(email="pending@example.invalid", expires_at="2099-01-01T00:00:00Z")
    page.route("**/v1/members", lambda r: r.fulfill(json=dict(
        members=[], pending_invites=[pending], project="demo", mail_configured=True)))
    page.route("**/v1/pool/summary", lambda r: r.fulfill(json=dict(
        public_total=0, public_online=0, public_usable=0, private_usable=0)))
    page.route("**/v1/projects", lambda r: projects.append(r))
    page.route("**/v1/stats/usage?*", lambda r: usage.append(r))
    # The overview requests usage after projects resolve. Hold that response across navigation.
    page.route("**/v1/projects", lambda r: r.fulfill(json={"projects": []}), times=1)
    with page.expect_request("**/v1/stats/usage?*"):
        page.goto(HOME + "#overview")
    with page.expect_request("**/v1/projects"):
        page.evaluate("location.hash = 'members'")
    pw.expect(page.locator("#mAdd button[type=submit]")).to_be_enabled()
    page.fill("#mEmail", "draft@example.invalid")
    dots = page.locator(".pendingInvite .mdots")
    dots.click()
    resend = page.get_by_role("menuitem", name="重新邀请")
    pw.expect(resend).to_be_visible()
    projects.pop().fulfill(json={"projects": [{"name": "late"}]})
    pw.expect(page.locator('#mProjects input[value="late"]')).to_have_count(1)
    pw.expect(resend).to_be_visible()
    day = "2026-12-21"
    assert usage
    for held in usage:
        held.fulfill(json=dict(projects=[], daily={day: 123}, budget={"daily": {day: {"usd": 1}}}))
    pw.expect(dots).to_be_focused()
    pw.expect(dots).to_have_attribute("aria-expanded", "true")
    resend.click()
    pw.expect(page.locator("#mEmail")).to_have_value("pending@example.invalid")
    pw.expect(page.locator("#mHint")).to_have_text("确认角色和项目后可重新邀请，原链接仍有效。")
    assert all(method == "GET" for method, _ in calls)
    dots.click()
    page.click("#mEmail")
    pw.expect(resend).to_be_hidden()
