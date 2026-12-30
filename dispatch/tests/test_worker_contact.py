"""What the server knows of a worker whose program recovered by itself, or is lost while its machine is not."""
import asyncio
import json
import sys

import pytest

from playwright.sync_api import expect

from server import i18n, worker_admission
from page_source import serve_words
from test_admin_members_browser import MOCK, URL, browser, open_page  # noqa: F401
from test_lease_reconnect import runtime  # noqa: F401
from test_terminal_pool import SETUP
from test_overview_resources import open_overview


def view(s, wid="a"):
    return s.worker_view(s.require_worker(wid))


def test_self_recovery_is_kept_beyond_registrations(runtime):
    s, _ = runtime
    w = s.require_worker("a")

    def register(**fields):
        asyncio.run(s.register(s.RegisterIn(id="a", name=w["name"], host=w["host"], adapters=["codex"], **fields)))

    register()
    assert view(s)["self_recovered"] is None
    seen = dict(count=2, last_at="2026-12-24T22:25:01Z", code="heartbeat_silent")
    register(self_recovered={**seen, "path": "/private"})
    assert view(s)["self_recovered"] == seen
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a", slot_cap=None, admission_paused=False)))
    register()          # an older or freshly started program does not know
    assert view(s)["self_recovered"] == seen and "admission" not in view(s)
    register(self_recovered=dict(seen, count=3, code="loop_stuck"))
    assert view(s)["self_recovered"]["count"] == 3 and view(s)["self_recovered"]["code"] == "loop_stuck"


def test_launcher_that_waits_is_shown(runtime):
    s, _ = runtime
    sequence = iter(range(1, 9))

    def beat(**fields):
        asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a", code_sha=None, code_sequence=next(sequence), **fields)))
        return view(s)["supervisor_pending"], view(s)["supervisor_version"]
    assert beat() == (False, None)
    assert beat(supervisor_version="0.5.48", supervisor_pending=True) == (True, "0.5.48")
    assert beat(supervisor_version="<b>", supervisor_pending=True) == (True, None)
    assert beat() == (False, None)


def test_what_the_program_takes(runtime):
    s, _ = runtime
    sequence = iter(range(1, 99))
    ok = dict(rss_mb=124, fds=96, sockets=12, close_wait=0, tasks=40, threads=9, age_s=27_600)

    def beat(value=None):
        asyncio.run(s.heartbeat(s.HeartbeatIn.model_validate(
            dict(worker_id="a", code_sequence=next(sequence), **({"self": value} if value is not None else {})))))
        return view(s)["self"]
    assert beat() is None                               # an older worker
    for bad in ("x", [], {}, dict(rss_mb="1", fds=-1, tasks=True)):
        assert beat(bad) is None                        # never in the way of the heartbeat
    seen = beat({**ok, "path": "/private"})
    assert {k: seen[k] for k in ok} == ok and "path" not in seen and len(seen["hours"]) == 1
    assert beat({**ok, "fds": None})["fds"] is None     # one figure that could not be read
    assert beat()["rss_mb"] == 124
    assert s.db.one("SELECT COUNT(*) n FROM worker_self")["n"] == 1


def test_how_long_the_program_stood_still(runtime, capsys):
    s, _ = runtime
    sequence = iter(range(1, 99))
    ok = dict(rss_mb=124, fds=96, sockets=12, close_wait=0, tasks=40, threads=9, age_s=27_600)

    def beat(stall):
        asyncio.run(s.heartbeat(s.HeartbeatIn.model_validate(
            {"worker_id": "a", "code_sequence": next(sequence), "self": ok, "loop_stall_max_s": stall})))
        said = [line for line in capsys.readouterr().out.splitlines() if line.startswith("WORKER_STALL")]
        return view(s)["self"]["stall_s"], said
    assert beat(None) == (None, []) and beat("355") == (None, []) and beat(-1) == (None, [])
    assert beat(0.0) == (0, []) and beat(12.4) == (12, [])
    assert beat(355.98) == (355, ["WORKER_STALL worker=a seconds=355"])
    assert beat(355.98) == (355, [])                    # the same one, told for an hour
    assert beat(0.0) == (0, [])
    assert view(s)["self"]["hours"][-1]["stall_s"] == 355
    assert beat(40) == (40, ["WORKER_STALL worker=a seconds=40"])


