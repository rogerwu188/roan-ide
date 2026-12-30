"""Queue explanations on the real slots API and both pages, using only synthetic data."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from playwright.sync_api import expect, sync_playwright

from test_case_84_pool_running import ADMIN, runtime  # noqa: F401
from page_source import chinese


@pytest.fixture(autouse=True)
def fixed_time(runtime, monkeypatch):
    # Browser startup can outlast both the heartbeat TTL and a displayed minute.
    s, _ = runtime
    stamp = datetime.now(timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)

    # The batched /v1/slots response takes a separate timestamp for worker liveness.
    monkeypatch.setattr(s, "datetime", Clock)
    monkeypatch.setattr(s.console_batch, "datetime", Clock)


def machine(s, i):
    host = f"synthetic-{i}"
    s.db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                VALUES(?, 'w', ?, '["codex"]', '["slots"]', 'online', 5, ?)""",
             host + ":w", host, s.now())


def task(s, tid, age=3600, session=None, heavy=False, host=None, project="default"):
    # Like /messages, bind by session_key so the current head determines the wait.
    # A nonexistent continued_from would fail the ownership check before quota.
    s.db.run("""INSERT INTO tasks(id,title,prompt,kind,project,status,created_at,session_key,resource_class,
                worker_id,adapter,started_at)
                VALUES(?, 'private-title', 'private-text', 'run', ?, ?, ?, ?, ?, ?, 'codex', ?)""",
             tid, project, "running" if host is not None else "queued", s.now(-age), session,
             "heavy" if heavy else "light", f"synthetic-{host}:w" if host is not None else None,
             s.now(-2000) if host is not None else None)


