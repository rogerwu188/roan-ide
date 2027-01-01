"""the 工位图 and 概览 say the real reason an executor takes no new order.

A probe that answered ok (health=ok, health_label=可用, usable=true) can still be blocked by a valid quota window
(blocked=true). The group then takes no orders; it must say 额度用尽，不接单 (never 可用，不接单, never a red 可用).
Real quota / auth / model / missing / offline states stay independent, recovery leaves nothing behind, a busy
full executor is not blocked, and the other executor on the same machine keeps working. An older server that
sends only health_label (可用 with usable=false) must not make the page contradict itself.

Synthetic only: throwaway scheduler (temp DB) in this process, example.org accounts, made-up hosts, every other
host aborted. Nothing real is read or changed.
"""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest

from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_workbench_layout import launch_chrome, route


def bearer(tok):
    return {"Authorization": "Bearer " + tok}


def add_worker(c, host, adapters=("claude_code", "codex"), *, slot_aware=False):
    r = c.post("/v1/enroll", headers=ADMIN, json={})
    assert r.is_success, r.text
    r = c.post("/w/enroll", json={"code": r.json()["code"], "name": "w-" + host, "host": host})
    assert r.is_success, r.text
    tok = r.json()["worker_token"]
    r = c.post("/w/register", headers=bearer(tok),
               json={"name": "w-" + host, "host": host, "adapters": list(adapters), "max_concurrency": 5,
               "features": ["slots"] if slot_aware else []})
    assert r.is_success, r.text
    return r.json()["worker_id"], tok


def beat(c, wid, tok, usage):
    r = c.post("/w/heartbeat", headers=bearer(tok), json={"worker_id": wid, "usage": usage})
    assert r.is_success, r.text


def group(c, host, adapter):
    r = c.get("/v1/slots", headers=ADMIN)
    assert r.is_success, r.text
    m = next(x for x in r.json()["machines"] if x["host"] == host)
    return next(g for g in m["groups"] if g["adapter"] == adapter)


def test_probe_ok_with_quota_block_gives_unified_reason_and_keeps_probe_fields(runtime):
    s, c = runtime
    host = "gpu-1"
    wid, tok = add_worker(c, host)             # this machine has claude_code and codex
    beat(c, wid, tok, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    # simulated: the probe says ok, a red subscription/manual quota still blocks
    r = c.put(f"/v1/usage/{host}/claude_code", headers=ADMIN, json={"manual_pct": 2})
    assert r.is_success and r.json()["blocked"] and r.json()["usable"]
    assert r.json()["health"] == "ok" and r.json()["health_label"] == "可用"
    w = next(x for x in c.get("/v1/workers", headers=ADMIN).json()["workers"] if x["id"] == wid)
    u = {x["adapter"]: x for x in w["usage"]}
    assert not u["claude_code"]["usable"] and u["claude_code"]["blocked"]   # probe ok, effective block
    g = group(c, host, "claude_code")
    assert g["installed"] and not g["usable"]
    assert g["health_label"] == u["claude_code"]["health_label"] == "额度已用完"
    assert g["stop_label"] == "额度已用完"
    assert [x["state"] for x in g["cells"]] == ["na"] * 5
    assert {x["why"] for x in g["cells"]} == {"额度已用完"}
    other = group(c, host, "codex")
    assert other["usable"] and other["stop_label"] is None
    assert [x["state"] for x in other["cells"]] == ["idle"] * 5

    # the other real states keep their own wording; the other executor is unaffected
    assert c.put(f"/v1/usage/{host}/claude_code", headers=ADMIN, json={"manual_pct": None}).is_success
    for health, label in (("auth", "登录失效"), ("model", "模型不可用"), ("quota", "额度已用完")):
        beat(c, wid, tok, {"claude_code": {"health": health}})
        g = group(c, host, "claude_code")
        assert not g["usable"] and g["stop_label"] == label, (health, g)
        assert {x["why"] for x in g["cells"]} == {label}
        assert group(c, host, "codex")["usable"]

    # recovered: no residue, the executor takes orders again
    beat(c, wid, tok, {"claude_code": {"health": "ok"}})
    g = group(c, host, "claude_code")
    assert g["usable"] and g["stop_label"] is None and g["health_label"] == "可用"
    assert [x["state"] for x in g["cells"]] == ["idle"] * 5

    # not installed and offline stay their own states (never a quota reason)
    w2, t2 = add_worker(c, "box-2", adapters=("codex",))
    beat(c, w2, t2, {"codex": {"health": "ok"}})
    g2 = group(c, "box-2", "claude_code")
    assert not g2["installed"] and not g2["usable"] and g2["stop_label"] is None
    assert [x["state"] for x in g2["cells"]] == ["na"] * 5 and {x["why"] for x in g2["cells"]} == {"未安装"}
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", s.now(-3600), w2)
    m2 = next(x for x in c.get("/v1/slots", headers=ADMIN).json()["machines"] if x["host"] == "box-2")
    assert [x["state"] for g3 in m2["groups"] for x in g3["cells"]] == ["off"] * 10


def test_busy_full_is_not_blocked(runtime):
    s, c = runtime
    host = "busy-1"
    wid, tok = add_worker(c, host)
    beat(c, wid, tok, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    assert c.put(f"/v1/slots/{host}/claude_code", headers=ADMIN, json={"slots": 1}).is_success
    t = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "占满工位", "adapter": "claude_code", "project": "default"})
    assert t.is_success, t.text
    r = c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid})
    assert r.is_success and r.json().get("task") and r.json()["task"]["adapter"] == "claude_code", r.text
    g = group(c, host, "claude_code")
    assert g["usable"] and g["stop_label"] is None
    assert [x["state"] for x in g["cells"]] == ["busy"]          # full and busy, never 额度已用完


