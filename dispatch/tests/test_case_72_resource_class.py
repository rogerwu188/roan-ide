"""资源等级 (heavy / light), per-machine heavy limit, dispatch skips heavy when the limit is full.

Run: python -m pytest tests/test_case_72_resource_class.py
"""
import json
import re
from pathlib import Path

import pytest

from server import app as server
from server import slots
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
HTML = chinese((ROOT / "server" / "static" / "admin.html").read_text())


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-72")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    db = server.DB(str(tmp_path / "std72.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','host-1','["claude_code","codex"]','["attachments","prep","slots"]','online',10,?)""",
           server.now())
    yield db.one("SELECT * FROM workers WHERE id='w'")
    db.conn.close()


def submit(**kw):
    kw.setdefault("prompt", "x")
    return server.op_submit(server.TaskIn(**kw), {"via": "key", "role": "admin"})


def lease(w):
    return server.try_lease(w)


# ---------------------------------------------------------------- classification

def test_classify_explicit_keyword_and_default(runtime):
    w = runtime
    # explicit heavy wins even with a light-looking prompt
    a = submit(title="整理文档", prompt="随便写写", resource_class="heavy")
    assert (a["resource_class"], a["resource_class_from"]) == ("heavy", "explicit")
    assert a["created"] and lease(w)["id"] == a["id"]

    # explicit light wins over a keyword
    b = submit(title="playwright 截图", prompt="browser test", resource_class="light")
    assert (b["resource_class"], b["resource_class_from"]) == ("light", "explicit")
    assert lease(w)["id"] == b["id"]

    # rules v5 (维护者 2026-12-19): these old keyword cases (a word in the title, E2E, Playwright, 转码, 录屏,
    # 截图) are light now; the title is never read and only five explicit actions in the prompt are heavy
    for title, prompt in (("跑 E2E", "x"), ("x", "用 Playwright 打开页面"), ("x", "ffmpeg 转码"),
                          ("出片", "x"), ("x", "录屏一下"), ("x", "无头 Chrome 截图")):
        t = submit(title=title, prompt=prompt)
        assert (t["resource_class"], t["resource_class_from"]) == ("light", "default"), (title, prompt, t)
    # the five heavy actions in the prompt, case-insensitive
    for title, prompt in (("x", "跑全量测试"), ("x", "Run the FULL test suite"), ("x", "执行构建"),
                          ("x", "打盒子包"), ("x", "出片"), ("x", "完整克隆仓库")):
        t = submit(title=title, prompt=prompt)
        assert (t["resource_class"], t["resource_class_from"]) == ("heavy", "keyword"), (title, prompt, t)

    # default is light
    c = submit(title="修个拼写", prompt="只看代码")
    assert (c["resource_class"], c["resource_class_from"]) == ("light", "default")

    # stored in the task record and included in the accepted receipt
    row = server.db.one("SELECT resource_class, resource_class_from FROM tasks WHERE id=?", a["id"])
    assert (row["resource_class"], row["resource_class_from"]) == ("heavy", "explicit")
    receipt = json.loads(server.db.one("SELECT payload FROM receipts WHERE task_id=? AND type='accepted'",
                                       a["id"])["payload"])
    assert (receipt["resource_class"], receipt["resource_class_from"]) == ("heavy", "explicit")

    # invalid explicit value is refused
    with pytest.raises(server.HTTPException) as exc:
        submit(resource_class="giant")
    assert exc.value.detail["error_code"] == "BAD_RESOURCE_CLASS"


def test_old_call_without_new_field_unchanged(runtime):
    t = submit(title="普通编程", prompt="改一行代码")
    assert t["resource_class"] == "light" and t["resource_class_from"] == "default"
    assert t["queue_position"] == 1 and t["expect"] == "任意可用机器"
    assert lease(runtime)["id"] == t["id"]


def test_upgrade_only_promotes_unclaimed_automatic_code_changes(runtime, tmp_path):
    ids = [submit()["id"] for _ in range(6)]
    for tid, status, source, changes in zip(
            ids, ("queued", "leased", "running", "queued", "queued", "queued"),
            ("default", "default", "default", "explicit", "default", "default"), (1, 1, 1, 1, 0, 1)):
        server.db.run("""UPDATE tasks SET status=?,task_type='coding',repo='sample/repo',push='1',
                         require_changes=?,resource_class_from=? WHERE id=?""", status, changes, source, tid)
    server.db.run("UPDATE tasks SET internal_job='merge_check' WHERE id=?", ids[-1])
    server.op_set_machine_heavy_limit("host-1", 2)
    reopened = server.DB(str(tmp_path / "std72.db"))
    try:
        rows = [reopened.one("SELECT * FROM tasks WHERE id=?", tid) for tid in ids]
        assert (rows[0]["resource_class"], rows[0]["resource_class_from"]) == ("heavy", "code_change")
        assert all(row["resource_class"] == "light" for row in rows[1:])
        assert [row["status"] for row in rows[1:3]] == ["leased", "running"]
        assert reopened.one("SELECT heavy_limit FROM machine_heavy_limit WHERE host='host-1'")["heavy_limit"] == 2
    finally:
        reopened.conn.close()


