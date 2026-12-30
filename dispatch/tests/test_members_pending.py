"""MEMBERS-PENDING. GET /v1/members also returns invitations not yet accepted (pending_invites), so /admin can
show 待接受 / 已邀请 after a reload. Read-only and token-free: never the link token or its hash."""
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_case_48_project_display_name import ADMIN, runtime  # noqa: F401
from pool_helpers import join_public_worker
from page_source import chinese


@pytest.fixture(autouse=True)
def public_worker(runtime):
    """Inviting needs a machine in the public pool: a real synthetic one, this module only."""
    join_public_worker(runtime[1], ADMIN)


EMAIL = "pending@example.org"
HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))


def invite(c, email=EMAIL):
    r = c.post("/v1/invitations", headers=ADMIN, json=dict(email=email, invite=False))
    assert r.status_code == 201, r.text
    return r.json()


def members(c):
    r = c.get("/v1/members", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_pending_invite_listed_without_token(runtime):
    s, c = runtime
    before = datetime.now(timezone.utc)
    sent = invite(c)
    token = sent["invite_url"].split("#invite=")[1]
    body = members(c)
    assert EMAIL not in [m["email"] for m in body["members"]]
    assert body["pending_invites"] == [{"email": EMAIL, "status": "pending",
                                        "invited_at": body["pending_invites"][0]["invited_at"],
                                        "expires_at": sent["expires_at"]}]
    invited_at = ts(body["pending_invites"][0]["invited_at"])
    assert before - timedelta(seconds=1) <= invited_at <= datetime.now(timezone.utc)
    row = s.db.one("SELECT token_hash, created_at FROM invitations WHERE email=?", EMAIL)
    assert row["created_at"] == body["pending_invites"][0]["invited_at"]
    raw = c.get("/v1/members", headers=ADMIN).text
    assert token not in raw and row["token_hash"] not in raw and "invite_url" not in raw and "token" not in raw


def test_pending_needs_admin(runtime):
    _, c = runtime
    invite(c)
    r = c.get("/v1/members")
    assert r.status_code in (401, 403) and EMAIL not in r.text


def test_several_links_one_row_newest(runtime):
    s, c = runtime
    invite(c)
    s.db.run("UPDATE invitations SET created_at=?, expires_at=? WHERE email=?", s.now(-3600), s.now(68 * 3600), EMAIL)
    second = invite(c)
    rows = [p for p in members(c)["pending_invites"] if p["email"] == EMAIL]
    assert len(rows) == 1 and rows[0]["expires_at"] == second["expires_at"]
    assert ts(rows[0]["invited_at"]) > ts(s.now(-60))


def test_accepted_expired_removed_not_listed(runtime):
    s, c = runtime
    token = invite(c)["invite_url"].split("#invite=")[1]
    invite(c, "late@example.org")
    s.db.run("UPDATE invitations SET expires_at=? WHERE email=?", s.now(-1), "late@example.org")
    assert [p["email"] for p in members(c)["pending_invites"]] == [EMAIL]
    assert c.post("/v1/auth/accept-invite", json={"token": token}).status_code == 200
    c.cookies.clear()
    body = members(c)
    assert body["pending_invites"] == []
    assert EMAIL in [m["email"] for m in body["members"]]


def test_direct_member_add_clears_pending(runtime):
    _, c = runtime
    invite(c)
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=EMAIL, role="admin", invite=False))
    assert r.status_code == 201, r.text
    assert members(c)["pending_invites"] == []


def test_pending_is_per_deployment(runtime):
    s, c = runtime
    invite(c)
    s.db.run("UPDATE invitations SET project='other' WHERE email=?", EMAIL)
    assert members(c)["pending_invites"] == []


def test_row_from_before_created_at_uses_ttl(runtime):
    s, c = runtime
    expires = "2999-01-04T00:00:00Z"
    s.db.run("INSERT INTO invitations(token_hash,project,email,expires_at) VALUES('legacy',?,?,?)",
             s.project(), "old@example.org", expires)
    row = members(c)["pending_invites"][0]
    assert row["email"] == "old@example.org" and row["status"] == "pending" and row["expires_at"] == expires
    assert ts(row["invited_at"]) == ts(expires) - timedelta(seconds=s.INVITE_TTL)


def test_column_added_to_old_table_rows_kept(runtime, tmp_path):
    s, _ = runtime
    path = str(tmp_path / "before-pending.db")
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE invitations(
      token_hash TEXT PRIMARY KEY, project TEXT, email TEXT, name TEXT, grants TEXT,
      created_by TEXT, expires_at TEXT)""")
    old.execute("INSERT INTO invitations VALUES('h1','default','keep@example.org',NULL,'[]','a','2999-01-01T00:00:00Z')")
    old.commit()
    old.close()
    for _ in range(2):    # a second start finds the column and leaves it
        db = s.DB(path)
        try:
            cols = [r["name"] for r in db.all("PRAGMA table_info(invitations)")]
            assert cols.count("created_at") == 1
            row = db.one("SELECT email, created_at FROM invitations WHERE token_hash='h1'")
            assert (row["email"], row["created_at"]) == ("keep@example.org", None)
        finally:
            db.conn.close()


def test_page_reads_pending_invites():
    render = HTML[HTML.index("function renderPendingInvites"):HTML.index("const listError")]
    load = HTML[HTML.index("async function loadMembers"):HTML.index("function renderMembers")]
    assert "membersData.pending_invites" in load and "pendingInvites.clear()" in load
    assert re.search(r'el\("button", \{ type: "button", class: "invited", disabled: true \}, "已邀请"\)', render)
    assert "待接受" in render
    assert ".mrow button.invited:disabled" in HTML