def open_page(pw, c, auth, view, extra_route=None, **options):
    browser = launch_chrome(pw)
    page = browser.new_page(viewport={"width": 1280, "height": 900}, **options)
    page.set_default_navigation_timeout(120_000)     # the scheduler runs in this process: slow on a busy machine
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))
    if extra_route:
        page.route("**/v1/slots", extra_route)
    page.goto("http://testserver/admin#" + view)
    return browser, page, errors


def go(page, view):
    page.goto("http://testserver/admin#" + view)
    page.reload()


def in_use(s, wid):
    """Registered an hour ago. In its first ten minutes a terminal shows 正在准备 in place of these warnings."""
    s.db.run("UPDATE workers SET created_at=? WHERE id=?", s.now(-3600), wid)


def blocked_setup(c):
    host = "gpu-1"
    wid, tok = add_worker(c, host)
    beat(c, wid, tok, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    assert c.put(f"/v1/usage/{host}/claude_code", headers=ADMIN, json={"manual_pct": 2}).is_success
    return host, wid, tok


def test_slot_map_and_overview_show_effective_reason_and_recover(runtime):
    s, c = runtime
    host, wid, tok = blocked_setup(c)
    in_use(s, wid)
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale="zh-CN")
        try:
            page.locator('#poolMode [data-view="map"]').click()
            expect(page.locator("#slotCard")).to_be_visible()
            claude = page.locator('#slotRows .sgroup[data-adapter="claude_code"]')
            codex = page.locator('#slotRows .sgroup[data-adapter="codex"]')
            expect(claude.locator(".gl")).to_contain_text("Claude Code 0/5 · 额度已用完 · 恢复时间未知")
            expect(claude.locator(".chip")).not_to_contain_text("可用")
            expect(page.locator("#slotCard .chip.quota, #slotCard .chip.bad").filter(has_text="可用")).to_have_count(0)
            expect(claude.locator(".slot.na")).to_have_count(5)
            expect(claude.locator(".slot.na").first).to_have_attribute("title", "额度已用完")
            expect(codex.locator(".gl")).to_contain_text("Codex 0/5")
            expect(codex.locator(".gl")).not_to_contain_text("暂停接收任务")
            expect(codex.locator(".slot.idle")).to_have_count(5)
            # 概览: only the blocked executor is warned, with the same wording; no red 可用
            go(page, "overview")
            expect(page.locator("#ovMachines .rs .bad")).to_have_text(["Claude Code 额度已用完 · 恢复时间未知"])
            expect(page.locator("#ovMachines .ovTh")).to_contain_text("可用内存 / 磁盘")
            expect(page.locator("#ovMachines .ovMach")).not_to_contain_text("可用")

            # recovered: nothing left on either page; the row is idle again
            beat(c, wid, tok, {"claude_code": {"health": "ok"}})
            assert c.put(f"/v1/usage/{host}/claude_code", headers=ADMIN, json={"manual_pct": None}).is_success
            go(page, "devices")
            expect(claude.locator(".gl")).to_contain_text("Claude Code 0/5")
            expect(claude.locator(".gl")).not_to_contain_text("暂停接收任务")
            expect(claude.locator(".slot.idle")).to_have_count(5)
            go(page, "overview")
            expect(page.locator("#ovMachines .rs .bad")).to_have_count(0)

            # a real auth failure is named 未登录, never 额度用尽; recovery clears it
            beat(c, wid, tok, {"claude_code": {"health": "auth"}})
            go(page, "devices")
            expect(claude.locator(".gl")).to_contain_text("登录失效")
            expect(claude.locator(".slot.na").first).to_have_attribute("title", "登录失效")
            go(page, "overview")
            expect(page.locator("#ovMachines")).to_contain_text("登录失效")
            expect(page.locator("#ovNeed")).to_contain_text("登录失效")
            beat(c, wid, tok, {"claude_code": {"health": "ok"}})
            go(page, "devices")
            expect(page.locator("#slotCard")).not_to_contain_text("暂停接收任务")
            assert not errors, errors
        finally:
            browser.close()


