"""an earlier change ②: upgrading a pre-member-instance database binds history to a member instance only when this site's
current member row provably existed when the row was made. A same-email member removed and re-added before the
upgrade, a member row with no reliable time, or another site's row never inherits it. Disposable SQLite only."""
import sqlite3

import pytest

from server import app as s

T0, T1, T2, T3 = ("2026-01-01T00:00:00.000000Z", "2026-02-01T00:00:00.000000Z",
                  "2026-03-01T00:00:00.000000Z", "2026-04-01T00:00:00.000000Z")
READD = "readd@example.invalid"      # removed and re-added (current row from T2) before the upgrade
KEEP = "keep@example.invalid"        # member since T0, never removed
NOTIME = "notime@example.invalid"    # member row without a created_at (cannot be verified)
OWNER_TABLES = ("client_keys", "enroll_codes", "worker_tokens", "workers")


def _strip(conn, drop_submitter_email):
    """Turn a fresh database into the pre-upgrade structure (no member-instance columns)."""
    for trig in ("worker_tokens_member", "client_keys_member", "mobile_finished"):
        conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
    conn.execute("DROP INDEX IF EXISTS tasks_member")
    conn.execute("DROP INDEX IF EXISTS tasks_actor_date")
    conn.execute("DROP INDEX IF EXISTS tasks_calendar")
    # the mobile sign-in and reconciliation tables came later than these columns: a database this old has none of
    # their triggers either
    for kind, name in conn.execute("""SELECT type,name FROM sqlite_master WHERE type IN ('trigger','index')
                                      AND name LIKE 'mobile\\_%' ESCAPE '\\'
                                      OR type='trigger' AND (name LIKE 'usage\\_runs%' ESCAPE '\\'
                                                             OR name LIKE 'ledger\\_%' ESCAPE '\\')""").fetchall():
        conn.execute(f"DROP {kind} {name}")
    for table in ("usage_ledger", "usage_runs", "usage_runs_cursor"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for table in OWNER_TABLES:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN owner_member_id")
    conn.execute("ALTER TABLE tasks DROP COLUMN submitter_member_id")
    if drop_submitter_email:
        conn.execute("ALTER TABLE tasks DROP COLUMN submitter_email")


def _legacy(conn, drop_submitter_email):
    p = s.project()
    conn.execute("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,?)", (p, READD, "member", T2))
    conn.execute("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,?)", (p, KEEP, "member", T0))
    conn.execute("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,NULL)", (p, NOTIME, "member"))
    # the same address on another site, early: never used for this site's rows
    conn.execute("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,?)",
                 ("other-site", READD, "member", T0))
    rows = []
    for email, at, tag in ((READD, T1, "old"), (READD, T3, "new"), (KEEP, T1, "keep"), (NOTIME, T3, "notime"),
                           (READD, "not-a-time", "badtime")):
        rid = f"{tag}"
        conn.execute("""INSERT INTO client_keys(id,name,kind,key_hash,created_at,owner_email,project,revoked_at)
                        VALUES(?,?,?,?,?,?,?,?)""", ("k-" + rid, "key " + rid, "submitter", "h-" + rid, at, email,
                                                     "default", T2 if tag == "old" else None))
        conn.execute("INSERT INTO enroll_codes(code_hash,created_at,expires_at,owner_email) VALUES(?,?,?,?)",
                     ("e-" + rid, at, at, email))
        conn.execute("INSERT INTO worker_tokens(token_hash,worker_id,created_at,owner_email) VALUES(?,?,?,?)",
                     ("t-" + rid, "w-" + rid, at, email))
        conn.execute("""INSERT INTO workers(id,name,host,adapters,status,created_at,owner_email,features)
                        VALUES(?,?,?,?,?,?,?,?)""", ("w-" + rid, "w-" + rid, "h-" + rid, '["gemini"]', "offline",
                                                     at, email, '["gemini_personal_v1"]'))
        if drop_submitter_email:
            conn.execute("""INSERT INTO tasks(id,prompt,status,created_at,kind,pool_actor,source,adapter)
                            VALUES(?,?,?,?,?,?,?,?)""", ("t-" + rid, "x", "succeeded", at, "run", email, "api",
                                                         "gemini"))
        else:
            conn.execute("""INSERT INTO tasks(id,prompt,status,created_at,kind,submitter_email,adapter)
                            VALUES(?,?,?,?,?,?,?)""", ("t-" + rid, "x", "succeeded", at, "run", email, "gemini"))
        rows.append(rid)
    conn.commit()
    return rows


def _snapshot(conn):
    out = {}
    for table in OWNER_TABLES + ("tasks", "members"):
        out[table] = {tuple(r) for r in conn.execute(f"SELECT * FROM {table}")}
    return out


@pytest.fixture(params=[False, True], ids=["owner-columns", "submitter-email-too"])
def upgraded(request, tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.db")
    s.DB(path).conn.close()
    raw = sqlite3.connect(path)
    _strip(raw, request.param)
    _legacy(raw, request.param)
    raw.close()
    db = s.DB(path)                          # the upgrade under test
    monkeypatch.setattr(s, "db", db, raising=False)
    yield s, db, path
    db.conn.close()


def _inst(db, email):
    return db.one("SELECT instance_id FROM members WHERE project=? AND email=?", s.project(), email)["instance_id"]


def _bound(db, table, rid):
    if table == "tasks":
        return db.one("SELECT submitter_member_id v FROM tasks WHERE id=?", "t-" + rid)["v"]
    key = {"client_keys": ("id", "k-"), "enroll_codes": ("code_hash", "e-"), "worker_tokens": ("token_hash", "t-"),
           "workers": ("id", "w-")}[table]
    return db.one(f"SELECT owner_member_id v FROM {table} WHERE {key[0]}=?", key[1] + rid)["v"]


def test_upgrade_binds_only_provable_member_instances(upgraded):
    s, db, _ = upgraded
    readd, keep = _inst(db, READD), _inst(db, KEEP)
    for table in OWNER_TABLES + ("tasks",):
        assert _bound(db, table, "old") is None, table      # made by the earlier, removed person
        assert _bound(db, table, "new") == readd, table     # made after the current row: theirs
        assert _bound(db, table, "keep") == keep, table     # unchanged member: compatible as before
        assert _bound(db, table, "notime") is None, table   # no reliable member time: unknown
        assert _bound(db, table, "badtime") is None, table  # unparsable row time: unknown


def test_unknown_history_grants_no_personal_gemini_tasks_or_usage(upgraded):
    s, db, _ = upgraded
    old_worker = db.one("SELECT * FROM workers WHERE id='w-old'")
    assert not s.gemini_owned(old_worker) and not s.gemini_enabled(old_worker)
    assert s.gemini_owned(db.one("SELECT * FROM workers WHERE id='w-new'"))
    assert s.gemini_projects(READD, "k-old") == []
    sql, args = s.member_tasks_sql(READD)
    ids = {r["id"] for r in db.all(f"SELECT id FROM tasks WHERE {sql}", *args)}
    assert "t-new" in ids and "t-old" not in ids and "t-badtime" not in ids
    assert not db.one("SELECT 1 FROM tasks WHERE id='t-old' AND submitter_member_id IS NOT NULL")


def test_upgrade_does_not_change_authorization_and_restart_is_stable(upgraded):
    s, db, path = upgraded
    before = _snapshot(db.conn)
    # nothing about rights changed: keys keep their project / revocation, members their role
    assert db.one("SELECT revoked_at FROM client_keys WHERE id='k-old'")["revoked_at"] == T2
    assert db.one("SELECT revoked_at FROM client_keys WHERE id='k-new'")["revoked_at"] is None
    assert {r["project"] for r in db.all("SELECT project FROM client_keys")} == {"default"}
    assert db.one("SELECT role FROM members WHERE email=? AND project=?", READD, s.project())["role"] == "member"
    db.conn.close()
    for _ in range(2):                       # repeated starts: no late re-binding, no other change
        again = s.DB(path)
        assert _snapshot(again.conn) == before
        again.conn.close()
    db.conn = s.DB(path).conn                # fixture teardown closes the last one