def test_reports_are_written_sparingly(runtime):
    from server import worker_self
    s, _ = runtime
    s.db.run("DELETE FROM worker_self")
    reports, base = worker_self.Reports(), dict(rss_mb=100, fds=100, sockets=10, close_wait=0, tasks=40, threads=9, age_s=60)

    def note(at, **fields):
        reports.note(s.db, "a", {**base, **fields}, at)
        return s.db.one("SELECT * FROM worker_self WHERE worker_id='a'")["reported_at"]
    first = "2026-12-24T01:00:00.000000Z"
    assert note(first) == first
    assert note("2026-12-24T01:01:00.000000Z", fds=110, age_s=120) == first         # a tenth is not more than a tenth
    assert note("2026-12-24T01:02:00.000000Z", fds=111, age_s=180) != first
    assert note("2026-12-24T01:11:00.000000Z", fds=111, age_s=700).startswith("2026-12-24T01:02")
    assert note("2026-12-24T01:12:00.000000Z", fds=111, age_s=760).startswith("2026-12-24T01:12")   # ten minutes
    assert note("2026-12-24T01:13:00.000000Z", fds=111, age_s=5).startswith("2026-12-24T01:13")     # another process
    note("2026-12-24T01:14:00.000000Z", fds=300, close_wait=87)
    note("2026-12-24T01:15:00.000000Z", fds=90)
    note("2026-12-24T02:00:00.000000Z", fds=95)
    for reader in (reports, worker_self.Reports()):     # and after a restart of the server
        got = reader.view(s.db, "a")
        assert got["fds"] in (90, 95) and [h["hour"] for h in got["hours"]][0] == "2026-12-24T01:00:00Z"
        assert got["hours"][0]["fds"] == 300 and got["hours"][0]["close_wait"] == 87
    note("2026-12-25T00:30:00.000000Z")
    assert len(reports.view(s.db, "a")["hours"]) == 3
    note("2026-12-25T01:00:00.000000Z")
    assert [h["hour"][:13] for h in reports.view(s.db, "a")["hours"]] == ["2026-12-24T02", "2026-12-25T00", "2026-12-25T01"]
    reports.drop(s.db, "a")
    assert reports.view(s.db, "a") is None and worker_self.Reports().view(s.db, "a") is None


def test_which_leases_are_still_held(runtime):
    s, _ = runtime
    columns = {r["name"]: r for r in s.db.all("PRAGMA table_info(tasks)")}

    def task(tid, status, worker="a", attempt=1, at="2026-12-24T01:00:00Z"):
        row = {k: "" for k, c in columns.items() if c["notnull"] and c["dflt_value"] is None and not c["pk"]}
        row.update(id=tid, status=status, worker_id=worker, attempt=attempt, leased_at=at)
        s.db.run(f"INSERT INTO tasks({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values())
    task("t_run", "running")
    task("t_lease", "leased")
    task("t_done", "succeeded")
    task("t_other", "running", worker="b")
    task("t_again", "running", attempt=2, at="2026-12-24T02:00:00Z")
    ids = ["t_run", "t_lease", "t_done", "t_other", "t_again", "t_unknown"]
    body = s.HeldIn(worker_id="a", orders=[dict(id=i, attempt=1, leased_at="2026-12-24T01:00:00Z") for i in ids])
    assert asyncio.run(s.held_leases(body)) == {"held": ["t_run", "t_lease"]}


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_own_figures(tmp_path):
    import socket
    from worker import selfstat
    before = selfstat.read(7)
    assert before["tasks"] == 7 and before["rss_mb"] > 5 and before["fds"] > 2 and before["threads"] and before["age_s"] >= 0
    with socket.create_server(("127.0.0.1", 0)) as server:
        ours = [socket.create_connection(server.getsockname()) for _ in range(25)]
        for _ in ours:
            server.accept()[0].close()
        now = selfstat.read(7)
        assert now["close_wait"] - before["close_wait"] == 25 and now["sockets"] - before["sockets"] == 26
        for c in ours:
            c.close()
    assert selfstat.read()["close_wait"] == before["close_wait"]
    assert selfstat._linux(tmp_path) == dict(rss_mb=None, fds=None, sockets=None, close_wait=None)


@pytest.mark.parametrize("bad", [None, [], "x", {}, dict(count=0), dict(count=True), dict(count="1"),
                                 dict(code="other"), dict(last_at="yesterday"), dict(last_at="2026-12-24T22:25:01Zx")])
def test_only_fixed_recovery_facts_are_taken(bad):
    good = dict(count=1, last_at="2026-12-24T22:25:01Z", code="loop_stuck")
    assert worker_admission.clean_recovered(good) == good
    assert worker_admission.clean_recovered({**good, **bad} if isinstance(bad, dict) and bad else bad) is None


def test_program_lost_is_not_machine_offline(runtime, monkeypatch):
    from fastapi.testclient import TestClient
    s, clock = runtime
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "shared-test")
    monkeypatch.setattr(s, "worker_requests", {})
    client = TestClient(s.app)

    def post(path, token="shared-test", **body):
        return client.post(path, headers={"Authorization": "Bearer " + token}, json=dict(worker_id="a", **body))

    def machine():
        return next(m for m in s.slot_machines(None)[0] if m["host"] == "air")

    assert post("/w/heartbeat").status_code == 200
    assert view(s)["contact_state"] == "online" and view(s)["request_age_s"] == 0
    clock.t = 85        # renewals still come, heartbeats do not
    assert post("/w/renew-probe").status_code == 200
    clock.t = 300
    v = view(s)
    # What was there keeps its meaning.
    assert v["status"] == "offline" and not machine()["online"]
    assert v["contact_state"] == "lost" and v["request_age_s"] == 215 and machine()["contact_state"] == "lost"
    assert post("/w/renew-probe", token="wrong").status_code == 401     # proves nothing
    assert view(s)["request_age_s"] == 215
    clock.t = 685
    assert view(s)["contact_state"] == "lost"
    clock.t = 686
    assert view(s)["contact_state"] == "offline" and machine()["contact_state"] == "offline"
    assert post("/w/renew-probe").status_code == 200 and view(s)["contact_state"] == "lost"
    assert post("/w/heartbeat").status_code == 200 and view(s)["contact_state"] == "online"
    assert post("/w/offline").status_code == 200        # it said goodbye
    assert view(s)["contact_state"] == "offline" and view(s)["request_age_s"] is None