def test_startup_warning_and_worker_guard_share_machine_card(runtime):
    s, c = runtime
    wid, tok = add_worker(c, "station-3")
    in_use(s, wid)
    s.set_machine("station-3", {"num": 3})
    auth = login(s, c, "admin", [])

    def report(paused, usage):
        r = c.post("/w/heartbeat", headers=bearer(tok), json={
            "worker_id": wid, "slot_cap": 2, "admission_paused": paused, "usage": usage})
        assert r.is_success, r.text

    report(False, {"codex": {"health": "timeout", "timeout_streak": 2}, "claude_code": {"health": "ok"}})
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale="zh-CN")
        try:
            page.locator('#poolMode [data-view="map"]').click()
            card = page.locator("#slotRows")
            codex = card.locator('.sgroup[data-adapter="codex"]')
            expect(card).to_contain_text(f"{3:d}# Codex 启动无响应，暂停接收任务")
            expect(card).to_contain_text("本机上限 2 个任务")
            expect(card.locator(".machineMetrics")).to_contain_text("可用 2")
            expect(codex.locator(".slot.na")).to_have_count(5)
            report(True, {})
            go(page, "devices")
            expect(card).to_contain_text("本机已启用内存保护，暂停接收任务")
            expect(card.locator(".machineMetrics")).to_contain_text("可用 0")
            expect(codex).to_contain_text("启动无响应，暂停接收任务")
            expect(codex).not_to_contain_text("暂停接收任务，不接单")
            report(False, {"codex": {"health": "ok"}})
            go(page, "devices")
            expect(card.locator(".machineMetrics")).to_contain_text("可用 2")
            expect(card).not_to_contain_text("启动无响应")
            expect(card).not_to_contain_text("本机已启用内存保护")
            assert not errors, errors
        finally:
            browser.close()


