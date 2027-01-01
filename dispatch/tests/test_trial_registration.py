"""In-process HTTP with disposable SQLite, synthetic identities and an in-memory mail sink only."""
from concurrent.futures import ThreadPoolExecutor
import re
import secrets
import sqlite3
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from server import app as s


ADMIN = "/v1/admin/trial"
ME = "/v1/me/trial"
INFO = "/v1/trial/info"
CODE = "/v1/trial/code"
VERIFY = "/v1/trial/verify"
SITE = "primary.example.test"
ADMIN_EMAIL = "admin@example.test"
MEMBER = "member@example.test"
NEW = "applicant@example.test"


def membership(email, role="member"):
    s.db.run("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,?)", s.project(), email, role, s.now())
    return s.member_instance(email)


def session(email):
    value = secrets.token_urlsafe(32)
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(value), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + value, "X-AR-Session": "1"}


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "main-test")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", SITE + ",alias.example.test")
    db = s.DB(str(tmp_path / "trial.db"))
    monkeypatch.setattr(s, "db", db)
    mailbox, notices = {}, []

    def capture(to, kind, parts):
        if kind in ("trial waiting", "trial approved"):
            notices.append((to, kind, parts))
            return
        assert kind in ("trial code", "login code")
        mailbox[to] = re.search(r"\b\d{6}\b", parts[1]).group()

    monkeypatch.setattr(s.mailer, "configured", lambda: True)
    monkeypatch.setattr(s.mailer, "send", lambda *a, **kw: pytest.fail("mail must stay in memory"))
    monkeypatch.setattr(s, "mail_later", capture)
    # No lifespan, workers, external services, or actual account sign-in.
    client = TestClient(s.app, base_url="https://untrusted.example.test")
    db.run("INSERT INTO workers(id,host,status) VALUES('w','station','offline')")
    membership(ADMIN_EMAIL, "admin")
    membership(MEMBER)
    try:
        yield SimpleNamespace(c=client, db=db, mail=mailbox, notices=notices, admin=session(ADMIN_EMAIL), member=session(MEMBER))
    finally:
        client.close()
        db.conn.close()


def settings(**changes):
    return dict(enabled=True, max_uses=10, expires_at=s.now(3600), allow_referrals=True) | changes


def ref_of(response):
    assert response.status_code == 200
    url = urlsplit(response.json()["url"])
    assert (url.scheme, url.netloc, url.path, url.query) == ("https", s.trial_host(), "/admin", "")
    assert url.fragment.startswith("trial=") and "@" not in url.fragment and "&" not in url.fragment
    return url.fragment.split("=", 1)[1]


def enable(t, **changes):
    return ref_of(t.c.put(ADMIN, headers=t.admin, json=settings(**changes)))


def overview(t):
    return t.c.get(ADMIN, headers=t.admin).json()


def issue(t, ref, email=NEW):
    response = t.c.post(CODE, json={"ref": ref, "email": email})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "resend_after": s.CODE_GAP, "expires_in": s.CODE_TTL}
    return dict(email=email, ref=ref, code=t.mail[email.strip().lower()])


def age(email=NEW):
    s.db.run("UPDATE trial_codes SET created_at=? WHERE email=?", s.now(-70), email)


def verify(t, body, status="pending"):
    response = t.c.post(VERIFY, json=body)
    assert response.status_code == 200 and response.json() == {"ok": True, "status": status}
    assert ("set-cookie" in response.headers) == (status == "existing")
    t.c.cookies.clear()


