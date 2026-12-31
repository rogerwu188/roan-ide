f"""example-change: AI 员工 roster. 工号 (AI-{1:03d}...), groups (active / system / retired), required name + role."""
import os
from pathlib import Path
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ADMIN = {"Authorization": "Bearer std82-test"}
SESSIONS = "/v1/projects/default/sessions"
STAFF = "/v1/projects/default/staff"
H = 3600


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "std82-test")
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
              VALUES('w','w','host','["codex"]',2,'online',?)""", s.now())
    s.op_project_create(s.ProjectIn(name="other"))
    client = TestClient(s.app)
    try:
        yield s, client, tmp_path
    finally:
        client.close()
        db.conn.close()


def send(c, **args):
    return c.post("/v1/tasks", headers=ADMIN, json=dict(prompt="test", **args))


def staff(c, target, project="default"):
    rows = c.get("/v1/inbox", headers=ADMIN).json()["staff"]
    return next(r for r in rows if r["target"] == target and r["project"] == project)


def psession(c, name):
    return next(r for r in c.get(SESSIONS, headers=ADMIN).json()["sessions"] if r["name"] == name)


def new_session(c, name, **extra):
    return c.post(SESSIONS, headers=ADMIN, json=dict(name=name, role="开发", display_name="项目-开发-" + name, **extra))


def test_backfill_order(runtime):
    s, _, tmp_path = runtime
    path = str(tmp_path / "old.db")
    s.DB(path).conn.close()
    old = sqlite3.connect(path)   # a database from before staff of both kinds, out of order
    old.executescript("""
        DROP TRIGGER inbox_staff_staff_no; DROP TRIGGER project_sessions_staff_no;
        DROP TRIGGER staff_numbers_fixed; DROP TRIGGER staff_numbers_kept; DROP TABLE staff_numbers;
        INSERT INTO inbox_staff(project,target,created_at) VALUES('default','C21','2026-12-03T00:00:00Z');
        INSERT INTO inbox_staff(project,target,created_at) VALUES('default','A3','2026-12-01T00:00:00Z');
        INSERT INTO inbox_staff(project,target,created_at) VALUES('other','A3','2026-12-04T00:00:00Z');
        INSERT INTO project_sessions(project,name,worker_id,adapter,created_at,closed_at)
          VALUES('default','ExampleDesk','w','codex','2026-12-02T00:00:00Z','2026-12-05T00:00:00Z');
    """)
    old.commit()
    old.close()
    db = s.DB(path)
    try:
        rows = db.all("SELECT no, kind, project, code FROM staff_numbers ORDER BY no")
        assert [(r["no"], r["code"], r["project"]) for r in rows] == [
            (1, "A3", "default"), (2, "ExampleDesk", "default"), (3, "C21", "default"), (4, "A3", "other")]
        db.conn.close()
        db = s.DB(path)   # reopening numbers nothing again and changes nothing
        assert db.one("SELECT COUNT(*) n, MAX(no) m FROM staff_numbers") == {"n": 4, "m": 4}
        with pytest.raises(Exception, match="STAFF_NO_FIXED"):
            db.run("UPDATE staff_numbers SET code='X' WHERE no=1")
        with pytest.raises(Exception, match="STAFF_NO_FIXED"):
            db.run("DELETE FROM staff_numbers WHERE no=1")
    finally:
        db.conn.close()


def test_new_staff_numbered(runtime):
    s, c, _ = runtime
    assert s.fmt_staff_no(7) == f"AI-{7:03d}" and s.fmt_staff_no(1000) == f"AI-{1000:04d}"
    r = c.post(STAFF + "/inbox", headers=ADMIN, json=dict(target="R1", role="查收", display_name="Roan-查收-1"))
    assert r.status_code == 201 and r.json()["staff_no"] == f"AI-{1:03d}"
    assert new_session(c, "P1").json()["staff_no"] == f"AI-{2:03d}"
    assert send(c, kind="inbox", target="K2").is_success          # a new target: numbered with its first ticket
    assert staff(c, "K2")["staff_no"] == f"AI-{3:03d}"
    assert send(c, kind="inbox", target="K2", project="other").is_success   # same code, other project: its own
    assert staff(c, "K2", "other")["staff_no"] == f"AI-{4:03d}"
    assert c.post(SESSIONS + "/P1/close", headers=ADMIN).is_success
    c.patch(STAFF + "/inbox/R1", headers=ADMIN, json=dict(disabled=True, confirm=True))
    assert new_session(c, "P2").json()["staff_no"] == f"AI-{5:03d}"    # closed / disabled ones keep theirs
    assert psession(c, "P1")["staff_no"] == f"AI-{2:03d}" and staff(c, "R1")["staff_no"] == f"AI-{1:03d}"
    edit = c.patch(STAFF + "/project/P2", headers=ADMIN, json=dict(display_name="改名"))
    assert edit.json()["staff_no"] == f"AI-{5:03d}"
    assert s.db.one("SELECT COUNT(DISTINCT no) n, COUNT(*) m FROM staff_numbers") == {"n": 5, "m": 5}
    # a 工号 can never become someone's internal address
    r = c.post(STAFF + "/inbox", headers=ADMIN, json=dict(target=f"AI-{9:03d}", role="x", display_name="x"))
    assert r.json()["error_code"] == "BAD_NAME"
    assert new_session(c, "ai-010").json()["error_code"] == "BAD_NAME"


def test_dispatch_by_staff_no(runtime):
    s, c, _ = runtime
    c.post(STAFF + "/inbox", headers=ADMIN, json=dict(target="H2", role="发布", display_name="Roan-发布-1"))
    new_session(c, "L2")
    t = send(c, target=f"AI-{1:03d}").json()
    assert t["kind"] == "inbox" and t["target"] == "H2" and t["staff_no"] == f"AI-{1:03d}"
    assert send(c, kind="inbox", target="ai-001").json()["target"] == "H2"
    t = send(c, session=f"AI-{2:03d}").json()
    assert t["kind"] == "run" and t["psession"] == "L2" and t["session_key"] == "ps:default/L2"
    assert t["staff_no"] == f"AI-{2:03d}"
    assert send(c, target=f"AI-{2:03d}").json()["psession"] == "L2"
    assert c.get("/v1/tasks/" + t["id"], headers=ADMIN).json()["staff_no"] == f"AI-{2:03d}"
    assert send(c, target=f"AI-{99:03d}").json()["error_code"] == "UNKNOWN_STAFF_NO"
    assert send(c, kind="inbox", target=f"AI-{2:03d}").json()["error_code"] == "BAD_STAFF_NO"
    assert send(c, target=f"AI-{1:03d}", project="other").json()["error_code"] == "BAD_STAFF_NO"
    assert s.db.one("SELECT COUNT(*) n FROM inbox_staff WHERE target LIKE 'AI-%'")["n"] == 0


def test_groups(runtime):
    s, c, _ = runtime
    for target in ("A3", "C21", "Operations", "Coordinator", "D2TEST", "E3", "X1"):
        assert send(c, kind="inbox", target=target).is_success
    c.patch(STAFF + "/inbox/X1", headers=ADMIN, json=dict(role="系统通知通道"))
    s.db.run("UPDATE inbox_staff SET created_at=?", s.now(-30 * 24 * H))
    s.db.run("UPDATE tasks SET created_at=?", s.now(-30 * 24 * H))
    s.db.run("INSERT INTO inbox_sessions(target,last_poll_at) VALUES('A3',?), ('C21',?), ('Operations',?)",
             s.now(-47 * H), s.now(-49 * H), s.now(-900 * H))
    for i in range(3):   # the newest receipt counts, whichever ticket it was
        send(c, kind="inbox", target="E3", title=f"old {i}")
    s.db.run("UPDATE tasks SET status='succeeded', started_at=?, finished_at=? WHERE target='E3'",
             s.now(-30 * 24 * H), s.now(-30 * 24 * H))
    recent = s.now(-H)
    s.db.run("""UPDATE tasks SET status='running', started_at=? WHERE id=(SELECT id FROM tasks
                WHERE target='E3' ORDER BY created_at, rowid LIMIT 1 OFFSET 1)""", recent)
    assert s.inbox_activity()[("default", "E3")] == recent == s.inbox_activity("default", "E3")[("default", "E3")]
    c.patch(STAFF + "/inbox/D2TEST", headers=ADMIN, json=dict(disabled=True, confirm=True))
    s.db.run("UPDATE inbox_staff SET disabled_at=? WHERE target='D2TEST'", s.now())
    new_session(c, "P1")
    new_session(c, "P2")
    c.post(SESSIONS + "/P2/close", headers=ADMIN)
    new_session(c, "P3")
    c.patch(STAFF + "/project/P3", headers=ADMIN, json=dict(disabled=True, confirm=True))
    groups = {r["target"]: r["group"] for r in c.get("/v1/inbox", headers=ADMIN).json()["staff"]}
    assert groups == {"A3": "active", "C21": "retired", "Operations": "system", "Coordinator": "system",
                      "D2TEST": "retired", "E3": "active", "X1": "system"}
    assert {x["name"]: x["group"] for x in c.get(SESSIONS, headers=ADMIN).json()["sessions"]} == \
        {"P1": "active", "P2": "retired", "P3": "retired"}
    # read-only: nothing was cancelled or disabled, the backlog stays visible and a hand-sent ticket still goes
    assert s.db.one("SELECT COUNT(*) n FROM tasks WHERE status IN ('cancelled','failed')")["n"] == 0
    assert not staff(c, "C21")["disabled"] and staff(c, "C21")["pending"] == 1
    assert c.get("/v1/inbox/C21", headers=ADMIN).json()["tasks"]
    assert staff(c, "C21")["group"] == "active"            # checking the inbox is activity again
    s.db.run("UPDATE inbox_sessions SET last_poll_at=? WHERE target='C21'", s.now(-49 * H))
    assert send(c, kind="inbox", target="C21").status_code == 201
    assert staff(c, "C21")["group"] == "retired"           # a ticket sent to it is not its own activity
    assert c.patch(STAFF + "/inbox/D2TEST", headers=ADMIN, json=dict(disabled=False)).is_success
    assert staff(c, "D2TEST")["group"] == "active"         # 恢复: back on duty for the next 48 hours
    assert c.patch(STAFF + "/inbox/C21", headers=ADMIN, json=dict(disabled=False)).is_success
    assert staff(c, "C21")["group"] == "active" and not staff(c, "C21")["disabled"]


def test_retired_no_auto_notice(runtime):
    s, c, _ = runtime
    for target in ("A3", "C21"):
        send(c, kind="inbox", target=target)
    s.db.run("UPDATE inbox_staff SET created_at=?", s.now(-30 * 24 * H))
    s.db.run("UPDATE tasks SET created_at=?", s.now(-30 * 24 * H))
    s.db.run("INSERT INTO inbox_sessions(target,last_poll_at) VALUES('A3',?), ('C21',?)", s.now(), s.now(-49 * H))
    assert s.inbox_retired("default", "C21") and not s.inbox_retired("default", "A3")
    tickets = s.disk_notice("host", 1024, {("default", "A3"), ("default", "C21"), ("default", "Operations")},
                            goal={"free_bytes": 2**30})
    got = {s.get_task(t)["target"] for t in tickets}
    assert got == {"A3", "Operations"}


def test_name_role_required(runtime):
    s, c, _ = runtime
    url = STAFF + "/inbox"
    for body, code in ((dict(target="N1", role="查收"), "NAME_REQUIRED"),
                       (dict(target="N1", display_name="Roan-查收-1"), "ROLE_REQUIRED"),
                       (dict(target="N1", display_name=" ", role=" "), "ROLE_REQUIRED")):
        r = c.post(url, headers=ADMIN, json=body)
        assert r.status_code == 422 and r.json()["error_code"] == code
    r = c.post(SESSIONS, headers=ADMIN, json=dict(name="N2", worker="w", role="开发"))
    assert r.status_code == 422 and r.json()["error_code"] == "NAME_REQUIRED"
    assert not s.db.one("SELECT 1 FROM inbox_staff WHERE target='N1'")
    assert not s.db.one("SELECT 1 FROM project_sessions WHERE name='N2'")
    assert not s.db.one("SELECT 1 FROM staff_numbers")


# ---- the page: close to Example Project on 2026-12-17 (18 AI 员工, most of them old inbox codes with a backlog).
# STD82_SHOTS=<dir> also writes staff-1440.png / staff-390.png (kept in docs/design/roan-os-v1/impl/).
LEGACY = ("A3", "C21", "C22", "D2TEST", "E3", "H2", "I1", "J2", "K2", "L2", "R1", "OPERATOR", "OPERATOR2", "副Coordinator1")
BACKLOG = {"A3": (6, 4), "C21": (9, 9), "C22": (3, 3), "E3": (2, 0), "H2": (4, 4), "I1": (1, 1), "J2": (5, 5),
           "K2": (2, 2), "L2": (7, 7), "R1": (1, 0), "OPERATOR": (3, 3), "OPERATOR2": (2, 2), "副Coordinator1": (11, 6), "ExampleDesk": (1, 0)}


def seed_roster(s, c):
    old = s.now(-4 * 24 * H)   # 12-13: the hand-opened sessions
    for target in ("Operations", "Coordinator", *LEGACY, "ExampleDesk"):
        assert send(c, kind="inbox", target=target, title="开局", idempotency_key="seed-" + target).is_success
    for target, (n, late) in BACKLOG.items():
        for i in range(n):
            t = send(c, kind="inbox", target=target, title=f"{target} 待办 {i + 1}").json()
            if i < late:
                s.db.run("UPDATE tasks SET overdue_at=? WHERE id=?", s.now(-3600), t["id"])
    s.db.run("UPDATE inbox_staff SET created_at=?", old)
    s.db.run("UPDATE tasks SET created_at=? WHERE target NOT IN ('ExampleDesk','E3')", old)
    polls = {"ExampleDesk": s.now(-600), "E3": s.now(-20 * H), "Operations": s.now(-300), "Coordinator": s.now(-900)}
    for target in LEGACY:
        polls.setdefault(target, s.now(-(60 + LEGACY.index(target) * 7) * H))
    for target, at in polls.items():
        s.db.run("INSERT OR REPLACE INTO inbox_sessions(target,last_poll_at,last_client) VALUES(?,?,?)", target, at, "codex")
    s.db.run("UPDATE inbox_staff SET disabled_at=? WHERE target='D2TEST'", s.now(-2 * 24 * H))
    s.db.run("UPDATE inbox_staff SET role='接收派单与巡检通知', location='系统', display_name='Coordinator-派单通道' WHERE target='Coordinator'")
    assert c.post("/w/register", headers={"Authorization": "Bearer std82-worker"},
                  json=dict(host="desk.local", name="w", adapters=["claude_code", "codex"])).is_success
    s.db.run("INSERT OR REPLACE INTO machines(host,num) VALUES('desk.local',1)")
    wid = s.db.one("SELECT id FROM workers WHERE host='desk.local'")["id"]
    r = c.post(SESSIONS, headers=ADMIN, json=dict(name="ExampleDesk", role="调度中心（Agent OS）功能开发",
                                                  display_name="调度中心-开发-1", worker=wid, adapter="claude_code"))
    assert r.status_code == 201, r.text
    s.db.run("UPDATE project_sessions SET created_at=?", s.now(-3 * 24 * H))


def boxes_ok(page):
    """Each row's cells stay inside the row and do not overlap; the page itself never scrolls sideways."""
    return page.evaluate("""() => {
      const bad = [];
      if (document.documentElement.scrollWidth > innerWidth + 1) bad.push("page " + document.documentElement.scrollWidth);
      for (const row of document.querySelectorAll(".dev.roster")) {
        if (!row.offsetParent) continue;
        const r = row.getBoundingClientRect();
        const cells = [...row.children].filter(x => x.offsetParent && x.getClientRects().length).map(x => [x.className, x.getBoundingClientRect()]);
        for (const [n, b] of cells) if (b.left < r.left - 1 || b.right > r.right + 1) bad.push(row.dataset.no + " " + n + " outside");
        for (let i = 0; i < cells.length; i++) for (let j = i + 1; j < cells.length; j++) {
          const [n1, a] = cells[i], [n2, b] = cells[j];
          if (a.width && b.width && a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1)
            bad.push(row.dataset.no + " " + n1 + " x " + n2);
        }
      }
      const sizes = new Set([...document.querySelectorAll(".roster .acts button")].filter(b => b.offsetParent)
        .map(b => Math.round(b.getBoundingClientRect().width) + "x" + Math.round(b.getBoundingClientRect().height)));
      if (sizes.size > 1) bad.push("buttons " + [...sizes]);
      return bad;
    }""")


