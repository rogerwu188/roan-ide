"""The merge reaper with nothing due: one indexed read, no writer. What it does when something is due is covered by
test_merge_execution.py, test_merge_inbox.py and test_merge_resume.py."""
from server import app as s
from test_lease_admission import client  # noqa: F401


def line(n, state="pending", **fields):
    row = dict(line_id=f"l{n}", task_id=f"t{n}", project="default", commit_sha=f"{n:040x}", state=state,
               created_at=s.now(-9000), updated_at=s.now(-9000)) | fields
    s.db.run(f"INSERT INTO merge_requests({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values())
    return row


def task(tid, status, kind="run", age=9000):
    s.db.run("INSERT INTO tasks(id,title,prompt,status,kind,project,created_at) VALUES(?,'t','p',?,?,'default',?)",
             tid, status, kind, s.now(-age))


def link(n, commit, age=9000, **fields):
    row = dict(ticket_id=f"i{n}", line_id=f"l{n}", release_requested=0, requested_commit=commit) | fields
    s.db.run(f"INSERT INTO merge_inbox_links({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values())
    task(f"i{n}", "queued", "inbox", age)


def rowid(n):
    return s.db.one("SELECT rowid r FROM merge_requests WHERE line_id=?", f"l{n}")["r"]


def test_nothing_due_is_one_indexed_read(client, monkeypatch):
    for n in range(200):
        line(n, "pending" if n % 2 else "merged")
    seen, execute = [], s._LockedConn.execute
    with monkeypatch.context() as m:
        m.setattr(s._LockedConn, "transaction", lambda *a: (_ for _ in ()).throw(AssertionError("writer")))
        m.setattr(s._LockedConn, "execute",
                  lambda conn, sql, args=(): seen.append((sql, args)) or execute(conn, sql, args))
        s.merge_queue.reap_unclaimed()
    (sql, args), = seen
    plan = [r[3] for r in s.db.conn.execute("EXPLAIN QUERY PLAN " + sql, args)]
    assert any("merge_requests_pending" in p for p in plan)
    assert not any(p.startswith("SCAN") and "merge_requests_pending" not in p for p in plan), plan


def test_every_kind_of_due_line_is_found_and_no_other(client):
    old, fresh = s.now(-700), s.now(-5)
    # 1 unclaimed notice, 2 its job ended, 3 asked long ago without a job, 4 overdue though a job runs
    task("n1", "queued", "inbox")
    line(1, notice_id="n1", forwarded_at=old)
    for n, status in ((2, "succeeded"), (4, "running"), (5, "running")):
        r = line(n)
        s.db.run("INSERT INTO merge_jobs(line_id,source,job_id,release,steps,confirmed) VALUES(?,?,?,0,'',0)",
                 r["line_id"], r["commit_sha"], f"j{n}")
        task(f"j{n}", status)
    link(3, line(3)["commit_sha"], age=700)
    link(4, f"{4:040x}", age=1900)
    # not due: 5 a job at work, 6 a fresh notice, 7 reminded before, 8 a fresh request, 9 an old commit, 10 finished
    task("n6", "queued", "inbox")
    line(6, notice_id="n6", forwarded_at=fresh)
    task("n7", "queued", "inbox")
    line(7, notice_id="n7", forwarded_at=old, reminded_at=fresh)
    link(8, line(8)["commit_sha"], age=5)
    line(9)
    link(9, "f" * 40)
    line(10, "merged", notice_id="n1", forwarded_at=old)
    assert s.merge_queue.due_lines() == sorted(rowid(n) for n in (1, 2, 3, 4))


def test_release_reaper_starts_with_release_index_and_visits_only_finished(client, monkeypatch):
    plan = [r["detail"] for r in s.db.all("EXPLAIN QUERY PLAN " + s.merge_execution.REAP_RELEASES)]
    assert "merge_release_tasks" in plan[0] and "SEARCH t " in plan[1] and "id=?" in plan[1], plan
    assert "SEARCH m " in plan[2] and "line_id=?" in plan[2], plan
    seen = []
    monkeypatch.setattr(s.merge_execution, "finish_release", lambda t: seen.append(t["id"]))
    for n, status in enumerate(("queued", "running", "failed", "cancelled", "succeeded", "failed", "succeeded")):
        r = line(n, "merged", awaiting_release=n != 5)
        task(f"r{n}", status)
        s.db.run("""INSERT INTO merge_jobs(line_id,source,job_id,release,steps,confirmed,release_task,failure)
                    VALUES(?,?,?,1,'',1,?,?)""", r["line_id"], r["commit_sha"], f"j{n}", f"r{n}", "failed" if n == 6 else None)
    s.merge_execution.reap_releases()
    assert sorted(seen) == ["r2", "r3", "r4"]