@pytest.mark.parametrize("locale,lost,recovered", [
    ("zh-CN", "工位程序失联", "工位程序自动恢复 2 次，最近 "),
    ("en-US", "Worker disconnected",
     "Worker recovered 2 times, most recently ")])
def test_page_says_lost_instead_of_offline(browser, locale, lost, recovered):
    ctx = browser.new_context(locale=locale, timezone_id="UTC", offline=True, viewport=dict(width=1440, height=1050))
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(e.message))
    page.add_init_script(MOCK)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<html></html>")
               if r.request.url == URL else serve_words(r) or r.abort())
    # 1: no heartbeat, but it still renews. 2: silent for longer than ten minutes. 3: online.
    setup = SETUP + """
for (const [i, age] of [[0, 120], [1, 700]]) {
  Object.assign(data.workers.workers[i], {status:"offline", heartbeat_age_s:900, request_age_s:age});
  Object.assign(data.slots.machines[i], {online:false, contact_state:i?"offline":"lost"});
}
Object.assign(data.workers.workers[0], {supervisor_pending:true, supervisor_version:"0.5.48", worker_version:"0.5.51",
  upgrade_error:__ROLLBACK__});
data.workers.workers[0].self = {rss_mb:124, fds:96, sockets:90, close_wait:0, tasks:40, threads:9, age_s:27660, stall_s:12,
  hours:[{hour:"2020-01-02T03:00:00Z", rss_mb:130, fds:240, close_wait:87, tasks:55, stall_s:355}, {hour:"2020-01-02T04:00:00Z", rss_mb:124, fds:null, close_wait:0, tasks:40}]};
data.workers.workers[0].self_recovered = {count:2, last_at:"2020-01-02T03:04:05Z", code:"loop_stuck"};
"""
    # Match the response fields added by the server for a localized page.
    rollback = dict(code="UPGRADE_ROLLED_BACK", version="0.5.52", label="新版本 0.5.52 启动失败，已回退至 0.5.51")
    setup = setup.replace("__ROLLBACK__", json.dumps(i18n.localize(rollback) if locale == "en-US" else rollback))
    zh = locale == "zh-CN"
    open_overview(page, setup, "zh" if zh else "en")
    offline = "离线" if zh else "Offline"
    machines = page.locator("#ovMachines .ovMach")
    expect(machines).to_have_count(3, timeout=20000)
    offline = "离线" if locale == "zh-CN" else "Offline"
    ov_lost = "工位程序失联" if locale == "zh-CN" else "Worker disconnected"
    expect(machines.nth(0)).to_contain_text(ov_lost)
    expect(machines.nth(0)).not_to_contain_text(offline)
    expect(machines.nth(1)).to_contain_text(offline)
    expect(machines.nth(1)).not_to_contain_text(ov_lost)
    expect(page.locator("body")).to_contain_text(f"{1:d}# test-1 " + ov_lost)     # 待处理
    expect(page.locator("body")).to_contain_text(f"{2:d}# test-2 " + offline)
    page.evaluate("location.hash = '#devices'")
    cards = page.locator("#workers .dev")
    expect(cards).to_have_count(3, timeout=20000)
    card = page.locator('#workers .dev[data-host="test-1"]')
    expect(card).to_contain_text(lost)
    expect(card).not_to_contain_text(offline)
    if not card.locator('[data-tab="run"]').is_visible():
        card.locator(".r").first.click()
    card.locator('[data-tab="run"]').click()
    settings = card.locator('.poolWorker[data-worker="w-1"]')
    expect(settings).to_contain_text(lost)
    expect(settings).to_contain_text(recovered + "1/2 03:04")
    expect(settings).not_to_contain_text(offline)
    zh = locale == "zh-CN"
    expect(settings).to_contain_text("0.5.52 启动失败，已回退至 0.5.51。" if zh else
                                     "0.5.52 failed to start. Reverted to 0.5.51.")
    expect(settings).to_contain_text("管理程序 0.5.48，空闲时自动升级" if zh else "Supervisor 0.5.48 · Updates when idle")
    expect(settings).to_contain_text("工位程序：运行 7 小时 · 内存 124 MB · 句柄 96 · 未关闭连接 0 · 1 小时内无响应 12 秒" if zh else
        "Worker program: up 7 h · Memory 124 MB · Handles 96 · Unclosed connections 0 · Unresponsive for 12 s in the last hour")
    expect(settings.locator(".selfLine")).to_have_attribute("title", "24 小时内最高：内存 130 MB，句柄 240，未关闭连接 87，内部任务 55，无响应 355 秒" if zh else
        "Highest in 24 hours: memory 130 MB, handles 240, unclosed connections 87, internal tasks 55, unresponsive for 355 s")
    ctx.close()
    assert not errors