def incident(s):
    for i in range(9):
        machine(s, i)
    for i in range(20):
        task(s, f"active-{i}", session="busy" if i == 0 else None, heavy=i < 3, host=1 + i // 5)
    for key, host in (("quota", 0), ("busy", 1)):
        s.db.run("""INSERT INTO sessions(session_key,worker_id,adapter,updated_at)
                    VALUES(?, ?, 'codex', ?)""", key, f"synthetic-{host}:w", s.now())
    s.apply_usage_report("synthetic-0", {"codex": {"health": "quota"}})
    for i in range(4):
        task(s, f"queued-{i}", 18540 - i * 600, "quota")
    task(s, "queued-4", 3000, "busy", True)


def slots(c, headers=ADMIN):
    r = c.get("/v1/slots", headers=headers)
    assert r.is_success, r.text
    return r.json()


def test_incident_and_refresh(runtime, monkeypatch):
    s, c = runtime
    incident(s)
    monkeypatch.setattr(s.queue_view, "positions", lambda *_: pytest.fail("rank scan"))
    data = slots(c)
    # Only the order waiting for a slot counts in 排队; the four behind their own previous order do not.
    assert (data["total"], data["running"], data["queued"]) == (45, 20, 1)
    groups = data["queue_reasons"]
    assert [(g["queue_reason"], g["detail"], g["count"]) for g in groups] == [
        ("adapter_quota_exhausted", "session_quota", 1)]
    assert data["longest_wait_s"] // 60 == 309
    assert [g["longest_wait_s"] // 60 for g in groups] == [309]
    assert (data["waiting_previous"], data["blocked_previous"]) == (4, 0)
    waiting = data["waiting_previous_tasks"]
    assert {w["id"] for w in waiting} == {f"queued-{i}" for i in range(1, 5)}
    assert {w["predecessor_id"] for w in waiting} == {"queued-0", "active-0"}
    assert all(w["message"] and w["message_en"] for w in waiting)
    assert all("predecessor_worker_label" in w and w["predecessor_elapsed_s"] >= 0 for w in waiting)
    assert "synthetic" not in json.dumps(groups) and "private" not in json.dumps(groups)
    s.apply_usage_report("synthetic-0", {"codex": {"health": "ok"}})
    s.db.run("UPDATE tasks SET status='succeeded' WHERE id='active-0'")
    data = slots(c)
    groups = data["queue_reasons"]
    assert not any(g["detail"] for g in groups)
    assert {g["queue_reason"]: g["count"] for g in groups} == {"awaiting_lease": 2}
    assert (data["queued"], data["waiting_previous"], data["blocked_previous"]) == (2, 3, 0)
    assert data["longest_wait_s"] // 60 == 309


def test_waits_for_the_bound_accounts_only(runtime):
    s, c = runtime
    # Three matching machines and an earlier reset on a machine no queued task can use.
    for i, seconds in enumerate((5400, 3600, 900, None)):
        machine(s, i)
        host = f"synthetic-{i}"
        s.apply_usage_report(host, {"codex": {"health": "ok"}})
        if seconds:
            until = s.now(seconds)
            s.db.run("UPDATE adapter_usage SET quota_until=?,quota_confirmed_until=? WHERE host=?", until, until, host)
        else:
            s.db.run("UPDATE adapter_usage SET provider_fault='api_balance',provider_at=? WHERE host=?", s.now(), host)
        if i != 2:
            task(s, host)
            s.db.run("UPDATE tasks SET pin_worker=? WHERE id=?", host + ":w", host)
    data = slots(c)
    groups = {g["detail"] or g["queue_reason"]: g for g in data["queue_reasons"]}
    assert groups["adapter_api_balance"]["count"] == 1
    assert "quota_recovery_at" not in groups["adapter_api_balance"]
    assert groups["adapter_quota_exhausted"]["count"] == 2
    assert groups["adapter_quota_exhausted"]["quota_recovery_at"] == s.now(3600)
    assert data["projects"][0]["queue_reasons"] == data["queue_reasons"]
    key = s.issue_client_key("desk", "submitter", "program", None, None, project="default")[1]
    limited = slots(c, {"Authorization": "Bearer " + key})
    assert limited["queued"] == 3
    assert all("quota_recovery_at" not in g for g in limited["queue_reasons"])
    s.db.run("UPDATE adapter_usage SET quota_confirmed_until=NULL")
    assert all("quota_recovery_at" not in g for g in slots(c)["queue_reasons"])


def test_scope_and_limits(runtime, monkeypatch):
    s, c = runtime
    incident(s)
    task(s, "other-running", project="other", host=7)
    task(s, "other-queued", age=90, project="other")
    s.db.run("UPDATE projects SET concurrency_limit=1 WHERE name='other'")
    key = s.issue_client_key("desk", "submitter", "program", None, None, project="other")[1]
    data = slots(c, {"Authorization": "Bearer " + key})
    assert data["scoped"] and data["queued"] == 1 and data["longest_wait_s"] < 120
    assert data["projects"][0]["queue_reasons"] == data["queue_reasons"]
    assert data["projects"][0]["queued"] == 1
    assert len(data["queue_reasons"]) == 1 and data["queue_reasons"][0]["queue_reason"] == "awaiting_lease"
    assert (data["waiting_previous"], data["blocked_previous"]) == (0, 0)
    monkeypatch.setattr(s.slot_queue, "MAX_RUNS", 3)
    data = slots(c)
    assert data["queued"] == 6 and data["queue_reasons"] is None


def test_full_and_uninstalled(runtime):
    s, c = runtime
    machine(s, 0)
    for i in range(5):
        task(s, str(i), host=0)
    task(s, "waiting")
    assert slots(c)["queue_reasons"][0]["queue_reason"] == "slots_full"
    s.apply_usage_report("synthetic-0", {"codex": {"health": "missing"}})
    data = slots(c)
    assert data["total"] == 0 and data["queue_reasons"][0]["queue_reason"] == "no_matching_executor"


def test_desktop_and_narrow(runtime):
    s, c = runtime
    incident(s)
    # Feed actual /v1/slots responses to the page without login, timers or unrelated requests.
    html = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text())
    html = html[:html.index("  (async () => {  // boot:")] + """
  document.getElementById("bootStatus").remove();
      document.body.classList.add("signed", "v1");
      $("#login").hidden = true;
      window.draw = ([name, data]) => {
        ovExtra.busy = true;
        showView(name);
        renderSlots(data, []);
        renderOvBoard([], data, {});
      };
    })();
    </script></body></html>"""
    snapshot = slots(c)
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(locale="zh-CN")
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=html)
                       if r.request.url == "http://testserver/admin" else r.abort())
            page.goto("http://testserver/admin", timeout=90000)
            for width in (1440, 390):
                page.set_viewport_size({"width": width, "height": 900})
                for view, selector, wait_sel in (("devices", "#slotWarn", "#slotWaiting"), ("overview", "#ovSlotWarn", "#ovSlotWaiting")):
                    page.evaluate("window.draw", [view, snapshot])
                    panel = page.locator(selector)
                    overview = view == "overview"
                    if overview and not page.locator("#ovMore").evaluate("e => e.open"):
                        page.click("#ovMore > summary")
                    expect(panel).to_contain_text("1 个任务等待额度恢复", timeout=30000)
                    expect(panel).to_contain_text("排队 1 个任务")
                    expect(panel).to_contain_text("5 小时 9 分")
                    expect(panel).not_to_contain_text("等待同会话额度受限的前序任务")
                    expect(panel).not_to_contain_text("可增加")
                    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth + 1 && e.clientWidth > 0")
                    # waiting for one's own previous order: grey line, not part of 排队, click to see the predecessor
                    wait = page.locator(wait_sel)
                    expect(wait).to_be_visible()
                    expect(wait).to_contain_text("另有 4 个任务等待前序任务完成")
                    expect(wait.locator("ul")).to_be_hidden()
                    wait.locator("summary").click()
                    expect(wait.locator("ul")).to_be_visible()
                    expect(wait.locator('li[title*="queued-1"]').first).to_be_visible()
                    expect(wait.locator('li[title*="queued-0"]').first).to_be_visible()
                    expect(wait).to_contain_text("synthetic-1")
                    expect(wait).to_contain_text("运行时间")
                    if view == "overview":
                        expect(page.locator("#ovNeed")).to_contain_text("1 个任务等待额度恢复")
            s.db.run("DELETE FROM tasks")
            s.db.run("DELETE FROM workers WHERE host!='synthetic-1'")
            for i in range(5):
                task(s, str(i), host=1)
            task(s, "waiting")
            full = slots(c)
            page.evaluate("window.draw", ["devices", full])
            panel = page.locator("#slotWarn")
            expect(panel).to_contain_text("可增加工位或终端", timeout=30000)
            page.evaluate("window.draw", ["devices", full | {"scoped": True}])
            expect(panel).not_to_contain_text("可增加")
            full.pop("queue_reasons")
            page.evaluate("window.draw", ["devices", full])
            expect(panel).to_contain_text("排队原因暂不可用", timeout=30000)
            expect(panel).not_to_contain_text("可增加")
            assert not errors, errors
        finally:
            browser.close()