def test_roster_page(runtime, monkeypatch):
    from playwright.sync_api import expect, sync_playwright
    from test_case_70_board_ui import route
    s, c, _ = runtime
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "std82-worker")
    seed_roster(s, c)
    rows = c.get("/v1/inbox", headers=ADMIN).json()["staff"] + c.get(SESSIONS, headers=ADMIN).json()["sessions"]
    assert len(rows) == 18
    groups = {}
    for r in rows:
        groups.setdefault(r["group"], []).append(r["display_name"] or r.get("target"))
    assert len(groups["system"]) == 2 and len(groups["active"]) == 3 and len(groups["retired"]) == 13, groups
    shots = os.environ.get("STD82_SHOTS")
    r = c.post("/v1/members", headers=ADMIN, json=dict(email="maintainer@example.org", role="admin", invite=False, projects=[]))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("maintainer"), s.project(), "maintainer@example.org", s.now(3600))
    web = {"Cookie": s.SESSION_COOKIE + "=maintainer", "X-AR-Session": "1"}
    expect.set_options(timeout=30_000)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome")
            errors = []
            for width in (1440, 1210, 390):
                page = browser.new_page(viewport={"width": width, "height": 900})
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("**/*", route(c, web))
                page.add_init_script("localStorage.setItem('ar_project','default')")
                page.goto("http://testserver/admin#sessions")
                expect(page.locator("#sessions .dev.roster")).to_have_count(3)
                expect(page.locator("#stActive")).to_have_text("3")
                expect(page.locator("#stRetired")).to_have_text("13")
                expect(page.locator("#stBacklog")).to_have_text(str(sum(n for n, _ in BACKLOG.values()) + 17))
                expect(page.locator("#sysRows .dev.roster")).to_have_count(2)
                expect(page.locator("#idleStaff")).not_to_have_attribute("open", "")
                assert "待命名" not in page.content()
                expect(page.locator('#sessions .dev.roster[data-target="ExampleDesk"] .sno')).to_have_text(
                    next(r["staff_no"] for r in rows if r.get("target") == "ExampleDesk"))
                expect(page.locator('#sessions .dev.roster[data-target="ExampleDesk"] .name')).to_have_text("ExampleDesk")   # an earlier change
                page.locator("#idleStaff summary").click()
                expect(page.locator("#idleRows .dev.roster")).to_have_count(13)
                expect(page.locator("#idleRows .acts button", has_text="恢复")).to_have_count(13)
                assert boxes_ok(page) == [], width
                if shots and width == 1440:   # the opened 已停岗 list, for review
                    page.evaluate("() => { scrollTo(0, 0); document.querySelector('#pages').scrollTop = 0; }")
                    page.set_viewport_size({"width": width, "height": 1600})
                    page.wait_for_timeout(300)
                    page.screenshot(path=f"{shots}/staff-1440-retired.png")
                    page.set_viewport_size({"width": width, "height": 900})
                if shots and width != 1210:
                    page.locator("#idleStaff summary").click()   # the folded state is what Maintainer sees first
                    page.evaluate("() => { scrollTo(0, 0); document.querySelector('#pages').scrollTop = 0; }")
                    tall = page.evaluate("() => Math.max(document.documentElement.scrollHeight, document.querySelector('#pages').scrollHeight + 120)")
                    page.set_viewport_size({"width": width, "height": max(900, tall)})   # no full_page: the
                    page.wait_for_timeout(300)                                             # closed drawer stays below
                    page.screenshot(path=f"{shots}/staff-{width}.png")
                page.close()
            assert not errors, errors
            browser.close()
    finally:
        expect.set_options(timeout=5_000)


def test_activity_is_the_latest(runtime):
    s, c, _ = runtime
    ids = [send(c, kind="inbox", target="Q1", title=str(i)).json()["id"] for i in range(4)]
    times = [s.now(-H), s.now(-90 * H), s.now(-80 * H), s.now(-70 * H)]
    for tid, at, status in zip(ids, times, ("succeeded", "running", "succeeded", "cancelled")):
        s.db.run("UPDATE tasks SET status=?, started_at=?, finished_at=? WHERE id=?", status, at, at, tid)
    assert s.inbox_activity()[("default", "Q1")] == times[0]
    assert staff(c, "Q1")["last_seen_at"] >= times[0]