# ---------------------------------------------------------------- heavy limit dispatch

def test_heavy_full_skips_heavy_and_leases_light(runtime):
    w = runtime
    assert server.heavy_limit_default() == 3
    for i in range(3):
        t = submit(title=f"heavy {i}", resource_class="heavy")
        assert lease(w)["id"] == t["id"], i
    waiting_heavy = submit(title="heavy waiting", resource_class="heavy")
    light = submit(title="light", prompt="只读查询")

    # the heavy head of the queue is skipped; the light order still goes out
    got = lease(w)
    assert got["id"] == light["id"], got
    # the heavy order shows why it waits, in the task list and in its status
    listed = {t["id"]: t for t in server.op_list_tasks(status="queued", kind="run")["tasks"]}
    h = listed[waiting_heavy["id"]]
    assert h["wait_reason"] == "heavy_limit"
    assert h["wait_reason_text"] == "高负载任务名额已满（3/3）"
    assert server.op_status(waiting_heavy["id"])["wait_reason_text"] == "高负载任务名额已满（3/3）"

    # finishing one heavy frees a heavy place
    leased = server.db.all("SELECT id FROM tasks WHERE worker_id=? AND status='leased' AND resource_class='heavy'", w["id"])
    server.db.run("UPDATE tasks SET status='succeeded' WHERE id=?", leased[0]["id"])
    assert lease(w)["id"] == waiting_heavy["id"]


def test_global_default_and_per_machine_override(runtime):
    w = runtime
    # global default changes machines without an override
    assert server.op_set_heavy_limit(2)["heavy_limit"] == 2
    assert server.host_heavy_limit("host-1") == 2
    t1 = submit(title="h1", resource_class="heavy")
    assert lease(w)["id"] == t1["id"]
    t2 = submit(title="h2", resource_class="heavy")
    assert lease(w)["id"] == t2["id"]
    h3 = submit(title="h3", resource_class="heavy")
    light = submit(title="l1", prompt="读文档")
    assert lease(w)["id"] == light["id"]
    pending = next(t for t in server.op_list_tasks(status="queued", kind="run")["tasks"] if t["id"] == h3["id"])
    assert pending["wait_reason"] == "heavy_limit"
    assert pending["wait_reason_text"] == "高负载任务名额已满（2/2）"

    # per-machine override wins over the global default, and shows in the terminal pool map
    assert server.op_set_machine_heavy_limit("host-1", 4)["heavy_limit"] == 4
    assert server.host_heavy_limit("host-1") == 4
    assert lease(w)["id"] == h3["id"]
    s = server.op_slots()
    m = next(x for x in s["machines"] if x["host"] == "host-1")
    assert (m["heavy_running"], m["heavy_limit"], m["heavy_limit_override"]) == (3, 4, 4)
    assert s["heavy_limit_default"] == 2
    # clearing the override falls back to the global default
    assert server.op_set_machine_heavy_limit("host-1", None)["heavy_limit"] == 2

    # invalid values are refused
    with pytest.raises(server.HTTPException) as exc:
        server.op_set_heavy_limit("x")
    assert exc.value.detail["error_code"] == "BAD_HEAVY_LIMIT"
    with pytest.raises(server.HTTPException) as exc:
        server.op_set_machine_heavy_limit("host-1", -1)
    assert exc.value.detail["error_code"] == "BAD_HEAVY_LIMIT"


def test_page_has_heavy_settings_and_machine_display():
    for s in ("每台终端上限", "高负载任务", "/v1/settings/heavy-limit", "/heavy-limit", "高负载任务已达上限（${capacity[1]}/${capacity[2]}）",
              "function editHeavyLimit", "function loadHeavyLimit"):
        assert s in HTML, s
    # Check the machine's heavy limit display independently of price placeholders.
    panel = HTML[HTML.index("function machinePanel("):HTML.index("function renderSlots(")]
    assert "—" not in panel and 'metric("高负载任务", heavy + "/" + limit' in panel
    m = re.search(r"const REFRESH_MS = (\d+)", HTML)
    assert m and int(m.group(1)) <= 5000
