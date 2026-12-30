"""an earlier change ②: upgrade-time member binding compares strict UTC times exactly (integer microseconds, never
julianday floats). Relative, ambiguous, naive, other-offset, equal or overlapping times prove nothing.
Disposable SQLite only."""
import sqlite3

import pytest

from server import app as s
from test_gem8_member_upgrade import OWNER_TABLES, _bound, _strip

MEMBER_AT = "2026-03-01T12:00:00.000002Z"
EMAIL = "readd@example.invalid"


@pytest.mark.parametrize("value,bounds", [
    ("2026-03-01T12:00:00.000002Z", (0, 0)),
    ("2026-03-01T12:00:00.000002+00:00", (0, 0)),
    ("2026-03-01T12:00:00Z", (-2, 999_997)),
    ("2026-03-01T12:00:00.5Z", (499_998, 599_997)),
])
def test_bounds_are_exact_integers(value, bounds):
    base = s.utc_stamp_bounds(MEMBER_AT)[0]
    lo, hi = s.utc_stamp_bounds(value)
    assert (lo - base, hi - base) == bounds


@pytest.mark.parametrize("value", [
    None, "", "now", "+1 day", "2461102.0", "2026-03-01", "2026-03-01 12:00:00", "2026-03-01T12:00:00",
    "2026-03-01T12:00:00.000002", "2026-03-01T20:00:00.000002+08:00", "2026-03-01T12:00:00.000002-00:00",
    "2026-02-30T12:00:00.000000Z", "2026-03-01T12:00:60.000000Z", "2026-03-01T12:00:00.0000001Z",
    " 2026-03-01T12:00:00.000002Z", "2026-03-01T12:00:00.000002z", "1970-01-01T00:00:00.000000Z", 1767268800,
])
def test_relative_ambiguous_or_invalid_times_are_unknown(value):
    assert s.utc_stamp_bounds(value) is None
    assert s.utc_provably_before(value, "2027-01-01T00:00:00.000000Z") == 0
    assert s.utc_provably_before("2020-01-01T00:00:00.000000Z", value) == 0


ROWS = {
    # tag: (row created_at, bound to the current member instance?)
    "us_before": ("2026-03-01T12:00:00.000001Z", False),    # 1 µs earlier: julianday called this "<="
    "us_equal": ("2026-03-01T12:00:00.000002Z", False),     # same instant: order not provable
    "us_after": ("2026-03-01T12:00:00.000003Z", True),      # 1 µs later: provably theirs
    "sec_same": ("2026-03-01T12:00:00Z", False),            # seconds-only, overlaps the member second
    "sec_next": ("2026-03-01T12:00:01Z", True),
    "offset_utc": ("2026-03-01T12:00:00.000003+00:00", True),
    "naive": ("2026-03-01T12:00:00.000003", False),
    "spaced": ("2026-03-01 12:00:01", False),
    "relative": ("now", False),
    "julian": ("2461102.5", False),
    "date_only": ("2026-03-02", False),
    "other_offset": ("2026-03-01T20:00:01.000000+08:00", False),
}


@pytest.fixture(params=[False, True], ids=["owner-columns", "submitter-email-too"])
def upgraded(request, tmp_path):
    path = str(tmp_path / "legacy.db")
    s.DB(path).conn.close()
    raw = sqlite3.connect(path)
    _strip(raw, request.param)
    p = s.project()
    raw.execute("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,?)", (p, EMAIL, "member", MEMBER_AT))
    for tag, (at, _) in ROWS.items():
        raw.execute("""INSERT INTO client_keys(id,name,kind,key_hash,created_at,owner_email,project)
                       VALUES(?,?,?,?,?,?,?)""", ("k-" + tag, "key " + tag, "submitter", "h-" + tag, at, EMAIL, "default"))
        raw.execute("INSERT INTO enroll_codes(code_hash,created_at,expires_at,owner_email) VALUES(?,?,?,?)",
                    ("e-" + tag, at, at, EMAIL))
        raw.execute("INSERT INTO worker_tokens(token_hash,worker_id,created_at,owner_email) VALUES(?,?,?,?)",
                    ("t-" + tag, "w-" + tag, at, EMAIL))
        raw.execute("""INSERT INTO workers(id,name,host,adapters,status,created_at,owner_email,features)
                       VALUES(?,?,?,?,?,?,?,?)""", ("w-" + tag, "w-" + tag, "h-" + tag, '["gemini"]', "offline", at,
                                                    EMAIL, '["gemini_personal_v1"]'))
        if request.param:
            raw.execute("""INSERT INTO tasks(id,prompt,status,created_at,kind,pool_actor,source,adapter)
                           VALUES(?,?,?,?,?,?,?,?)""", ("t-" + tag, "x", "succeeded", at, "run", EMAIL, "api", "gemini"))
        else:
            raw.execute("""INSERT INTO tasks(id,prompt,status,created_at,kind,submitter_email,adapter)
                           VALUES(?,?,?,?,?,?,?)""", ("t-" + tag, "x", "succeeded", at, "run", EMAIL, "gemini"))
    raw.commit()
    raw.close()
    db = s.DB(path)
    yield db, path
    db.conn.close()


def test_upgrade_binds_only_provably_later_rows_at_full_precision(upgraded):
    db, path = upgraded
    inst = db.one("SELECT instance_id FROM members WHERE project=? AND email=?", s.project(), EMAIL)["instance_id"]
    assert inst
    for table in OWNER_TABLES + ("tasks",):
        for tag, (_, expect) in ROWS.items():
            assert _bound(db, table, tag) == (inst if expect else None), (table, tag)
    # a restart re-binds nothing and changes nothing
    before = {t: sorted(tuple(r) for r in db.conn.execute(f"SELECT * FROM {t}")) for t in OWNER_TABLES + ("tasks",)}
    db.conn.close()
    again = s.DB(path)
    assert {t: sorted(tuple(r) for r in again.conn.execute(f"SELECT * FROM {t}"))
            for t in OWNER_TABLES + ("tasks",)} == before
    db.conn = again.conn


def test_julianday_really_loses_the_microsecond():
    # the defect being fixed: SQLite's float julianday cannot order these two instants
    c = sqlite3.connect(":memory:")
    a, b = "2026-03-01T12:00:00.000002Z", "2026-03-01T12:00:00.000001Z"
    assert c.execute("SELECT julianday(?)<=julianday(?)", (a, b)).fetchone()[0] == 1
    assert s.utc_provably_before(a, b) == 0 and s.utc_provably_before(b, a) == 1
