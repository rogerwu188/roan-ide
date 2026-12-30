"""an earlier change. Several invite links for one email all work; UI shows in-page notices instead of confirm()/alert()."""
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

import pytest

from test_case_48_project_display_name import ADMIN, runtime  # noqa: F401
from pool_helpers import join_public_worker
from page_source import chinese


@pytest.fixture(autouse=True)
def public_worker(runtime):
    """Inviting needs a machine in the public pool: a real synthetic one, this module only."""
    join_public_worker(runtime[1], ADMIN)


EMAIL = "twice@example.org"
ACCEPT = "/v1/auth/accept-invite"
HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))


def invite(c, email=EMAIL):
    r = c.post("/v1/invitations", headers=ADMIN, json=dict(email=email, invite=False))
    assert r.status_code == 201, r.text
    return r.json()["invite_url"].split("#invite=")[1]


def test_two_links_both_valid_until_one_is_used(runtime):
    s, c = runtime
    first, second = invite(c), invite(c)
    assert first != second
    assert len(s.db.all("SELECT * FROM invitations WHERE email=? AND project=?", EMAIL, s.project())) == 2
    r = c.post(ACCEPT, json={"token": second})
    assert r.status_code == 200 and r.json()["email"] == EMAIL
    assert not s.db.all("SELECT * FROM invitations WHERE email=? AND project=?", EMAIL, s.project())
    c.cookies.clear()
    assert c.post(ACCEPT, json={"token": first}).status_code == 400
    assert not s.db.one("SELECT 1 FROM invitations WHERE email=? AND project=?", EMAIL, s.project())


def test_each_link_accepts_its_own(runtime):
    s, c = runtime
    first, second = invite(c), invite(c)
    c.cookies.clear()
    assert c.post(ACCEPT, json={"token": first}).status_code == 200
    c.cookies.clear()
    assert c.post(ACCEPT, json={"token": second}).status_code == 400


def test_expired_token_rejected(runtime):
    s, c = runtime
    token = invite(c)
    s.db.run("UPDATE invitations SET expires_at=? WHERE email=?", s.now(-1), EMAIL)
    r = c.post(ACCEPT, json={"token": token})
    assert r.status_code == 400 and r.json()["error_code"] == "INVALID_INVITE"
    assert not s.db.one("SELECT 1 FROM members WHERE email=?", EMAIL)
    # one link expiring does not touch another link with its own 72 hours
    fresh = invite(c)
    assert c.post(ACCEPT, json={"token": fresh}).status_code == 200


def test_already_member(runtime):
    s, c = runtime
    token = invite(c)
    s.db.run("INSERT INTO members(project,email,name,role,created_at,created_by) VALUES(?,?,?,?,?,?)",
             s.project(), EMAIL, None, "member", s.now(), "admin")
    r = c.post(ACCEPT, json={"token": token})
    assert r.status_code == 409 and r.json()["error_code"] == "ALREADY_MEMBER"


def test_remove_member_drops_invitations(runtime):
    s, c = runtime
    invite(c)
    assert s.db.one("SELECT COUNT(*) n FROM invitations WHERE email=?", EMAIL)["n"] == 1
    s.db.run("INSERT INTO members(project,email,name,role,created_at,created_by) VALUES(?,?,?,?,?,?)",
             s.project(), EMAIL, None, "member", s.now(), "admin")
    assert c.delete(f"/v1/members/{EMAIL}", headers=ADMIN).status_code == 200
    assert not s.db.one("SELECT 1 FROM invitations WHERE email=?", EMAIL)


def test_migration_removes_unique_and_keeps_rows(runtime, tmp_path):
    s, _ = runtime
    path = str(tmp_path / "old-invites.db")
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE invitations(
      token_hash TEXT PRIMARY KEY, project TEXT, email TEXT, name TEXT, grants TEXT,
      created_by TEXT, expires_at TEXT, UNIQUE(project,email))""")
    old.execute("INSERT INTO invitations VALUES('h1','default','keep@example.org',NULL,'[]','a','2999-01-01T00:00:00Z')")
    old.commit()
    old.close()
    db = s.DB(path)
    try:
        idx = db.all("PRAGMA index_list(invitations)")
        assert not any(r["origin"] == "u" for r in idx)
        assert db.one("SELECT email FROM invitations WHERE token_hash='h1'")["email"] == "keep@example.org"
        db.run("INSERT INTO invitations(token_hash,project,email,expires_at) VALUES('h2','default','keep@example.org',?)", s.now(3600))
        assert db.one("SELECT COUNT(*) n FROM invitations WHERE email='keep@example.org'")["n"] == 2
    finally:
        db.conn.close()


def test_page_messages_and_no_dialogs():
    assert "重新邀请将使旧链接失效" not in HTML
    assert "72 小时有效" in HTML and "原链接在有效期内仍可用" in HTML
    boot = HTML[HTML.index('location.hash.startsWith("#invite=")'):HTML.index("})();", HTML.index('location.hash.startsWith("#invite=")'))]
    assert "confirm(" not in boot and "alert(" not in boot
    assert "账号已注册，请使用邮箱登录。" in boot
    assert "邀请链接已过期，请联系管理员重新邀请。" in boot
    assert 'id="loginNotice"' in HTML and "ALREADY_MEMBER" in boot
