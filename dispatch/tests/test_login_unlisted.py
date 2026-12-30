"""Sign-in says who is not a member and when a mail was not sent: the endpoint, and both pages in Chrome.
Mail stays in memory. LOGIN_SHOTS=<dir> also writes pictures."""
import os
import re
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from server import app as appmod, mailer
from test_case_48_project_display_name import ADMIN as KEY, runtime  # noqa: F401

MEMBER, STRANGER = "lin@example.com", "stranger@example.com"
HOST = "agents.roan.example.com"
BASE = "https://" + HOST
URL = "/v1/auth/code"
SHOTS = os.environ.get("LOGIN_SHOTS")
DENIED = {"zh": "该邮箱未获授权，请联系管理员邀请。"}
FAILED = "邮件发送失败，请点重新发送或联系管理员。"


@pytest.fixture
def site(runtime, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", HOST)
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "main")
    monkeypatch.setattr(appmod, "_unlisted_tries", appmod.relay_identity.Limiter(appmod.UNLISTED_WINDOW))
    t = SimpleNamespace(sent=[], fail=False, gate=None)

    def send(to, *parts):
        if t.gate:
            assert t.gate.wait(15)
        if t.fail:
            raise mailer.MailError("MAIL_REJECTED", "test")
        t.sent.append((to, re.search(r"\b\d{6}\b", parts[0]).group()))

    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", send)
    with TestClient(appmod.app, base_url=BASE, follow_redirects=False) as c:
        t.c = c
        add(t, MEMBER)
        yield t
        if t.gate:
            t.gate.set()


def add(t, email):
    r = t.c.post("/v1/members", headers=KEY, json=dict(email=email, role="member", invite=False))
    assert r.status_code == 201, r.text


def ask(t, email, status=200):
    r = t.c.post(URL, json={"email": email})
    assert r.status_code == status, r.text
    return r.json()


def rows():
    return appmod.db.one("SELECT COUNT(*) n FROM login_codes")["n"]


def later(seconds=61):
    appmod.db.run("UPDATE login_codes SET created_at=?", appmod.now(-seconds))


def test_never_invited(site):
    first = ask(site, STRANGER, 403)
    assert (first["error_code"], first["error_msg"]) == ("EMAIL_NOT_AUTHORIZED", DENIED["zh"])
    assert ask(site, STRANGER, 403) == first   # again within the minute: the same
    assert not site.sent and not rows()


def test_removed(site):
    ask(site, MEMBER)
    assert site.c.delete("/v1/members/" + MEMBER, headers=KEY).status_code == 200
    n = rows()
    assert ask(site, MEMBER, 403)["error_code"] == "EMAIL_NOT_AUTHORIZED"   # not TOO_SOON
    assert len(site.sent) == 1 and rows() == n


@pytest.mark.parametrize("written", [MEMBER, "  Lin@Example.COM "])
def test_member(site, written):
    r = ask(site, written)
    assert r["message"] == "验证码已发送，请查收邮件。" and "mail_ref" not in r
    [(to, code)] = site.sent
    assert to == MEMBER
    assert site.c.post("/v1/auth/verify", json=dict(email=written, code=code)).status_code == 200


def test_member_within_a_minute(site):
    ask(site, MEMBER)
    assert ask(site, MEMBER, 429)["error_code"] == "TOO_SOON"
    later()
    ask(site, MEMBER)
    assert len(site.sent) == 2


def test_mail_failed(site):
    site.fail = True
    r = ask(site, MEMBER, 503)
    assert (r["error_code"], r["error_msg"]) == ("MAIL_SEND_FAILED", FAILED)
    assert ask(site, MEMBER, 429)["error_code"] == "TOO_SOON"   # the rules for codes are unchanged


@pytest.mark.parametrize("fail, state", [(False, "sent"), (True, "failed")])
def test_slow_mail(site, fail, state):
    site.gate, site.fail = threading.Event(), fail
    t = time.monotonic()
    ref = ask(site, MEMBER)["mail_ref"]
    assert time.monotonic() - t < 3.5   # 2.5 s by design, and a busy machine
    site.gate.set()
    r = site.c.get(f"{URL}/{ref}").json()
    assert r["state"] == state and r.get("error_msg") == (FAILED if fail else None)
    assert site.c.get(URL + "/unknown").status_code == 404


def test_many_unlisted_addresses(site):
    for i in range(30):
        ask(site, f"guess{i}@example.com", 403)
    r = ask(site, "guess30@example.com", 429)
    assert r["error_code"] == "TOO_MANY_EMAILS" and r["error_msg"] == "尝试次数过多，请 10 分钟后重试。"
    ask(site, MEMBER)   # the same source, not affected
    assert not [x for x in site.sent if x[0] != MEMBER]


# ---- the pages