def test_upgrade_legacy_database_twice_and_keep_data(tmp_path, monkeypatch):
    path = str(tmp_path / "before.db")
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE members(project TEXT,email TEXT,name TEXT,role TEXT,
                          created_at TEXT,created_by TEXT,last_login_at TEXT,PRIMARY KEY(project,email));
                          CREATE TABLE invitations(token_hash TEXT PRIMARY KEY,project TEXT,email TEXT,
                          name TEXT,grants TEXT,created_by TEXT,expires_at TEXT,UNIQUE(project,email));""")
    conn.execute("INSERT INTO members(project,email,role) VALUES(?,?,'member')", (s.project(), MEMBER))
    conn.execute("INSERT INTO invitations(project,email,grants,expires_at) VALUES(?,?,?,?)",
                 (s.project(), NEW, '["default"]', s.now(3600)))
    conn.commit()
    conn.close()
    first = s.DB(path)
    monkeypatch.setattr(s, "db", first)
    identity = s.member_instance(MEMBER)
    assert identity and not s.trial_campaign()
    first.run("""INSERT INTO trial_campaigns(project,host,enabled,max_uses,expires_at,allow_referrals)
                 VALUES(?,?,1,3,?,0)""", s.project(), s.trial_host(), s.now(600))
    first.conn.close()
    second = s.DB(path)
    monkeypatch.setattr(s, "db", second)
    try:
        assert s.member_instance(MEMBER) == identity
        assert second.one("SELECT grants FROM invitations WHERE email=?", NEW)["grants"] == '["default"]'
        assert s.trial_campaign()["max_uses"] == 3
        assert second.one("PRAGMA integrity_check")["integrity_check"] == "ok"
    finally:
        second.conn.close()


def test_opt_in_auth_site_and_no_effect_on_scan(site):
    t = site
    assert overview(t) == dict(enabled=False, url="", expires_at=None, max_uses=0, used=0,
                               allow_referrals=False, referrals=[])
    assert t.c.get(ME, headers=t.member).json() == dict(enabled=False, url="", referrals=[])
    for method, path in [("GET", ADMIN), ("PUT", ADMIN), ("POST", ADMIN + "/rotate")]:
        for headers, expected in [({}, 401), (t.member, 403)]:
            assert t.c.request(method, path, headers=headers, json=settings()).status_code == expected
    assert t.c.put(ADMIN, headers={"Cookie": t.admin["Cookie"]}, json=settings()).status_code == 403
    assert t.c.get(ME).status_code == 401
    assert t.c.post(ADMIN + "/rotate", headers=t.admin).status_code == 409
    assert not s.trial_campaign()
    ref = enable(t, allow_referrals=False)
    assert ref == ref_of(t.c.get(ADMIN, headers=t.admin))
    assert t.c.get(ME, headers=t.member).json()["url"] == ""
    for _ in range(2):
        result = t.c.get(INFO, params={"ref": ref, "project": "other"},
                         headers={"X-Forwarded-Host": "other.example.test"})
        assert result.json() == dict(enabled=True, site=SITE, expires_at=overview(t)["expires_at"])
        assert result.headers["cache-control"] == "no-store"
    assert not t.db.one("SELECT 1 FROM trial_codes") and not overview(t)["referrals"] and not t.mail
    assert not t.c.get(INFO, params={"ref": "unknown"}).json()["enabled"]
    assert t.c.post(CODE, json=dict(email=NEW, ref="unknown")).status_code == 409
    assert t.c.post("/v1/auth/accept-invite", json={"token": ref}).status_code == 400


@pytest.mark.parametrize("change", [
    {"max_uses": limit} for limit in (None, 0, -1, True, 1.5, "2", 2**63)
] + [{"expires_at": expiry} for expiry in (None, "", "2999-01-01", "2999-02-30T00:00:00Z",
                                           "2999-01-01T00:00:00", "2000-01-01T00:00:00Z")]
    + [{"enabled": 1}, {"allow_referrals": "true"}])
def test_invalid_settings_fail_closed(site, change):
    response = site.c.put(ADMIN, headers=site.admin, json=settings(**change))
    assert response.status_code in (400, 422) and response.json()["error_msg"]
    assert not s.trial_campaign()


def test_pending_has_no_authority_first_parent_is_permanent_and_list_is_direct(site):
    t = site
    root = enable(t)
    personal = ref_of(t.c.get(ME, headers=t.member))
    assert personal != root and personal == ref_of(t.c.get(ME, headers=t.member))
    verify(t, issue(t, personal, "  " + NEW.upper() + "  "))
    assert not s.member_instance(NEW)
    for table in ("sessions_web", "member_projects", "members"):
        assert not t.db.one(f"SELECT 1 FROM {table} WHERE email=?", NEW)
    assert t.c.get("/v1/projects").status_code == 401
    assert t.c.get(ME).status_code == 401
    age()
    verify(t, issue(t, root))
    assert overview(t)["used"] == 1
    first = overview(t)["referrals"][0]
    assert first == dict(email=NEW, inviter=MEMBER, source="personal", created_at=first["created_at"])
    assert t.c.post("/v1/members", headers=t.admin, json=dict(email=NEW, role="member", invite=False)).status_code == 201
    assert t.db.one("SELECT member_id FROM trial_registrations")["member_id"] == s.member_instance(NEW)
    child = session(NEW)
    downstream = ref_of(t.c.get(ME, headers=child))
    verify(t, issue(t, downstream, "second@example.test"))
    verify(t, issue(t, root, "third@example.test"))
    direct = t.c.get(ME, headers=t.member).json()["referrals"]
    assert len(direct) == 1 and direct[0]["email"] == s.mailer.mask(NEW)
    assert direct[0]["inviter"] == s.mailer.mask(MEMBER)
    assert len(t.c.get(ME, headers=child).json()["referrals"]) == 1
    assert t.c.get(ME, headers=t.admin).json()["referrals"] == []
    public = overview(t)["referrals"][0]
    assert public["source"] == "site" and public["inviter"] is None
    # A descendant cannot reparent a current ancestor. A self-invite cannot even log in.
    verify(t, issue(t, downstream, MEMBER), "existing")
    age(MEMBER)
    assert t.c.post(VERIFY, json=issue(t, personal, MEMBER)).json()["error_code"] == "SELF_INVITE"
    assert overview(t)["used"] == 3
    assert not t.db.one("SELECT 1 FROM trial_registrations WHERE email=?", MEMBER)


def test_first_binding_survives_delete_and_explicit_readmission(site):
    t = site
    root = enable(t)
    verify(t, issue(t, root))
    initial = secrets.token_hex(16)
    t.db.run("INSERT INTO members(project,email,role,instance_id) VALUES(?,?,'member',?)", s.project(), NEW, initial)
    assert t.db.one("SELECT member_id FROM trial_registrations")["member_id"] == initial
    assert t.c.delete("/v1/members/" + NEW, headers=t.admin).status_code == 200
    age()
    assert t.c.post(VERIFY, json=issue(t, root)).status_code == 403
    assert membership(NEW) != initial
    assert t.db.one("SELECT member_id FROM trial_registrations")["member_id"] == initial
    assert overview(t)["used"] == 1


def test_existing_and_directed_grants_are_untouched(site):
    t = site
    root = enable(t)
    s.set_member_projects(MEMBER, ["default"], ADMIN_EMAIL)
    before = s.member_instance(MEMBER)
    verify(t, issue(t, root, MEMBER), "existing")
    assert before == s.member_instance(MEMBER) and s.member_projects(MEMBER) == ["default"]
    assert t.db.one("SELECT role FROM members WHERE email=?", MEMBER)["role"] == "member"
    body = issue(t, root)
    for grants in ([], ["default"]):
        invite = t.c.post("/v1/invitations", headers=t.admin,
                          json=dict(email=NEW, role="member", projects=grants, invite=False))
        assert invite.status_code == 201
    invites = t.db.all("SELECT * FROM invitations")
    assert len(invites) == 2
    verify(t, body, "invited")
    assert t.db.all("SELECT * FROM invitations") == invites
    assert not s.member_instance(NEW) and not overview(t)["used"]
    assert not t.db.one("SELECT 1 FROM trial_registrations")
    assert not t.c.get(INFO, params={"ref": urlsplit(invite.json()["invite_url"]).fragment.split("=")[1]}).json()["enabled"]


def test_deleted_instances_cannot_recover_or_inherit(site):
    t = site
    root = enable(t)
    personal = ref_of(t.c.get(ME, headers=t.member))
    verify(t, issue(t, personal))
    from_removed = issue(t, personal, "other@example.test")
    old_identity = s.member_instance(MEMBER)
    stale = issue(t, root, MEMBER)
    assert t.c.delete("/v1/members/" + MEMBER, headers=t.admin).status_code == 200
    assert t.c.post(VERIFY, json=from_removed).status_code == 409
    age(MEMBER)
    assert t.c.post(VERIFY, json=issue(t, root, MEMBER)).status_code == 403
    assert not s.member_instance(MEMBER) and overview(t)["used"] == 1
    assert membership(MEMBER) != old_identity
    assert t.c.post(VERIFY, json=stale).status_code == 400
    assert t.c.get(ME, headers=t.member).status_code == 401
    fresh = t.c.get(ME, headers=session(MEMBER))
    assert fresh.json()["referrals"] == [] and ref_of(fresh) != personal
    assert not t.c.get(INFO, params={"ref": personal}).json()["enabled"]
    assert overview(t)["referrals"][0]["inviter"] == "已移除成员"


def test_identity_changed_after_send_fails_closed(site):
    t = site
    root = enable(t)
    before_grant = issue(t, root)
    first = membership(NEW)
    assert t.c.post(VERIFY, json=before_grant).status_code == 400
    age()
    before_deletion = issue(t, root)
    t.db.run("DELETE FROM members WHERE email=?", NEW)
    assert membership(NEW) != first
    assert t.c.post(VERIFY, json=before_deletion).status_code == 400
    assert not t.db.one("SELECT 1 FROM sessions_web WHERE email=?", NEW)
    assert not overview(t)["used"]


def test_main_mirror_isolation_and_same_address(site, monkeypatch):
    t = site
    main = enable(t)
    personal = ref_of(t.c.get(ME, headers=t.member))
    main_body = issue(t, main)
    with monkeypatch.context() as mirror:
        # Both pieces of the deployment identity are authoritative, independently of request headers.
        mirror.setenv("AGENT_RUNTIME_PUBLIC_HOST", "mirror.example.test")
        assert not t.c.get(INFO, params={"ref": main}).json()["enabled"]
        mirror.setenv("AGENT_RUNTIME_PROJECT", "mirror-test")
        assert t.c.get(ADMIN, headers=t.admin).status_code == 401
        membership(ADMIN_EMAIL, "admin")
        membership(MEMBER)
        other = SimpleNamespace(c=t.c, db=t.db, mail=t.mail, admin=session(ADMIN_EMAIL), member=session(MEMBER))
        assert not overview(other)["enabled"]
        local = enable(other)
        assert local != main and ref_of(t.c.get(ME, headers=other.member)) != personal
        assert t.c.post(VERIFY, json=main_body).status_code == 409
        assert t.c.post(CODE, json=dict(ref=personal, email=NEW)).status_code == 409
        assert t.c.post(VERIFY, json=main_body | {"ref": local}).status_code == 400
        verify(other, issue(other, local))
        assert overview(other)["used"] == 1
        mirror.setenv("AGENT_RUNTIME_PUBLIC_HOST", SITE)
        assert not t.c.get(INFO, params={"ref": main}).json()["enabled"]
    assert overview(t)["used"] == 0 and not overview(t)["referrals"]
    assert not t.c.get(INFO, params={"ref": local}).json()["enabled"]
    verify(t, main_body)
    assert overview(t)["used"] == 1


@pytest.mark.parametrize("change", ["disable", "rotate", "deny_referrals", "expire", "pool", "private", "revoked"])
def test_in_flight_recheck(site, change):
    t = site
    root = enable(t)
    personal = ref_of(t.c.get(ME, headers=t.member))
    body = issue(t, personal)
    if change == "disable":
        assert not t.c.put(ADMIN, headers=t.admin, json={"enabled": False}).json()["enabled"]
        assert not t.c.get(INFO, params={"ref": root}).json()["enabled"]
        assert enable(t) == root
    elif change == "rotate":
        assert ref_of(t.c.post(ADMIN + "/rotate", headers=t.admin)) != root
    elif change == "deny_referrals":
        assert enable(t, allow_referrals=False) == root
        assert t.c.get(ME, headers=t.member).json()["url"] == ""
        assert enable(t) == root
    elif change == "expire":
        t.db.run("UPDATE trial_campaigns SET expires_at=?", s.now(-1))
    elif change == "pool":
        t.db.run("DELETE FROM workers")
    elif change == "private":
        s.record_pool("station", "private", [], ADMIN_EMAIL)
    else:
        t.db.run("INSERT INTO worker_tokens(token_hash,worker_id,revoked_at) VALUES(?,?,?)",
                 s.token_hash(secrets.token_urlsafe()), "w", s.now())
    resumed = change in ("disable", "deny_referrals")
    assert t.c.get(INFO, params={"ref": personal}).json()["enabled"] is resumed
    assert t.c.post(CODE, json=dict(email="other@example.test", ref=personal)).status_code == (200 if resumed else 409)
    result = t.c.post(VERIFY, json=body)
    assert result.status_code == (400 if resumed else 409) and result.json()["error_msg"]
    assert not overview(t)["used"] and not s.member_instance(NEW)
    assert not t.db.one("SELECT 1 FROM trial_registrations")


def test_empty_pool_gate_and_unconfigured_mail(site, monkeypatch):
    t = site
    s.record_pool("station", "removed", [], ADMIN_EMAIL)
    assert t.c.put(ADMIN, headers=t.admin, json=settings()).json()["error_code"] == "POOL_EMPTY"
    assert not s.trial_campaign()
    s.record_pool("station", "public", [], ADMIN_EMAIL)
    root = enable(t)
    monkeypatch.setattr(s.mailer, "configured", lambda: False)
    assert t.c.post(CODE, json=dict(email=NEW, ref=root)).status_code == 503
    assert not t.mail and not t.db.one("SELECT 1 FROM trial_codes")
    s.record_pool("station", "removed", [], ADMIN_EMAIL)
    assert t.c.post(ADMIN + "/rotate", headers=t.admin).json()["error_code"] == "POOL_EMPTY"
    assert not t.c.put(ADMIN, headers=t.admin, json={"enabled": False}).json()["enabled"]


def test_short_window_clamps_lifetime_and_expired_proof_cannot_revive(site):
    t = site
    ref = enable(t, expires_at=s.now(90))
    data = dict(ref=ref, email=NEW)
    response = t.c.post(CODE, json=data)
    assert 0 < response.json()["expires_in"] <= 90
    assert t.db.one("SELECT expires_at FROM trial_codes")["expires_at"] == overview(t)["expires_at"]
    t.db.run("UPDATE trial_campaigns SET expires_at=?", s.now(-1))
    enable(t)
    assert t.c.post(VERIFY, json=data | {"code": t.mail[NEW]}).status_code == 400
    assert overview(t)["used"] == 0


def test_a_new_address_applies_where_trials_are_open(site):
    """The application is not the sign-in: only the latter says that an address is not a member's."""
    t = site
    ref = enable(t)
    assert t.c.post("/v1/auth/code", json={"email": NEW}).json()["error_code"] == "EMAIL_NOT_AUTHORIZED"
    assert not t.mail
    verify(t, issue(t, ref))   # the same address, by the trial link: an application, as before
    assert overview(t)["used"] == 1 and not t.db.one("SELECT 1 FROM members WHERE email=?", NEW)