def test_time_in_the_background_is_no_silence(browser):
    """The page comes back from another tab after ten minutes: until its first answer is there the machines are shown as
    they were, not as lost. Without an answer for 15 seconds it says what it knows."""
    ctx = browser.new_context(locale="zh-CN", timezone_id="UTC", offline=True, viewport=dict(width=1440, height=1050))
    page = ctx.new_page()
    page.clock.install()
    page.add_init_script(MOCK)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<html></html>")
               if r.request.url == URL else serve_words(r) or r.abort())
    open_page(page, SETUP + "for (const w of data.workers.workers) w.request_age_s = 1;", view="devices")
    cards = page.locator("#workers .dev")
    expect(cards).to_have_count(3, timeout=20000)

    def silent():
        return [any(said in t for said in ("离线", "失联", "掉线")) for t in cards.all_inner_texts()]
    page.clock.run_for(5000)
    assert silent() == [False] * 3
    page.evaluate("visibility(true)")
    page.clock.run_for(600_000)
    page.evaluate("hold.workers = true; visibility(false)")
    page.clock.run_for(4000)
    assert silent() == [False] * 3              # asked, not answered yet
    page.evaluate("data.workers.workers[1].heartbeat_age_s = 400; release('workers')")
    page.clock.run_for(4000)
    assert silent() == [False, True, False]     # the answer counts at once
    page.evaluate("data.workers.workers[1].heartbeat_age_s = 1")
    page.clock.run_for(8000)
    assert silent() == [False] * 3
    page.evaluate("visibility(true)")
    page.clock.run_for(600_000)
    page.evaluate("hold.workers = true; visibility(false)")
    page.clock.run_for(17_000)
    assert silent() == [True] * 3               # nobody answers: the last heartbeat it knows of is ten minutes old
    ctx.close()


def test_the_same_answer_again_is_a_new_reading(browser):
    """Unchanged replies are not drawn again. The heartbeat ages in them are still as of now."""
    ctx = browser.new_context(locale="zh-CN", timezone_id="UTC", offline=True, viewport=dict(width=1440, height=1050))
    page = ctx.new_page()
    page.clock.install()
    page.add_init_script(MOCK + """
const plain = window.fetch;
window.fetch = async (url, opts) => {
  const r = await plain(url, opts), text = JSON.stringify(await r.json());
  let h = 0;
  for (const c of text) h = (h * 31 + c.charCodeAt(0)) | 0;
  return {...r, headers:{get:name => name === "ETag" ? '"' + h + '"' : null}, text:async () => text, json:async () => JSON.parse(text)};
};""")
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<html></html>")
               if r.request.url == URL else serve_words(r) or r.abort())
    open_page(page, SETUP + "for (const w of data.workers.workers) Object.assign(w, {heartbeat_age_s:50, request_age_s:50});",
              view="devices")
    cards = page.locator("#workers .dev")
    expect(cards).to_have_count(3, timeout=20000)
    for _ in range(14):
        page.clock.run_for(4000)
        assert not [t for t in cards.all_inner_texts() if "离线" in t or "失联" in t or "掉线" in t]
    ctx.close()