def test_pressure_on_machine_card_and_queued_order(runtime):
    s, c = runtime
    wid, tok = add_worker(c, "station-4", adapters=("codex",))
    s.set_machine("station-4", {"num": 4})
    auth = login(s, c, "admin", [])
    label = "内存压力高，暂停接收任务"

    def report(high):
        r = c.post("/w/heartbeat", headers=bearer(tok), json={
            "worker_id": wid, "slot_cap": 2,
            "machine": {"mem_avail_mb": 6000, "mem_total_mb": 7686, "mem": {"high": high}}})
        assert r.is_success, r.text

    report(True)
    r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "检查结果", "pin_worker": wid, "adapter": "codex"})
    assert r.is_success, r.text
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale="zh-CN")
        try:
            page.locator('#poolMode [data-view="map"]').click()
            codex = page.locator('#slotRows .sgroup[data-adapter="codex"]')
            expect(codex.locator(".gl .chip")).to_have_text(label)
            expect(codex.locator(".slot.na").first).to_have_attribute("title", label)
            expect(page.locator("#slotRows .machineMetrics")).to_contain_text("可用 0")
            expect(page.locator("#slotWarn")).to_contain_text(label + " · 1 个任务")
            page.locator("#slotStats .qNum").click()
            expect(page.locator("#slotQueue .qrow")).to_contain_text(f"{4:d}#机 " + label)
            report(False)
            go(page, "devices")
            expect(page.locator("#slotRows .machineMetrics")).to_contain_text("可用 2")
            expect(page.locator("#slotWarn")).to_contain_text("等待工位接收任务")
            expect(codex).not_to_contain_text(label)
            assert not errors, errors
        finally:
            browser.close()


@pytest.mark.parametrize("locale,zone", [("zh-CN", "Asia/Shanghai"), ("en-US", "America/Los_Angeles")])
def test_memory_reservation_on_machine_card_and_queue(runtime, locale, zone, monkeypatch):
    # The default gate now uses measured free memory. Reservations require an explicit estimate.
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "1024")
    s, c = runtime
    wid, tok = add_worker(c, "station-2", adapters=("codex",))
    s.set_machine("station-2", {"num": 2})
    auth = login(s, c, "admin", [])
    job = {"prompt": "修复测试", "task_type": "coding", "pin_worker": wid, "adapter": "codex"}
    assert c.post("/v1/tasks", headers=ADMIN, json=job).is_success
    active = c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid}).json()["task"]
    start = s.now(-180)
    s.db.run("UPDATE tasks SET status='running', leased_at=? WHERE id=?", start, active["id"])

    def report(avail):
        r = c.post("/w/heartbeat", headers=bearer(tok), json={
            "worker_id": wid, "usage": {"codex": {"health": "ok"}},
            "machine": {"mem_avail_mb": avail, "mem_total_mb": 7800, "mem": {"high": False, "tasks": {active["id"]: 224}}}})
        assert r.is_success, r.text

    report(1413)  # 256 margin + 800 held + 357 remaining
    assert c.post("/v1/tasks", headers=ADMIN, json=job).is_success
    local = (datetime.fromisoformat(start) + timedelta(seconds=600)).astimezone(timezone.utc)      # UTC in every time zone
    zh = locale == "zh-CN"
    label = (f"已为新启动的 1 个任务预留内存，最晚 {local:%H:%M} 恢复接收任务" if zh else
             f"Memory reserved for 1 recently started task. Accepting new tasks by {local:%H:%M}.")
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale=locale, timezone_id=zone)
        try:
            page.locator('#poolMode [data-view="map"]').click()
            chip = page.locator("#slotRows .chip.memory")
            cell = page.locator("#slotRows .cell.na")
            expect(chip).to_have_text(label)
            expect(page.locator('#slotRows [data-adapter="codex"] .slot.na').first).to_have_attribute("title", label)
            expect(page.locator("#slotWarn")).to_contain_text(label)
            page.locator("#slotStats .qNum").click()
            reason = page.locator("#slotQueue .qr")
            expect(reason).to_contain_text(label)
            page.locator("#slotRows .dev > .r").click()
            expect(cell).to_contain_text(label)
            page.locator('#slotRows .dev [data-tab="run"]').click()
            detail = page.locator("#slotRows .dd .res").first
            summary = page.locator("#slotRows .dd .res").last
            expect(detail).to_contain_text(label)
            expect(summary).to_contain_text(label)
            for title in (chip.get_attribute("title"), detail.locator(".warn").last.get_attribute("title")):
                assert all(n in title for n in ("1.4 GB", "0.3 GB"))
                assert ("安全余量 0.3 GB" if zh else "Safety margin 0.3 GB") in title
                assert ("新任务预留 0.8 GB" if zh else "Reserved for new tasks 0.8 GB") in title
                assert ("安全余量" if zh else "Safety margin") in title

            def check_layout():
                for width in (1280, 390):
                    page.set_viewport_size({"width": width, "height": 844})
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    for node in (chip, cell, detail, summary, reason):
                        expect(node).to_be_visible()
                        assert node.evaluate("""e => e.scrollWidth <= e.clientWidth + 1 &&
                            e.scrollHeight <= e.clientHeight + 1 && e.getBoundingClientRect().right <= innerWidth + 1""")

            check_layout()
            # Leave the card and the queue open. The ordinary dashboard refresh picks up the expiry.
            s.db.run("UPDATE tasks SET leased_at=? WHERE id=?", s.now(-600), active["id"])
            expect(chip).to_have_count(0, timeout=45000)
            expect(detail).not_to_contain_text(label)
            expect(summary).not_to_contain_text(label)
            expect(reason).to_contain_text("等待可用工位接收任务", timeout=45000)
            report(443)
            shortage = "内存不足：可用 0.4 GB" if zh else "Insufficient memory. 0.4 GB available"
            expect(chip).to_contain_text(shortage, timeout=45000)
            for node in (cell, detail, summary, reason):
                expect(node).to_contain_text(shortage)
            check_layout()
            assert not errors, errors
        finally:
            browser.close()