def test_otp_purpose_binding_attempts_expiry_and_reaping(site):
    t = site
    root = enable(t)
    personal = ref_of(t.c.get(ME, headers=t.member))
    # Login and trial neither accept nor invalidate each other's proofs or rate counters.
    assert t.c.post("/v1/auth/code", json={"email": MEMBER}).status_code == 200
    login_body = dict(email=MEMBER, code=t.mail[MEMBER])
    assert t.c.post(VERIFY, json=login_body | {"ref": root}).status_code == 400
    trial_body = issue(t, root)
    assert t.c.post("/v1/auth/verify", json=trial_body).status_code == 400
    assert t.c.post(VERIFY, json=trial_body | {"ref": personal}).status_code == 400
    assert t.c.post(VERIFY, json=trial_body | {"email": MEMBER}).status_code == 400
    verify(t, trial_body)
    assert t.c.post(VERIFY, json=trial_body).status_code == 400
    member_body = issue(t, root, MEMBER)
    assert t.db.one("SELECT attempts,used_at FROM login_codes WHERE email=?", MEMBER) == dict(attempts=0, used_at=None)
    for _ in range(s.CODE_TRIES):
        wrong = t.c.post(VERIFY, json=member_body | {"code": "invalid"})
        assert wrong.status_code == 400 and wrong.json()["error_code"] == "BAD_CODE"
    assert t.c.post(VERIFY, json=member_body).status_code == 400
    assert t.db.one("SELECT attempts FROM trial_codes WHERE email=?", MEMBER)["attempts"] == s.CODE_TRIES
    age(MEMBER)
    member_body = issue(t, personal, MEMBER)
    t.db.run("UPDATE trial_codes SET expires_at=?", s.now(-1))
    assert t.c.post(VERIFY, json=member_body).status_code == 400
    t.db.run("UPDATE trial_codes SET created_at=?", s.now(-90000))
    s.reap_login()
    assert not t.db.one("SELECT 1 FROM trial_codes") and overview(t)["used"] == 1
    assert t.db.one("SELECT 1 FROM login_codes")


