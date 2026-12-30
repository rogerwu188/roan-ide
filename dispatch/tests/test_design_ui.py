"""Task type, image previews, and the 改为图像 / 改为编程 actions.
1280 and 360 wide. Throwaway scheduler (temp DB), example.org accounts, every other host aborted.
DESIGN_SHOTS=<dir> also saves screenshots."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect, sync_playwright

from test_design_orders import SITE, png
from test_send_run1 import open_bench
from test_case_48_project_display_name import login, runtime  # noqa: F401
from test_workbench_layout import route

VIEWPORTS = pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 360, "height": 740}],
                                    ids=["1280", "360"])
PICTURE = "https://storage.example.org/after.png"


def fits(page, viewport):
    assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"]


def inside(page, loc, viewport):
    b = loc.bounding_box()
    assert b and b["x"] >= -0.5 and b["x"] + b["width"] <= viewport["width"] + 0.5, b


def shoot(page, name, viewport):
    if os.environ.get("DESIGN_SHOTS"):
        page.screenshot(path=str(Path(os.environ["DESIGN_SHOTS"]) / f"{name}-{viewport['width']}.png"))


@VIEWPORTS
def test_design_task_submitted_by_tool(runtime, viewport):
    s, c = runtime
    auth = login(s, c, "admin", ["default"])
    res = c.post("/v1/tasks", headers=auth, json=dict(project="default", prompt="画一只猫", task_type="design"))
    assert res.is_success, res.text
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, viewport)
        try:
            page.click("#wbAll")
            page.locator("#feed .item", has_text="画一只猫").click()
            expect(page.locator("#tdRun")).to_contain_text("图像（指定）")
            fits(page, viewport)
            assert not errors
        finally:
            browser.close()


def finished_with_picture(s, tid):
    s.db.run("""UPDATE tasks SET status='succeeded', adapter='codex', finished_at=?, result='{"final_text":"改好了"}'
                WHERE id=?""", s.now(), tid)
    s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,created_at,ready_at,expires_at)
                VALUES('a_' || substr(?,3),?,'output','after.png',?,'image/png',?,? || '/a_' || substr(?,3) || '/after.png','ready','w',?,?,?)""",
             tid, tid, len(png()), "a" * 64, tid, tid, s.now(), s.now(), s.now(86400))


@VIEWPORTS
def test_pictures_and_switch(runtime, monkeypatch, viewport):
    s, c = runtime
    auth = login(s, c, "admin", ["default"])
    monkeypatch.setattr(s, "storage", lambda: SimpleNamespace(presign=lambda *a, **k: PICTURE))
    monkeypatch.setattr(s, "attachment_key", lambda *parts: "/".join(parts))
    drawn = c.post("/v1/tasks", headers=auth, json=dict(prompt=SITE, project="default")).json()
    code = c.post("/v1/tasks", headers=auth, json=dict(prompt=SITE, project="default", task_type="coding")).json()
    finished_with_picture(s, drawn["id"])
    hooks = [(PICTURE, lambda r: r.fulfill(body=png(), content_type="image/png"))]
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, viewport, hooks)
        try:
            def shown(box):
                img = page.locator(box + " .att a.pv img")
                expect(img).to_be_visible()
                img.scroll_into_view_if_needed()
                page.wait_for_function("e => e.complete && e.naturalWidth === 8", arg=img.element_handle())
                # The workbench drawer is visible while it is still sliding in.
                img.evaluate("e => Promise.all((e.closest('.wbDrawer')?.getAnimations() || []).map(a => a.finished))")
                inside(page, img, viewport)

            row = page.locator('#bPanel .activityRow[data-id="%s"]' % drawn["id"])
            expect(row).to_be_visible()
            row.click(position={"x": 4, "y": 4})
            shown("#tdOutputs")                                              # 任务详情
            expect(page.locator("#tdRun")).to_contain_text("已识别为图像")
            expect(page.locator("#tdNext").get_by_role("button", name="改为编程", exact=True)).to_be_visible()
            shoot(page, "detail", viewport)
            fits(page, viewport)
            page.click("#tdRaw")                                             # 原始记录
            shown("#dOutBox")
            expect(page.locator("#dMeta")).to_contain_text("已识别为图像")
            page.click("#dClose")
            page.click("#tdClose")
            # a queued coding order -> 改为图像: another order opens, the first is still queued
            page.locator('#bPanel .activityRow[data-id="%s"]' % code["id"]).click(position={"x": 4, "y": 4})
            page.locator("#tdNext").get_by_role("button", name="改为图像", exact=True).click()
            expect(page.locator("dialog:modal #askText")).to_have_text(
                "沿用原内容和附件，原任务继续运行。\n第三方媒体通道按量计费。")
            page.locator("dialog:modal").get_by_role("button", name="提交", exact=True).click()
            expect(page.locator("#tdRun")).to_contain_text("图像（指定）")
            rows = s.db.all("SELECT id, status, task_type FROM tasks ORDER BY rowid")
            assert [(r["status"], r["task_type"]) for r in rows[1:]] == [("queued", "coding"), ("queued", "design")]
            fits(page, viewport)
            assert not errors
        finally:
            browser.close()
