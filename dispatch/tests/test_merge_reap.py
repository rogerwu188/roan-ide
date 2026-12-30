"""Idle merge recovery must not walk deliveries or open a write transaction."""
import pytest

from server import app as s


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "merge.db")
    old = s.DB(path)
    for index in ("merge_requests_pending", "merge_links_open"):
        old.run(f"DROP INDEX {index}")
    old.conn.close()
    monkeypatch.setattr(s, "db", s.DB(path))
    yield s.db
    s.db.conn.close()


def test_upgrade_restores_open_indexes(db):
    for name in ("merge_requests_pending", "merge_links_open"):
        assert db.one("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", name)


def test_recovery_after_first_page_and_legacy_forward(db, monkeypatch):
    old = s.now(-700)
    for i in range(70):
        db.run("""INSERT INTO merge_requests(line_id,task_id,project,commit_sha,created_at,updated_at)
                  VALUES(?,?,'default','abc',?,?)""", str(i), str(i), old, old)
        if i % 2:
            db.run("INSERT INTO tasks(id,status,kind,created_at) VALUES(?,'queued','inbox',?)", str(i), old)
            db.run("""INSERT INTO merge_inbox_links(ticket_id,line_id,release_requested,requested_commit)
                      VALUES(?,?,0,'abc')""", str(i), str(i))
    db.run("""INSERT INTO merge_jobs(line_id,source,job_id,release,steps,confirmed)
              VALUES('68','abc','orphan',0,'',0)""")
    db.run("INSERT INTO tasks(id,status,internal_job) VALUES('orphan','cancelled','merge')")
    claimed, finished = [], []
    monkeypatch.setattr(s.merge_execution, "dispatch", lambda m, release: claimed.append(m["line_id"]))
    monkeypatch.setattr(s.merge_execution, "finish", lambda t: finished.append(t["id"]))
    s.merge_queue.reap_unclaimed()
    assert sorted(map(int, claimed)) == list(range(1, 70, 2))
    assert finished == ["orphan"]