@pytest.fixture(scope="module")
def chrome():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        yield browser
        browser.close()


@pytest.fixture
def window(site, chrome):
    ctx = chrome.new_context(viewport=dict(width=1280, height=800), locale="zh-CN", device_scale_factor=2)
    errors = []

    def serve(route):
        q = route.request
        if not q.url.startswith(BASE + "/"):
            return route.abort()
        r = site.c.request(q.method, q.url, content=q.post_data_buffer,
                           headers={k: v for k, v in q.headers.items() if k in ("content-type", "x-ar-session", "x-ar-lang")})
        drop = ("content-length", "content-encoding", "content-security-policy")
        route.fulfill(status=r.status_code, body=r.content, headers={k: v for k, v in r.headers.items() if k not in drop})

    ctx.route("**/*", serve)
    page = ctx.new_page()
    page.set_default_timeout(15000)
    page.on("pageerror", lambda e: errors.append(str(e)))
    yield page
    ctx.close()
    assert not errors


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name + ".png"))


def text(page, id_, words):
    from playwright.sync_api import expect
    expect(page.locator(id_)).to_have_text(words, timeout=15000)


def submit(page, email):
    page.fill("#emailInput", email)
    page.click("#emailGo")


def resend(page):
    """Skip the minute."""
    later()
    page.evaluate("() => { const b = document.querySelector('#codeResend'); b.disabled = false; b.click(); }")


@pytest.mark.parametrize("path, width", [("/admin", 1280), ("/admin", 390), ("/", 1280), ("/", 390)])
def test_pages(site, window, path, width):
    page = window
    page.set_viewport_size(dict(width=width, height=844))
    page.goto(BASE + path)
    submit(page, STRANGER)
    text(page, "#emailErr", DENIED["zh"])
    assert page.is_visible("#emailErr") and page.is_visible("#emailInput") and not page.is_visible("#codeForm")
    shot(page, f"denied-{'admin' if path == '/admin' else 'home'}-{width}")
    submit(page, STRANGER)
    text(page, "#emailErr", DENIED["zh"])
    submit(page, " Lin@Example.com ")
    text(page, "#codeSent", f"验证码已发送至 {MEMBER}，请查收邮件。")
    text(page, "#codeErr", "")
    assert page.is_visible("#codeInput")
    shot(page, f"code-{'admin' if path == '/admin' else 'home'}-{width}")
    resend(page)
    text(page, "#codeSent", f"验证码已重新发送至 {MEMBER}。")
    site.fail = True
    resend(page)
    text(page, "#codeErr", FAILED)
    text(page, "#codeSent", "")
    assert page.is_visible("#codeInput")
    # the mail service is slow and then fails: the page finds out by itself
    site.gate = threading.Event()
    threading.Timer(4, site.gate.set).start()
    resend(page)
    text(page, "#codeSent", f"验证码已重新发送至 {MEMBER}。")
    text(page, "#codeErr", FAILED)
    # removed meanwhile: back to the address
    site.c.delete("/v1/members/" + MEMBER, headers=KEY)
    resend(page)
    text(page, "#emailErr", DENIED["zh"])
    assert page.is_visible("#emailInput") and not page.is_visible("#codeForm")


def test_languages(site, window):
    """The simple sign-in page changes language in place: the sentence on it is said again, the step stays."""
    page = window
    page.goto(BASE + "/admin")
    seen = set()
    submit(page, STRANGER)
    text(page, "#emailErr", DENIED["zh"])
    for lang in ("en", "ko", "es"):
        page.evaluate("lang => $t.set(lang)", lang)
        page.wait_for_function("old => document.querySelector('#emailErr').textContent !== old",
                               arg=DENIED["zh"] if not seen else last)
        last = page.inner_text("#emailErr")
        assert last not in seen and not re.search("[一-鿿—]", last)
        seen.add(last)
    submit(page, MEMBER)
    page.wait_for_selector("#codeInput")
    for lang, words in (("es", None), ("ko", None), ("en", None), ("zh", f"验证码已发送至 {MEMBER}，请查收邮件。")):
        page.evaluate("lang => $t.set(lang)", lang)
        if words:
            text(page, "#codeSent", words)
        else:
            got = page.inner_text("#codeSent")
            assert MEMBER in got and not re.search("[一-鿿—]", got), got
    assert page.is_visible("#codeInput")


@pytest.mark.parametrize("path", ["/en", "/ko", "/es"])
def test_home_languages(site, window, path):
    page = window
    page.goto(BASE + path)
    submit(page, STRANGER)
    page.wait_for_selector("#emailErr:not(:empty)")
    denied = page.inner_text("#emailErr")
    submit(page, MEMBER)
    page.wait_for_selector("#codeInput")
    sent = page.inner_text("#codeSent")
    assert MEMBER in sent and not re.search("[一-鿿—]", denied + sent)