def test_old_server_without_stop_label_does_not_contradict(runtime):
    s, c = runtime
    blocked_setup(c)
    auth = login(s, c, "admin", [])

    def old_slots(r):
        u = urlsplit(r.request.url)
        if u.path != "/v1/slots" or r.request.method != "GET":
            return r.fallback()
        resp = c.get("/v1/slots", headers=auth)
        data = resp.json()
        for m in data["machines"]:
            for g in m["groups"]:
                for cell in g["cells"]:
                    if cell["state"] == "na":
                        cell["why"] = "可用"
                g.pop("quota_recovery_at", None)
                g.pop("stop_label", None)      # an older server knows only the probe label
        r.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", old_slots)
        try:
            page.locator('#poolMode [data-view="map"]').click()
            claude = page.locator('#slotRows .sgroup[data-adapter="claude_code"]')
            expect(claude.locator(".gl")).to_contain_text("Claude Code 0/5 · 额度已用完 · 恢复时间未知")
            expect(claude.locator(".chip")).not_to_contain_text("可用")
            expect(page.locator("#slotCard .chip.quota, #slotCard .chip.bad").filter(has_text="可用")).to_have_count(0)
            expect(claude.locator(".slot.na").first).not_to_have_attribute("title", "可用")
            expect(page.locator('#slotRows .sgroup[data-adapter="codex"] .gl')).not_to_contain_text("暂停接收任务")
            go(page, "overview")
            expect(page.locator("#ovMachines .rs .bad")).to_have_text(["Claude Code 额度已用完 · 恢复时间未知"])
            expect(page.locator("#ovMachines .ovTh")).to_contain_text("可用内存 / 磁盘")
            expect(page.locator("#ovMachines .ovMach")).not_to_contain_text("可用")
            assert not errors, errors
        finally:
            browser.close()


def windows(first, second, health="ok"):
    return {"claude_code": {"health": health, "quota": {
        "type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
            "five_hour": {"utilization": 1, "resetsAt": first},
            "seven_day": {"utilization": .97, "resetsAt": second},
            "seven_day_opus": {"utilization": 1, "resetsAt": second + 7200},
            "seven_day_overage_included": {"utilization": 1, "resetsAt": second + 7200},
            "other": {"utilization": .1, "resetsAt": second + 7200},
        }}}}}


