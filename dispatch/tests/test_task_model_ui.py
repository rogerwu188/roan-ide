"""The model submitted by a connected tool is available in task detail."""
import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import create, login, runtime  # noqa: F401
from test_wb_layout1 import LAPTOP, PHONE, no_overflow, open_bench

WORKER = {"Authorization": "Bearer test-worker-model"}


@pytest.mark.parametrize("viewport", [LAPTOP, PHONE], ids=["1280x590", "390x844"])
def test_model_in_detail(runtime, monkeypatch, viewport):
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-worker-model")
    assert c.post("/w/register", headers=WORKER, json=dict(host="synthetic", name="w", max_concurrency=1,
                  adapters=["claude_code", "codex"], features=["task_model_v1"])).is_success
    admin = login(s, c, "admin", [])
    key = create(c, "模型演示")["name"]
    response = c.post("/v1/tasks", headers=admin, json=dict(
        project=key, prompt="检查模型", model="gpt-6.3-astra"))
    assert response.is_success, response.text
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, admin, viewport, project=key)
        try:
            no_overflow(page)
            page.locator("#bPanel .activityRow", has_text="检查模型").click()
            expect(page.locator("#tdRun")).to_contain_text("Codex")
            row = s.db.one("SELECT adapter, task_model FROM tasks WHERE id=?", response.json()["id"])
            assert (row["adapter"], row["task_model"]) == ("codex", "gpt-6.3-astra")
            assert not errors, errors
        finally:
            browser.close()
