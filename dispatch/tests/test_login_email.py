"""AR-LOGIN-EMAIL: /admin sign-in by whitelisted email + 6-digit code, members and roles. Local fake SES only."""
import contextlib
import io
import re
import time

from fastapi.testclient import TestClient

from fake_ses import FakeSES
from pool_helpers import join_public_worker
from server import app as appmod
from test_case_48_project_display_name import ADMIN as KEY, runtime  # noqa: F401

ACCESS, SECRET = "AKSESTEST0000000001", "ses/SECRET+never-print-1a2b3c4d5e"
W = {"X-AR-Session": "1"}
ADMIN, ADMIN2 = "first@example.org", "second@example.org"
OUT = io.StringIO()   # everything the server prints
ses = None              # the fake mail service, set by the test


def wait_mail(n: int) -> dict:
    for _ in range(100):
        if len(ses.sent) >= n:
            return ses.sent[n - 1]
        time.sleep(0.02)
    raise AssertionError(f"no mail #{n}")


def code_of(m: dict) -> str:
    return re.search(r"\b(\d{6})\b", m["subject"]).group(1)


def age_codes(email: str, seconds: int) -> None:
    appmod.db.run("UPDATE login_codes SET created_at=? WHERE email=?", appmod.now(-seconds), email)


def login(c, email: str) -> None:
    age_codes(email, 3700)
    n = len(ses.sent)
    assert c.post("/v1/auth/code", json={"email": email}).status_code == 200
    r = c.post("/v1/auth/verify", json={"email": email, "code": code_of(wait_mail(n + 1))})
    assert r.status_code == 200, r.text


def test_login_members_and_roles(runtime, tmp_path, monkeypatch):  # noqa: F811
    global ses
    ses = FakeSES(ACCESS, SECRET)
    try:
        check(tmp_path, monkeypatch)
    except BaseException:
        print(OUT.getvalue()[-3000:])
        raise
    finally:
        ses.close()