def test_limits_are_shared_across_links_and_survive_rotation(site):
    t = site
    root = enable(t)
    personal = ref_of(t.c.get(ME, headers=t.member))
    body = issue(t, root)
    assert t.c.post(CODE, json=dict(email=NEW.upper(), ref=personal)).status_code == 429
    later = ref_of(t.c.post(ADMIN + "/rotate", headers=t.admin))
    assert t.c.post(CODE, json=dict(email=NEW, ref=later)).status_code == 429
    for _ in range(s.CODE_HOURLY - 1):
        age()
        issue(t, later)
    age()
    assert t.c.post(CODE, json=dict(email=NEW, ref=later)).json()["error_code"] == "TOO_MANY"
    assert t.c.post(VERIFY, json=body).status_code == 409
    assert t.db.one("SELECT COUNT(*) n FROM trial_codes WHERE used_at IS NULL")["n"] == 1
    invalid = t.c.post(VERIFY, json=body | {"code": [body["code"]]})
    assert invalid.status_code == 422 and invalid.json().keys() == {"error_code", "error_msg"}


def test_registration_failure_rolls_back_otp_quota_and_parent(site):
    t = site
    root = enable(t)
    body = issue(t, root)
    t.db.run("""CREATE TRIGGER reject_trial BEFORE INSERT ON trial_registrations
                BEGIN SELECT RAISE(ABORT, 'simulated storage failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        t.c.post(VERIFY, json=body)
    assert not overview(t)["used"] and not overview(t)["referrals"]
    assert t.db.one("SELECT used_at FROM trial_codes")["used_at"] is None
    t.db.run("DROP TRIGGER reject_trial")
    verify(t, body)
    assert overview(t)["used"] == 1


def race(path, bodies):
    barrier = Barrier(len(bodies))

    def post(body):
        client = TestClient(s.app)
        try:
            barrier.wait(timeout=10)
            return client.post(path, json=body).status_code
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
        return sorted(pool.map(post, bodies))


def test_racing_sends_and_duplicate_proofs(site):
    t = site
    root = enable(t)
    data = dict(email=NEW, ref=root)
    assert race(CODE, [data] * 4) == [200, 429, 429, 429]
    assert race(VERIFY, [data | {"code": t.mail[NEW]}] * 4) == [200, 400, 400, 400]
    assert overview(t)["used"] == len(overview(t)["referrals"]) == 1


def test_racing_for_last_place_and_rotation_never_reset_usage(site):
    t = site
    root = enable(t, max_uses=1)
    bodies = [issue(t, root, f"race{i}@example.test") for i in range(5)]
    assert race(VERIFY, bodies) == [200, 409, 409, 409, 409]
    assert not t.c.get(INFO, params={"ref": root}).json()["enabled"]
    assert t.c.post(CODE, json=dict(email=NEW, ref=root)).status_code == 409
    assert overview(t)["used"] == len(overview(t)["referrals"]) == 1
    assert t.db.one("SELECT COUNT(*) n FROM trial_codes WHERE used_at IS NOT NULL")["n"] == 1
    unspent = t.db.one("SELECT email FROM trial_codes WHERE used_at IS NULL")["email"]
    assert enable(t, max_uses=2) == root
    assert t.c.post(VERIFY, json=dict(email=unspent, code=t.mail[unspent], ref=root)).status_code == 400
    later = ref_of(t.c.post(ADMIN + "/rotate", headers=t.admin))
    assert overview(t)["used"] == 1
    verify(t, issue(t, later))
    assert t.c.put(ADMIN, headers=t.admin, json=settings(max_uses=1)).status_code == 400
    assert overview(t)["used"] == len(overview(t)["referrals"]) == 2
