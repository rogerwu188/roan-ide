"""Offline admin shell tests. QR_PYTHON may point to an existing OpenCV interpreter."""
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

import pytest
from page_source import chinese

pw = pytest.importorskip("playwright.sync_api")
HTML = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text())
HOME = "https://demo.invalid/admin"
URL = HOME + "#trial=public-demo"
EMAIL = "user@example.invalid"
ROW = dict(email="friend@example.invalid", inviter=EMAIL, source="personal", created_at="2026-01-01T00:00:00Z")


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as driver:
        with driver.chromium.launch(executable_path=shutil.which("google-chrome")) as instance:
            yield instance


@pytest.fixture
def ui(browser):
    page = browser.new_page(service_workers="block", viewport={"width": 1280, "height": 880})
    page.set_default_timeout(5000)
    page.set_default_navigation_timeout(30000)  # The admin shell can take longer to load on shared workers.
    state = dict(role=None, result="pending", info=dict(enabled=True, site="演示站", expires_at=None),
                 trial=dict(enabled=False, url="", max_uses=0, used=0, expires_at=None,
                            allow_referrals=False, referrals=[]))
    calls, errors = [], []
    page.on("pageerror", lambda err: errors.append(err.message))

    def mock(route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.hostname != "demo.invalid":
            errors.append("external request")
            return route.abort()
        if path == "/admin":
            return route.fulfill(content_type="text/html", body=HTML)
        calls.append((req.method, path))
        data = dict(tasks=[], projects=[], clients=[], sessions=[], workers=[], members=[], machines=[],
                    email=EMAIL, stats=dict(running=0, queued=0, done_since=0), hosts=[])
        if path == "/v1/me":
            if not state["role"]:
                return route.fulfill(status=401, json={})
            data.update(role=state["role"], via="session")
        elif path == "/v1/me/merge-approvals":
            data = {"items": []}
        elif path == "/v1/trial/info":
            assert url.query == "ref=public-demo"
            if state.get("offline"):
                return route.abort()
            data = state["info"]
        elif path in ("/v1/trial/code", "/v1/trial/verify"):
            payload = req.post_data_json
            assert payload["email"] == EMAIL and payload["ref"] == "public-demo"
            if state.get("error"):
                return route.fulfill(status=409, json={"error_code": state["error"]})
            if path.endswith("/code"):
                data = dict(ok=True, resend_after=10, expires_in=300)
            else:
                assert bool(payload.get("code"))
                data = dict(ok=True, status=state["result"])
                if state["result"] in ("existing", "registered"):
                    state["role"] = "member"
        elif path == "/v1/admin/trial":
            assert state["role"] == "admin"
            if state.get("offline"):
                return route.abort()
            if req.method == "PUT":
                body = req.post_data_json
                assert set(body) == {"enabled", "max_uses", "expires_at", "allow_referrals"}
                state["trial"].update(body, url=URL if body["enabled"] else "")
            data = state["trial"]
        elif path == "/v1/admin/trial/rotate":
            assert req.method == "POST"
            state["trial"].update(url=URL + "-new")
            data = state["trial"]
        elif path == "/v1/me/trial":
            assert state["role"] == "member"
            data = {k: state["trial"][k] for k in ("enabled", "url", "referrals")}
        elif path == "/v1/auth/accept-invite":
            return route.fulfill(status=400, json={"error_code": "ALREADY_MEMBER"})
        return route.fulfill(json=data)

    page.route("**/*", mock)
    yield page, state, calls
    page.close()
    assert not errors


def decode(png, expected):
    subprocess.run([os.getenv("QR_PYTHON", sys.executable), "-c", """
import cv2, numpy as np, sys
im = cv2.imdecode(np.frombuffer(sys.stdin.buffer.read(), np.uint8), 0)
assert cv2.QRCodeDetector().detectAndDecode(im)[0] == sys.argv[1]
""", expected], input=png, check=True)


def test_admin(ui):
    page, state, calls = ui
    state["role"] = "admin"
    page.goto(HOME + "#members")
    page.click("#trialAdmin summary")
    assert page.input_value("#trialMax") == ""
    page.click("#trialSave")
    assert ("PUT", "/v1/admin/trial") not in calls
    page.fill("#trialMax", "30")
    page.fill("#trialUntil", "2039-05-01T12:30")
    page.check("#trialAllow")
    page.click("#trialSave")
    canvas = page.locator("#trialPublic canvas")
    canvas.wait_for()
    assert state["trial"]["max_uses"] == 30 and state["trial"]["allow_referrals"]
    assert state["trial"]["expires_at"].endswith("Z")
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.locator("#trialPublic").get_by_text("复制链接", exact=True).click()
    assert page.evaluate("navigator.clipboard.readText()") == URL
    canvas.evaluate("e => e.scrollIntoView({block: 'center'})")
    decode(canvas.screenshot(), URL)
    with page.expect_download() as download:
        page.get_by_text("下载二维码", exact=True).click()
    decode(download.value.path().read_bytes(), URL)
    page.set_viewport_size({"width": 360, "height": 740})
    assert page.locator("#trialAdmin").evaluate("e => e.scrollWidth <= e.clientWidth")
    canvas.evaluate("e => e.scrollIntoView({block: 'center'})")
    decode(canvas.screenshot(), URL)
    page.fill("#trialMax", "50")
    state["trial"].update(used=1, referrals=[ROW])
    page.wait_for_function("document.querySelector('#trialRecords').textContent.includes('friend')", timeout=8000)
    assert page.input_value("#trialMax") == "50"
    page.click("#trialOff")
    pw.expect(page.locator("#askTitle")).to_have_text("暂停扫码试用？")
    page.click("#askNo")
    assert state["trial"]["enabled"]
    page.click("#trialRotate")
    pw.expect(page.locator("#askText")).to_have_text("原试用链接和已经印出去的二维码会失效。")
    page.get_by_role("button", name="更换", exact=True).click()
    page.get_by_text(URL + "-new", exact=True).wait_for()
    page.click("#trialOff")
    page.locator("#askYes", has_text="暂停").click()
    canvas.wait_for(state="detached")
    assert not state["trial"]["enabled"]
    assert page.is_visible("#mEmail")


@pytest.mark.parametrize("result", ["pending", "invited", "existing", "registered"])
def test_scan(ui, result):
    page, state, calls = ui
    page.set_viewport_size({"width": 375, "height": 740})
    state["result"] = result
    page.goto(URL)
    page.fill("#trialEmail", EMAIL)
    page.evaluate("trialGo.click(); trialGo.click()")
    page.fill("#trialCode", str(secrets.randbelow(900000) + 100000))
    assert calls.count(("POST", "/v1/trial/code")) == 1
    assert page.is_disabled("#trialResend")
    assert page.evaluate("trialDialog.scrollWidth <= trialDialog.clientWidth")
    page.click("#trialGo")
    if result in ("existing", "registered"):
        page.wait_for_url("**/admin#workbench")
        page.locator('#app > [data-page="workbench"]').wait_for()
        assert not page.is_visible("#trialFriends")
    else:
        page.get_by_text("已登记，等待管理员开通。" if result == "pending" else "已有邀请，请通过邀请邮件中的链接加入。").wait_for()
        assert not page.is_visible("#trialGo")
    assert not any(path.startswith("/v1/auth/") for _, path in calls)


def test_member_poll(ui):
    page, state, calls = ui
    state["role"] = "member"
    state["trial"].update(enabled=True, url=URL, referrals=[ROW])
    page.goto(HOME)
    page.wait_for_function("!document.querySelector('#trialFriends').hidden")
    page.click("#wbMenuBtn")
    page.click("#wbFriends")
    decode(page.locator("#trialPersonal canvas").screenshot(), URL)
    assert "直属登记 1 人" in page.inner_text("#trialDirect")
    assert "f***@" in page.inner_text("#trialTeam")
    assert "friend@" not in page.inner_text("#trialTeam") and EMAIL not in page.inner_text("#trialTeam")
    state["trial"]["enabled"] = False
    page.locator("#trialFriends").wait_for(state="hidden", timeout=8000)
    assert ("GET", "/v1/admin/trial") not in calls


def test_original_invite(ui):
    page, _, calls = ui
    page.goto(HOME + "#invite=synthetic")
    page.locator("#emailInput").wait_for()
    assert ("POST", "/v1/auth/accept-invite") in calls
    assert not any("trial" in path for _, path in calls)


@pytest.mark.parametrize("case,notice", [("session", "已登录"), ("closed", "未开放"),
                                         ("expired", "已过期"), ("offline", "网络"), ("terminal", "暂无可用终端")])
def test_scan_states(ui, case, notice):
    page, state, calls = ui
    if case == "session":
        state["role"] = "member"
    if case == "closed":
        state["info"]["enabled"] = False
    if case == "expired":
        state["info"]["expires_at"] = "2001-01-01T00:00:00Z"
    state["offline"] = case == "offline"
    page.goto(URL)
    if case == "terminal":
        state["error"] = "NO_TERMINAL"
        page.fill("#trialEmail", EMAIL)
        page.click("#trialGo")
    page.locator("#trialMessage").filter(has_text=notice).wait_for()
    assert ("POST", "/v1/trial/verify") not in calls


@pytest.mark.parametrize("width", [1280, 360])
@pytest.mark.parametrize("blocked", ["名额已满", "已过期"])
def test_manage_unavailable_trial(ui, width, blocked):
    page, state, calls = ui
    page.set_viewport_size({"width": width, "height": 780})
    state["role"] = "admin"
    trial = state["trial"]
    trial.update(enabled=True, max_uses=5, used=2, expires_at="2039-01-01T00:00:00Z",
                 url=URL + "-old", allow_referrals=True,
                 referrals=[dict(ROW, email=EMAIL, inviter=None, source="site"), ROW])
    page.goto(HOME + "#members")
    page.click("#trialAdmin summary")
    page.get_by_text(URL + "-old", exact=True).wait_for()
    if blocked == "名额已满":
        trial["max_uses"] = 2
    else:
        trial["expires_at"] = "2020-01-01T00:00:00Z"
    trial["url"] = ""
    unavailable = trial.copy()
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    stats = page.locator("#trialStats")
    stats.filter(has_text=blocked).wait_for()
    assert "已登记 2" in stats.inner_text()
    assert "验证邮箱后由管理员开通试用。" in page.inner_text("#trialAdmin")
    records = page.inner_text("#trialRecords")
    assert all(label in records for label in ("本站扫码", "成员转邀", EMAIL, ROW["email"]))
    assert not page.locator("#trialPublic > *").count()
    assert not page.is_visible("#trialRotate")
    assert page.is_visible("#trialOff") and page.is_visible("#trialSave")
    assert page.locator("#trialAdmin").evaluate("e => e.scrollWidth <= e.clientWidth")
    if blocked == "名额已满":
        page.fill("#trialMax", "8")
    else:
        page.fill("#trialUntil", "2040-05-01T12:30")
    page.click("#trialSave")
    page.get_by_text(URL, exact=True).wait_for()
    assert trial["max_uses"] > trial["used"] and trial["expires_at"].startswith(("2039", "2040"))
    assert trial["allow_referrals"] and page.is_visible("#trialRotate")
    canvas = page.locator("#trialPublic canvas")
    canvas.evaluate("e => e.scrollIntoView({block: 'center'})")
    decode(canvas.screenshot(), URL)

    # Direct entry into the same unavailable state must also permit disabling.
    trial.update(unavailable)
    page.reload()
    if not page.locator("#trialAdmin").evaluate("e => e.open"):
        page.click("#trialAdmin summary")
    stats.filter(has_text=blocked).wait_for()
    page.click("#trialOff")
    page.locator("#askYes", has_text="暂停").click()
    stats.filter(has_text="已暂停").wait_for()
    assert trial == dict(unavailable, enabled=False)
    assert calls.count(("PUT", "/v1/admin/trial")) == 2


@pytest.mark.parametrize("mode", ["offline", "foreign", "directed", "missing", "incomplete",
                                  "full_foreign", "full_missing_url", "expired_missing_limit"])
def test_invalid_admin_link(ui, mode):
    page, state, calls = ui
    state.update(role="admin", offline=mode == "offline")
    url = URL.replace("demo.invalid", "external.invalid") if mode == "foreign" else HOME + "#invite=synthetic"
    trial = state["trial"]
    trial.update(enabled=True, url=url, max_uses=20, expires_at="2039-01-01T00:00:00Z")
    if mode == "missing":
        trial["url"] = ""
    if mode == "incomplete":
        trial.pop("used")
    if mode == "full_foreign":
        trial.update(used=20, url=URL.replace("demo.invalid", "external.invalid"))
    if mode == "full_missing_url":
        trial.update(used=20)
        trial.pop("url")
    if mode == "expired_missing_limit":
        trial.update(url="", expires_at="2020-01-01T00:00:00Z")
        trial.pop("max_uses")
    page.goto(HOME + "#members")
    page.click("#trialAdmin summary")
    page.locator("#trialStats").filter(has_text="状态未知").wait_for()
    assert not page.is_visible("#trialSave")
    assert not page.is_visible("#trialPublic canvas")
    assert ("PUT", "/v1/admin/trial") not in calls


def test_normal_email(ui):
    page, _, calls = ui
    page.goto(HOME)
    page.fill("#emailInput", EMAIL)
    page.click("#emailGo")
    page.locator("#codeInput").wait_for()
    assert ("POST", "/v1/auth/code") in calls
    assert not any("trial" in path for _, path in calls)