def test_window_conjunction_scope_and_faults(runtime):
    s, c = runtime
    host = "window-box"
    wid, tok = add_worker(c, host)
    later = int(datetime.now(timezone.utc).timestamp()) + 9000
    beat(c, wid, tok, windows(later - 3600, later))
    iso = datetime.fromtimestamp(later, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert group(c, host, "claude_code")["quota_recovery_at"] == iso
    u = s.host_usage(host, ["claude_code"])[0]
    assert u["quota_recovery_at"] == iso and u["reset"] != iso and u["blocked_by"] == "5h"
    owner = login(s, c, "owner", ["default"])
    for url in ("/v1/slots", "/v1/workers"):
        resp = c.get(url, headers=owner)
        assert resp.is_success and host in resp.text
        assert "quota_recovery_at" not in resp.text and iso not in resp.text
    for health, reason in (("auth", "登录失效"), ("model", "模型不可用"), ("missing", None)):
        beat(c, wid, tok, windows(later - 3600, later, health))
        g = group(c, host, "claude_code")
        assert g["stop_label"] == reason and "quota_recovery_at" not in g
    for first, second in ((None, later), ("invalid", later), (later - 10000, later - 9500)):
        beat(c, wid, tok, windows(first, second, "quota"))
        g = group(c, host, "claude_code")
        assert g["stop_label"] == "额度已用完" and "quota_recovery_at" not in g
        assert group(c, host, "codex")["usable"]


@pytest.mark.parametrize("site,width,zone,local", [
    ("", 1366, "America/Los_Angeles", "12 月 23 日 19:00 UTC"),
    ("mirror.example.org", 390, "Asia/Shanghai", "12 月 23 日 19:00 UTC"),
])
def test_recovery_in_utc_and_live_poll(runtime, monkeypatch, site, width, zone, local):
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", site)
    # The fixture opened the database before this test selected the site.
    s.machine_types.initialize(s.db)
    wid, tok = add_worker(c, "screen-box")
    end = int(datetime(2099, 12, 23, 19, tzinfo=timezone.utc).timestamp())
    beat(c, wid, tok, windows(end - 3600, end))
    auth = login(s, c, "admin", [])
    label = "5 小时额度已满，" + local + " 恢复"
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", timezone_id=zone)
        try:
            page.locator('#poolMode [data-view="map"]').click()
            page.set_viewport_size({"width": width, "height": 900})
            gl = page.locator('#slotRows [data-adapter="claude_code"] .gl')
            cell = page.locator("#slotRows .cell.bad")
            expect(gl).to_contain_text("Claude Code 0/5 · " + label, timeout=20000)
            # closed, the squares say it; the opened row spells it out by the tool and under 额度
            square = page.locator('#slotRows [data-adapter="claude_code"] .slot.na').first
            expect(square).to_be_visible()
            expect(square).to_have_attribute("title", label)
            page.locator("#slotRows .dev > .r").click()
            expect(cell).to_contain_text(label)
            for element in (gl, cell):
                expect(element).to_be_visible()
                assert element.evaluate("""e => e.scrollWidth <= e.clientWidth + 1 &&
                    e.scrollHeight <= e.clientHeight + 1 && e.getBoundingClientRect().right <= innerWidth + 1""")
            page.locator('#slotRows .dev [data-tab="quota"]').click()
            detail = page.locator('#slotRows .ex[data-adapter="claude_code"]')
            expect(detail).to_contain_text(label)
            go(page, "overview")
            expect(page.locator("#ovMachines .rs .bad")).to_have_text("Claude Code " + label, timeout=20000)
            expect(page.locator("#ovNeed")).not_to_contain_text(label)
            expect(page.locator("#ovNeed")).not_to_contain_text("Claude Code")
            # No navigation or manual refresh during transitions.
            beat(c, wid, tok, windows(None, end, "quota"))
            expect(page.locator("#ovMachines .rs")).to_contain_text("恢复时间未知", timeout=20000)
            expect(gl).to_contain_text("恢复时间未知")
            beat(c, wid, tok, {"claude_code": {"health": "ok", "quota": {
                "type": "rate_limit_event", "rate_limit_info": {"utilization": .2, "resetsAt": end}}}})
            expect(page.locator("#ovMachines .rs .bad")).to_have_count(0, timeout=20000)
            expect(gl).not_to_contain_text("暂停接收任务")
            expect(page.locator("#slotRows")).not_to_contain_text("恢复时间未知")
            s.db.run("UPDATE workers SET maintenance_at=? WHERE id=?", s.now(), wid)
            page.locator("#slotRows .dev > .r").evaluate("e => e.click()")      # the reload closed it
            expect(page.locator("#slotRows .cell").first).to_contain_text("维护中", timeout=20000)
            expect(gl).not_to_contain_text("额度已用完")
            assert not errors, errors
        finally:
            browser.close()