def check(tmp_path, monkeypatch):
    creds = tmp_path / "ses.env"
    creds.write_text(f"AWS_ACCESS_KEY_ID={ACCESS}\nAWS_SECRET_ACCESS_KEY={SECRET}\n")
    monkeypatch.setenv("AGENT_RUNTIME_SES_ENDPOINT", ses.endpoint)
    monkeypatch.setenv("AGENT_RUNTIME_SES_CREDS", str(tmp_path / "not-yet.env"))
    monkeypatch.setenv("AGENT_RUNTIME_INITIAL_ADMINS", f"{ADMIN},{ADMIN2}")
    with contextlib.redirect_stdout(OUT), TestClient(appmod.app) as c:
        # seed + no mail configured
        roles = {r["email"]: r["role"] for r in appmod.db.all("SELECT email, role FROM members")}
        assert roles == {ADMIN: "admin", ADMIN2: "admin"}, roles
        r = c.post("/v1/auth/code", json={"email": ADMIN})
        assert r.status_code == 503 and r.json()["error_code"] == "MAIL_NOT_CONFIGURED"
        monkeypatch.setenv("AGENT_RUNTIME_SES_CREDS", str(creds))
        assert c.get("/v1/tasks").status_code == 401 and c.get("/admin").status_code == 200
        res = ["configured admins seeded; no mail configured -> 503; /v1 without key or session -> 401"]

        # a member (any case, spaces around) gets a mail; anyone else is told at once
        a = c.post("/v1/auth/code", json={"email": f" {ADMIN.upper()} "})
        b = c.post("/v1/auth/code", json={"email": "stranger@example.com"})
        assert a.status_code == 200 and a.json()["message"] == "验证码已发送，请查收邮件。", a.text
        assert b.status_code == 403 and b.json()["error_code"] == "EMAIL_NOT_AUTHORIZED", b.text
        assert b.json()["error_msg"] == "该邮箱未获授权，请联系管理员邀请。"
        m = wait_mail(1)
        time.sleep(0.2)
        assert len(ses.sent) == 1 and m["to"] == [ADMIN] and m["from"] == "no-reply@roan.example.com"
        assert not appmod.db.one("SELECT 1 FROM login_codes WHERE email='stranger@example.com'")
        code = code_of(m)
        assert code in m["text"] and "10 分钟" in m["text"]
        assert c.post("/v1/auth/code", json={"email": "bad"}).status_code == 400
        res.append("a member gets a mail (from no-reply@roan.example.com, SigV4 accepted by the fake SES, code valid 10 min); "
                   "anyone else -> 403 EMAIL_NOT_AUTHORIZED, no mail, no code stored")

        # limits for a member: 1 a minute, 5 an hour; the answer to anyone else stays the same
        r = c.post("/v1/auth/code", json={"email": ADMIN})
        assert r.status_code == 429 and r.json()["error_code"] == "TOO_SOON"
        assert c.post("/v1/auth/code", json={"email": "stranger@example.com"}).json() == b.json()
        for _ in range(4):
            appmod.db.run("INSERT INTO login_codes(email, created_at, expires_at, used_at) VALUES(?,?,?,?)",
                          ADMIN, appmod.now(-61), appmod.now(), appmod.now())
        appmod.db.run("UPDATE login_codes SET created_at=? WHERE email=? AND used_at IS NULL", appmod.now(-61), ADMIN)
        r = c.post("/v1/auth/code", json={"email": ADMIN})
        assert r.status_code == 429 and r.json()["error_code"] == "TOO_MANY"
        res.append("per member: second code within a minute -> 429 TOO_SOON, sixth in an hour -> 429 TOO_MANY")

        # verify: wrong codes, 5 tries, expiry, one use
        wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
        for _ in range(5):
            assert c.post("/v1/auth/verify", json={"email": ADMIN, "code": wrong}).status_code == 400
        r = c.post("/v1/auth/verify", json={"email": ADMIN, "code": code})
        assert r.status_code == 400 and r.json()["error_code"] == "BAD_CODE"
        assert c.post("/v1/auth/verify", json={"email": "stranger@example.com", "code": "000000"}).status_code == 400
        age_codes(ADMIN, 3700)
        assert c.post("/v1/auth/code", json={"email": ADMIN}).status_code == 200
        code2 = code_of(wait_mail(2))
        appmod.db.run("UPDATE login_codes SET expires_at=? WHERE email=? AND used_at IS NULL", appmod.now(-1), ADMIN)
        assert c.post("/v1/auth/verify", json={"email": ADMIN, "code": code2}).status_code == 400
        age_codes(ADMIN, 3700)
        c.post("/v1/auth/code", json={"email": ADMIN})
        code3 = code_of(wait_mail(3))
        r = c.post("/v1/auth/verify", json={"email": ADMIN, "code": f" {code3[:3]} {code3[3:]} "},
                   headers={"X-Forwarded-Proto": "https"})
        assert r.status_code == 200 and r.json()["role"] == "admin", r.text
        sc = r.headers["set-cookie"]
        assert "ar_session=" in sc and "HttpOnly" in sc and "Secure" in sc and "SameSite=lax" in sc \
            and "Max-Age=2592000" in sc, sc
        assert c.post("/v1/auth/verify", json={"email": ADMIN, "code": code3}).status_code == 400  # one use
        res.append("verify: 5 wrong tries kill the code (then even the right one -> 400); expired -> 400; spaces "
                   "in the code ok; one use; cookie ar_session HttpOnly, Secure (https), SameSite=Lax, 30 days")

        # session: who am I, CSRF header on writes, orders are mine
        tok = re.search(r"ar_session=([^;]+)", sc).group(1)
        c.cookies.set("ar_session", tok)
        assert c.get("/v1/me").json() == {"email": ADMIN, "name": ADMIN.split("@")[0], "role": "admin", "via": "session",
                                          "role_label": "管理员", "ide_authorized": False, "ui_lang": None}
        r = c.post("/v1/tasks", json={"prompt": "from the page", "source": "api", "submitter": "someone else"})
        assert r.status_code == 403 and r.json()["error_code"] == "CSRF"
        t = c.post("/v1/tasks", json={"prompt": "from the page", "submitter": "someone else", "web_user": "x"},
                   headers=W).json()
        assert t["submitter"] == ADMIN.split("@")[0] and t["source"] == "admin" and t["client"] == "web", t
        assert c.get("/v1/facets").json()["me"] == ADMIN.split("@")[0]
        k = c.post("/v1/tasks", json={"prompt": "from a program", "submitter": "script-1", "web_user": "Maintainer"},
                   headers=KEY).json()
        assert k["submitter"] == "script-1"
        res.append("session: /v1/me = Maintainer 管理员; writes without X-AR-Session -> 403 CSRF; a web order's 下单人 is "
                   "the member (body's submitter ignored, web_user cannot be forged with the Key either)")

        # members: invite, roles, member limits
        join_public_worker(c, KEY)
        r = c.post("/v1/members", json={"email": "Colleague@Example.com", "role": "member",
                                        "projects": ["default"], "name": "小王<b>"}, headers=W)
        # a 称呼 sent by the admin is ignored (shown as the part before @ until the member sets one)
        assert r.status_code == 201 and r.json()["invited"] and r.json()["name"] == "colleague", r.text
        inv = wait_mail(4)
        assert inv["to"] == ["colleague@example.com"] and "/admin" in inv["text"] and ADMIN.split("@")[0] in inv["subject"]
        assert c.post("/v1/members", json={"email": "colleague@example.com"}, headers=W).status_code == 409
        mc = TestClient(appmod.app)
        login(mc, "colleague@example.com")
        assert mc.get("/v1/me").json()["role"] == "member"
        assert mc.post("/v1/me/profile", json={"name": "小王<b>"}, headers=W).json()["name"] == "小王b"   # their own
        assert mc.get("/v1/tasks").status_code == 200 and mc.get("/v1/workers").status_code == 200
        assert mc.post("/v1/tasks", json={"prompt": "member order"}, headers=W).json()["submitter"] == "小王b"
        for method, path, body in (("get", "/v1/members", None), ("post", "/v1/members", {"email": "x@y.z"}),
                                   ("post", "/v1/enroll", {}), ("patch", "/v1/machines/worker", {"note": "x"}),
                                   ("put", "/v1/settings/attachments", {"ttl_days": 3}),
                                   ("delete", f"/v1/members/{ADMIN}", None)):
            r = getattr(mc, method)(path, headers=W, **({"json": body} if body is not None else {}))
            assert r.status_code == 403 and r.json()["error_code"] == "ADMIN_ONLY", (path, r.status_code, r.text)
        res.append("members: admin adds colleague@example.com as 成员 (name stripped of <>), invite mail with the "
                   "/admin link; 成员 can view and send orders (as 小王b) but members / devices / enroll / settings -> "
                   "403 ADMIN_ONLY")

        # last admin, role change takes effect at once, removal ends sessions
        assert c.delete(f"/v1/members/{ADMIN2}", headers=W).status_code == 200
        r = c.patch(f"/v1/members/{ADMIN}", json={"role": "member"}, headers=W)
        assert r.status_code == 409 and r.json()["error_code"] == "LAST_ADMIN"
        assert c.delete(f"/v1/members/{ADMIN}", headers=W).status_code == 409
        assert c.patch("/v1/members/colleague@example.com", json={"role": "admin"}, headers=W).json()["role"] == "admin"
        assert mc.get("/v1/members").status_code == 200
        assert c.patch("/v1/members/colleague@example.com", json={"role": "member"}, headers=W).status_code == 200
        assert mc.get("/v1/members").status_code == 403
        assert c.delete("/v1/members/colleague@example.com", headers=W).status_code == 200
        assert mc.get("/v1/tasks").status_code == 401
        c.post("/v1/members", json={"email": ADMIN2, "role": "admin", "invite": False}, headers=W)
        res.append("the last admin cannot be removed or demoted (409 LAST_ADMIN); a role change applies on the next "
                   "request; removing a member ends their session at once (401)")

        # logout; the Key still does everything (programs, hidden /admin?key=1)
        assert c.post("/v1/auth/logout").status_code == 200
        c.cookies.clear()
        c.cookies.set("ar_session", tok)
        assert c.get("/v1/me").status_code == 401
        c.cookies.clear()
        assert c.get("/v1/me", headers=KEY).json()["via"] == "key"
        assert c.get("/v1/members", headers=KEY).status_code == 200
        assert c.post("/v1/enroll", headers=KEY, json={}).status_code == 201
        assert c.get("/v1/me", headers={"Authorization": "Bearer wrong"}).status_code == 401
        res.append("logout ends the session server-side (old cookie -> 401); the Key still works for programs and "
                   "management, a wrong Key -> 401")

        # mail failure: the page is told, the log has a code only
        ses.fail_next = 1
        age_codes(ADMIN, 3700)
        r = c.post("/v1/auth/code", json={"email": ADMIN})
        assert r.status_code == 503 and r.json()["error_code"] == "MAIL_SEND_FAILED"
        assert r.json()["error_msg"] == "邮件发送失败，请点重新发送或联系管理员。"
        assert "f***@example.org" in OUT.getvalue() and "failed (MAIL_REJECTED" in OUT.getvalue()
        res.append("SES failure: 503 MAIL_SEND_FAILED, the log says MAIL_REJECTED with a masked address")

    log = OUT.getvalue()
    dump = "\n".join(appmod.db.conn.iterdump())
    assert SECRET not in log and SECRET not in dump and tok not in dump
    for m in ses.sent:
        assert code_of(m) not in log if m["subject"][:6].isdigit() else True
    assert ADMIN not in log and ses.rejected == 0
    res.append(f"secrets: SES secret not in log or DB; session token stored only as a hash; no code and no full "
               f"address in the log; fake SES rejected 0 signatures ({len(ses.sent)} mails)")
    print("\n".join(res))
