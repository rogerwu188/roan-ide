"""工位 (slots per machine and executor), project reserves (保底), the 工位图, machines named by themselves.

  .venv/bin/python tests/test_case_27_slots.py        (or: python -m pytest tests/test_case_27_slots.py)

Server (needs fastapi; skipped where it is not installed):
  - slots per machine x executor: Claude Code and Codex counted apart (an order takes a slot of the executor it
    runs on); 0 slots = that executor takes no order there; a worker that follows slots gets them back on
    register / heartbeat (slots, slot_total), an older worker keeps its own max_concurrency
  - 保底内优先: a free slot goes first to a project still under its reserve; Example Project's unused reserve is kept
  - 空闲可借超出保底: above Example Project's reserve, free slots are borrowed over a project's own reserve
  - 都超保底时按先后: everyone at or over reserve -> queue order
  - 不打断在跑单: lowering a machine's slots under what runs there stops nothing; no new order until below
  - 保底总和超过工位 409 (with what is still available); a machine going offline later is no error, only
    reserved_over on the page
  - 钉机单不被抢走: a pinned order and a project session's order wait for their own machine
  - GET /v1/slots: the 工位图 in one read; a caller limited to a project sees other projects' cells only as
    「其他项目占用」; a machine is named 「编号# 电脑名」 with 「型号 · 系统」 under it; old workers: their host
Pure (always run): the ordering, the 409 arithmetic, the cells, machine identity and resources as the worker
reads them (fake commands and files, nothing of this machine), how /admin names and draws a machine, the
worker taking the server's slot count, and the page itself.
"""
import os
import re
import sys
import tempfile
from pathlib import Path
from page_source import chinese

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from common import machine  # noqa: E402
from server import slots  # noqa: E402

HTML = chinese((ROOT / "server" / "static" / "admin.html").read_text())


def T(tid, project=None, priority=5, created="2026-12-13T00:00:00.000000Z"):
    return {"id": tid, "project": project, "priority": priority, "created_at": created}


def ts(n: int) -> str:
    return f"2026-12-13T00:00:{n:02d}.000000Z"


# ---------------------------------------------------------------- pure rules

def test_order_reserve_first() -> None:
    """保底内优先, then (as before) priority and queue order; 都超保底时按先后."""
    q = [T("r2", "roan", created=ts(1)), T("r3", "roan", created=ts(2)), T("d1", None, created=ts(3)),
         T("x1", "redalert", created=ts(4))]
    reserved = {"roan": 1, "default": 1, "redalert": 1}
    got = [t["id"] for t in slots.order_candidates(q, {"roan": 1}, reserved)]
    assert got == ["d1", "x1", "r2", "r3"], got           # roan is at its reserve: the others first
    got = [t["id"] for t in slots.order_candidates(q, {"roan": 1, "default": 1, "redalert": 2}, reserved)]
    assert got == ["r2", "r3", "d1", "x1"], got           # everyone at or over reserve: queue order
    got = [t["id"] for t in slots.order_candidates(q, {}, reserved)]
    assert got == ["r2", "r3", "d1", "x1"], got           # everyone under reserve: queue order
    # a project with no row has the default reserve (1); the higher priority goes first inside one tier
    q2 = [T("a", "new", priority=5, created=ts(1)), T("b", "new", priority=1, created=ts(2))]
    assert [t["id"] for t in slots.order_candidates(q2, {}, {})] == ["b", "a"]
    assert slots.under_reserve("new", {}, {}) and not slots.under_reserve("new", {"new": 1}, {})
    print("order: under reserve first, then priority / queue order; all over reserve -> queue order")


def test_reserved_409() -> None:
    assert slots.check_reserved(7, 15, 8) is None
    err = slots.check_reserved(8, 15, 8)
    assert err["error_code"] == "RESERVED_OVER_TOTAL" and err["available"] == 7 and err["total"] == 15, err
    assert slots.check_reserved(1, 0, 3)["available"] == 0
    assert slots.reserved_room(10, 12) == 0
    for bad in (-1, 1.5, "3", True, None):
        assert not slots.valid_count(bad, 50), bad
    assert slots.valid_count(0, 50) and slots.valid_count(50, 50) and not slots.valid_count(51, 50)
    print("409: over the total -> RESERVED_OVER_TOTAL with what is still available")


def test_initial_values() -> None:
    f"""补充2: {0:d}# Codex 5; {1:d}#/{2:d}#/{3:d}# Claude 5 + Codex 5 = 35 with the default of 5 per installed executor."""
    assert slots.SLOTS_DEFAULT == 5
    assert slots.SLOTS_DEFAULT * 1 + 3 * slots.SLOTS_DEFAULT * 2 == 35
    assert slots.INITIAL_RESERVED == {"roan": 18, "redalert": 10, "default": 7}
    assert sum(slots.INITIAL_RESERVED.values()) == 35 and slots.RESERVED_DEFAULT == 1


def test_cells() -> None:
    a, b = {"id": "t1"}, {"id": "t2"}
    c = slots.cells(3, [a], True, True, True)
    assert [x["state"] for x in c] == ["busy", "idle", "idle"] and c[0]["task"] is a
    c = slots.cells(2, [a], True, False, True)            # out of quota: the running one stays, the rest hatched
    assert [x["state"] for x in c] == ["busy", "na"] and c[1]["why"] == "额度已用完"
    c = slots.cells(5, [], False, False, True)            # not installed
    assert [x["state"] for x in c] == ["na"] * 5 and c[0]["why"] == "未安装"
    c = slots.cells(1, [a, b], True, True, True)           # more running than slots (lowered / an old worker)
    assert [x["state"] for x in c] == ["busy", "busy"]
    assert [x["state"] for x in slots.cells(2, [], True, True, False)] == ["off", "off"]
    assert slots.cells(0, [], True, True, True) == []
    print("cells: busy / idle / hatched (quota, not installed) / off; over the count shown, never hidden")


def test_colors_and_resources() -> None:
    assert slots.project_color("roan") == slots.project_color("roan") and slots.project_color("roan") in slots.PALETTE
    assert len({slots.project_color(p) for p in ("roan", "redalert", "default")}) >= 2
    assert slots.OTHER_COLOR not in slots.PALETTE
    assert slots.resource_warnings(8000, 2047) == ["disk"]
    assert slots.resource_warnings(8000, 2048) == slots.resource_warnings(8000, 2049) == []
    assert slots.resource_warnings(1000, 50 * 1024) == []   # memory is never a warning
    assert slots.resource_warnings(None, None) == [] and slots.resource_warnings(4096, 20480) == []


# ---------------------------------------------------------------- what the machine says about itself

def fake_run(answers: dict):
    calls = []

    def run(cmd):
        calls.append(cmd)
        return answers.get(" ".join(cmd), "")
    run.calls = calls
    return run


def test_identity_mac() -> None:
    run = fake_run({"scutil --get ComputerName": "Maintainer 的 MacBook Air\n", "sysctl -n hw.model": "MacBookAir10,1"})
    got = machine.read_identity("Darwin", run=run, read=lambda p: "", hostname=lambda: "x")
    assert got == {"os": "macos", "name": "Maintainer 的 MacBook Air", "model": "MacBookAir10,1"}, got
    assert ["scutil", "--get", "ComputerName"] in run.calls and ["sysctl", "-n", "hw.model"] in run.calls
    got = machine.read_identity("Darwin", run=fake_run({}), read=lambda p: "")    # nothing readable: empty, no error
    assert got == {"os": "macos", "name": None, "model": None}, got


def test_identity_linux() -> None:
    files = {"/sys/devices/virtual/dmi/id/product_name": "NUC11TNHi5\n"}
    got = machine.read_identity("Linux", run=fake_run({}), read=lambda p: files.get(p, ""), hostname=lambda: "mini-3")
    assert got == {"os": "linux", "name": "mini-3", "model": "NUC11TNHi5"}, got
    for junk in ("To Be Filled By O.E.M.", "Default string", "System Product Name", ""):
        got = machine.read_identity("Linux", run=fake_run({}), read=lambda p, j=junk: j, hostname=lambda: "mini-3")
        assert got["model"] is None, junk

    def boom():
        raise OSError("no name")
    assert machine.read_identity("Linux", run=fake_run({}), read=lambda p: "", hostname=boom)["name"] is None
    print("identity: macOS scutil ComputerName + sysctl hw.model; Linux hostname + DMI product_name; junk / unreadable -> empty")


def test_resources() -> None:
    meminfo = "MemTotal:       16314948 kB\nMemFree:         1000000 kB\nMemAvailable:    8157474 kB\n"
    got = machine.read_resources(tempfile.gettempdir(), "Linux", run=fake_run({}), read=lambda p: meminfo)
    assert got["mem_total_mb"] == 15932 and got["mem_avail_mb"] == 7966, got
    assert isinstance(got["disk_free_mb"], int) and got["disk_total_mb"] >= got["disk_free_mb"]
    vm = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:                               10000.\n"
          "Pages active:                            200000.\nPages inactive:                           50000.\n"
          "Pages speculative:                         4000.\nPages purgeable:                           2000.\n")
    got = machine.read_resources("/no/such/dir/for/std27", "Darwin",
                                 run=fake_run({"sysctl -n hw.memsize": "17179869184", "vm_stat": vm}), read=lambda p: "")
    assert got["mem_total_mb"] == 16384 and got["mem_avail_mb"] == (66000 * 16384) >> 20, got
    assert got["disk_free_mb"] is not None   # the nearest directory that exists
    got = machine.read_resources(tempfile.gettempdir(), "Darwin", run=fake_run({}), read=lambda p: "")
    assert got["mem_total_mb"] is None and got["mem_avail_mb"] is None
    print("resources: free memory (MemAvailable / vm_stat) and free disk of the work root, in MB")


def test_clean_report() -> None:
    r = machine.clean_report({"os": "macos", "name": "<b>Maintainer</b>\x00 的 Mac", "model": "x" * 200, "mem_avail_mb": 512,
                              "disk_free_mb": -1, "mem_total_mb": True, "token": "sk-not-real", "serial": "C02XXX"})
    assert r["name"] == "b Maintainer /b 的 Mac" and len(r["model"]) == machine.MODEL_MAX, r
    assert r["mem_avail_mb"] == 512 and r["disk_free_mb"] is None and r["mem_total_mb"] is None
    assert "token" not in r and "serial" not in r
    assert machine.clean_report("junk") == {} and machine.clean_report({"os": "../etc"})["os"] is None


def test_describe() -> None:
    d = machine.describe({"os": "macos", "name": "Maintainer 的 MacBook Air", "model": "MacBookAir10,1"}, "laptop.example.org", 0)
    assert d["title"] == f"{0:d}# Maintainer 的 MacBook Air" and d["sub"] == "MacBook Air · macOS", d
    assert d["kind"] == "laptop" and d["icon"] == "ti-device-laptop"
    d = machine.describe({"os": "macos", "name": "办公室 mini", "model": "Mac14,3"}, "h", 2, note="管理员备注")
    assert d["kind"] == "desktop" and d["icon"] == "ti-device-desktop" and d["model_label"] == "Mac mini"
    assert d["title"] == f"{2:d}# 办公室 mini" and d["sub"] == "Mac mini · macOS · 管理员备注", d   # the note never replaces the name
    d = machine.describe({"os": "macos", "name": "Studio", "model": "Mac14,15"}, "h", 1)
    assert d["kind"] == "laptop" and d["model_label"] == "MacBook Air"
    d = machine.describe({"os": "linux", "name": "mini-3", "model": "NUC11TNHi5"}, "mini-3", 3)
    assert d["kind"] == "server" and d["icon"] == "ti-server" and d["sub"] == "NUC11TNHi5 · Linux", d
    d = machine.describe(None, "example-MacBook-Pro.local", None, note="旧备注")         # an old worker: its host
    assert d["title"] == "未编号 example-MacBook-Pro.local" and d["kind"] == "laptop" and d["reported_name"] is None, d
    assert d["sub"].endswith("旧备注")
    d = machine.describe({}, "box-b", 5)
    assert d["title"] == "5# box-b" and d["kind"] == "server" and d["sub"] == ""
    print("describe: 「编号# 电脑名」, 「型号 · 系统 · 备注」, laptop / desktop / server icons; no report: the host")


def test_worker_takes_server_slots() -> None:
    """补充1: slot_total from the server replaces the local setting; without it (older server) nothing changes."""
    try:
        import httpx  # noqa: F401
    except ImportError:
        import pytest
        pytest.skip("httpx not installed")
    os.environ.setdefault("AGENT_RUNTIME_ENV_FILE", str(Path(tempfile.mkdtemp(prefix="ar-std27-env-")) / "none.env"))
    from worker import main as wm
    assert wm.concurrency_from({"slot_total": 10, "slots": {"claude_code": 5, "codex": 5}}, 2, 2) == 10
    assert wm.concurrency_from({"ok": True}, 2, 2) == 2              # an older server says nothing
    assert wm.concurrency_from({"ok": True}, 2, 7) == 7              # keeps the last number the server gave
    assert wm.concurrency_from({"slot_total": 0}, 2, 5) == 1         # 0: the server hands out nothing; one poll stays open
    for bad in (True, -1, "9", None, 10 ** 6):
        assert wm.concurrency_from({"slot_total": bad}, 3, 3) == 3, bad
    assert wm.concurrency_from(None, 2, 0) == 2

    import asyncio
    from unittest.mock import AsyncMock, Mock

    w = wm.Worker.__new__(wm.Worker)
    w.name, w.host, w.adapters, w.url = "n", "h", ["codex"], "https://worker.invalid"
    w.local_concurrency = w.max_concurrency = 2
    w.code_report = w.runtime_report = w.onboard_report = lambda: {}
    report = {"machine": {"disk_free_mb": 12345}}
    w.machine_report = AsyncMock(return_value=report)
    w.note_package = w.note_onboard = lambda reply: None
    w.note_slots = Mock(wraps=w.note_slots)
    w.backoff = Mock()
    w.backoff.wait = AsyncMock(side_effect=AssertionError("unexpected registration retry"))
    reply = {"worker_id": "h:n", "slot_total": 5, "slots": {"codex": 5}}
    w.post = AsyncMock(return_value=httpx.Response(200, json=reply, request=httpx.Request("POST", w.url)))
    asyncio.run(w.register())

    w.post.assert_awaited_once()
    path, body = w.post.await_args.args
    assert path == "/w/register" and body["max_concurrency"] == 2
    assert isinstance(body["features"], list)
    assert {"attachments", "output_recovery", "prep", "subdir", "capabilities",
            "slots", "idle_upgrade", "progress_notes"} <= set(body["features"])
    w.machine_report.assert_awaited_once_with()
    assert body["machine"] == report["machine"]
    w.note_slots.assert_called_once_with(reply)
    assert w.max_concurrency == 5
    print("worker: runs slot_total at once when the server says so; otherwise its own AGENT_RUNTIME_MAX_CONCURRENCY")


# ---------------------------------------------------------------- the page

def js_balanced(js: str) -> bool:
    """Brackets balance outside strings and comments (a rough guard; regex literals here are balanced)."""
    stack, i, n, pairs = [], 0, len(js), {")": "(", "]": "[", "}": "{"}
    while i < n:
        ch = js[i]
        if ch in "\"'`":
            q, i = ch, i + 1
            while i < n and js[i] != q:
                i += 2 if js[i] == "\\" else 1
        elif js.startswith("//", i) and (i == 0 or js[i - 1] not in ":\\"):
            i = js.find("\n", i)
            i = n if i < 0 else i
        elif js.startswith("/*", i):
            i = js.find("*/", i) + 1
        elif ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack.pop() != pairs[ch]:
                return False
        i += 1
    return not stack


def test_queue_guidance() -> None:
    assert "请加工位或加机器" not in HTML and "单子在等空工位" not in HTML
    assert "超过 30 分钟时通知管理员" in HTML
    assert "groups.reduce((n, g) => n + g.count, 0) !== s.queued" in HTML and "排队原因暂不可用" in HTML


def test_page() -> None:
    page = HTML
    dev = page.split('<div class="page" data-page="devices" hidden>', 1)[1].split('<div class="page"', 1)[0]
    assert dev.index('id="slotCard"') < dev.index('id="devCard"'), "the 工位图 is on top of 设备"
    ov = page.split('<div class="page" data-page="overview" hidden>', 1)[1].split('<div class="page"', 1)[0]
    assert 'id="ovReserve"' in ov and 'id="ovMachines"' in ov
    assert 'id="poolProjects"' in dev and 'id="slotRules"' in dev
    assert '$("#poolProjects").open = true; $("#slotRules").open = true;' in page
    for s in ('"/v1/slots"', "ti-device-laptop", "ti-device-desktop", "ti-server", "其他项目占用", "工位规则",
              "仅管理员可编辑工位分配", "在线共享工位组成", "公共池", "预留工位", "其余空闲工位按排队顺序借用", "优先分配",
              "会话绑定终端，空闲时不占用工位", "超过 30 分钟时通知管理员", "预留工位超过在线工位", "最长等待",
              '"/v1/projects/" + encodeURIComponent(p.name) + "/reserved"', "function machineName", "function renderSlots",
              'data-tip="slotmap"', '{ t: "预留工位", tip: "reserve" }', '"data-tip": x.tip', "rsess:", "rslot:", "rpool:", "rqueue:", "p.running), num(", "p.reserved_slots), num(", "预留工位 ${reserveText(p, s)}",
              "onclick: () => openDetail(t.id)", "repeating-linear-gradient", "可用内存 ", "剩余磁盘 ", "剩余 ${diskGB(c.free_bytes)}",
              'el("span", { class: "qterm" }, el("b", {}, x.t), el("button", { type: "button", class: "q"'):   # a rule's term and its ? stay together
        assert s in page, s
    m = re.search(r"const REFRESH_MS = (\d+)", page)
    assert m and int(m.group(1)) <= 5000, "the 工位图 is redrawn at least every 5 s"
    js = page.split("<script>", 1)[1].split("</script>", 1)[0]
    # the an earlier change parts of the script (the rough check is not made for the regex literals elsewhere in the page)
    for a, b in (("// example-change 补充4: 「编号#", "// 订阅「订阅 剩"), ("// ---- example-change 工位图", "// ---- sessions (example-change)")):
        part = js[js.index(a):js.index(b)]
        assert js_balanced(part), f"unbalanced brackets in {a}"
    # Keep the slot map's style contract independent of unrelated panels on the same page.
    slot_css = page[page.index("/* example-change 工位图"):page.index("#guide {")]
    assert set(re.findall(r"font-size:\s*(\d+)px", slot_css)) <= {"12", "13", "14", "16", "20", "22"}
    assert "box-shadow" not in slot_css and "—" not in slot_css
    assert "m.slot_available" in js and "g.available" in js
    # memory is only a neutral figure; no memory alert, no memory pressure text
    assert "内存告急" not in page and "内存紧张" not in page and 'warn.has("mem")' not in page
    # 项目负责人: the cells of other projects come masked from the server; the page draws them grey, no title
    assert 'if (t.other) return el("span", { class: "slot busy other"' in page
    print("page: 工位图 on top of 设备 (rules, four numbers, legend, rows, projects), rules linked from 概览, icons, 5 s")


# ---------------------------------------------------------------- the server

def test_server() -> None:
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        import pytest
        pytest.skip("fastapi not installed: the server part runs where requirements.txt is installed")
    tmp = Path(tempfile.mkdtemp(prefix="ar-std27-"))
    os.environ["AGENT_RUNTIME_DB"] = str(tmp / "t.db")
    os.environ.setdefault("AGENT_RUNTIME_API_KEY", "admin-key-for-std27")
    os.environ.setdefault("AGENT_RUNTIME_ENV_FILE", str(tmp / "none.env"))
    from common import config
    from server import app as appmod
    from sources_util import previous_order
    KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
    FEATS = ["attachments", "prep", "subdir", "slots"]

    def ec(r):
        return r.json().get("error_code")

    with TestClient(appmod.app) as c:
        def add(name, host, adapters, num=None, feats=FEATS, maxc=2, mach=None):
            code = c.post("/v1/enroll", headers=KEY, json={"num": num} if num is not None else {}).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
            h = {"Authorization": "Bearer " + tok}
            r = c.post("/w/register", headers=h, json={"name": name, "host": host, "adapters": adapters,
                                                       "max_concurrency": maxc, "features": feats}
                       | ({"machine": mach} if mach else {}))
            assert r.status_code == 200, r.text
            return r.json()["worker_id"], h, r.json()

        def lease(w):
            return c.post("/w/lease?wait=0", headers=w[1], json={"worker_id": w[0]}).json()["task"]

        def done(w, t):
            r = c.post(f"/w/tasks/{t['id']}/complete", headers=w[1], json={"worker_id": w[0], "status": "succeeded"})
            assert r.status_code == 200, r.text

        def beat(w, **kw):
            r = c.post("/w/heartbeat", headers=w[1], json={"worker_id": w[0]} | kw)
            assert r.status_code == 200, r.text
            return r.json()

        def submit(h=KEY, **kw):
            r = c.post("/v1/tasks", headers=h, json={"prompt": "x"} | kw)
            assert r.status_code == 201, r.text
            return r.json()

        def set_slots(host, adapter, n, status=200):
            r = c.put(f"/v1/slots/{host}/{adapter}", headers=KEY, json={"slots": n})
            assert r.status_code == status, r.text
            return r.json()

        def reserve(p, n, status=200):
            r = c.put(f"/v1/projects/{p}/reserved", headers=KEY, json={"reserved_slots": n})
            assert r.status_code == status, r.text
            return r.json()

        def smap(h=KEY):
            r = c.get("/v1/slots", headers=h)
            assert r.status_code == 200, r.text
            return r.json()

        def row(s, host):
            return next(m for m in s["machines"] if m["host"] == host)

        def group(s, host, adapter):
            return next(g for g in row(s, host)["groups"] if g["adapter"] == adapter)

        # -- machines: slots per executor, the machine's own name, register / heartbeat replies
        mac = {"os": "macos", "name": "Maintainer 的 MacBook Air", "model": "MacBookAir10,1", "mem_avail_mb": 6000,
               "mem_total_mb": 16384, "disk_free_mb": 8 * 1024, "disk_total_mb": 500 * 1024}
        A = add("w1", "mac-a", ["claude_code", "codex"], num=1, mach=mac)
        B = add("w1", "box-b", ["codex"], num=0, mach={"os": "linux", "name": "box-b", "model": "Default string"})
        assert A[2]["slots"] == {"claude_code": 5, "codex": 5} and A[2]["slot_total"] == 10, A[2]
        assert B[2]["slots"] == {"codex": 5} and B[2]["slot_total"] == 5
        hb = beat(A)
        assert hb["ok"] and hb["slot_total"] == 10 and "package" in hb
        s = smap()
        assert s["total"] == 15 and s["by_adapter"] == {"claude_code": 5, "codex": 10}, (s["total"], s["by_adapter"])
        assert [m["host"] for m in s["machines"]] == ["box-b", "mac-a"]          # 示例工位, 示例工位
        ma = row(s, "mac-a")["machine"]
        assert ma["title"] == f"{1:d}# Maintainer 的 MacBook Air" and ma["sub"] == "MacBook Air · macOS" and ma["icon"] == "ti-device-laptop"
        assert ma["resource_warn"] == [] and ma["disk_free_mb"] == 8192
        mb = row(s, "box-b")["machine"]
        assert mb["title"] == f"{0:d}# box-b" and mb["icon"] == "ti-server" and mb["model_label"] is None   # junk DMI dropped
        g = group(s, "box-b", "claude_code")
        assert not g["installed"] and [x["state"] for x in g["cells"]] == ["na"] * 5 and g["cells"][0]["why"] == "未安装"
        assert [x["state"] for x in group(s, "mac-a", "codex")["cells"]] == ["idle"] * 5
        w = {x["id"]: x for x in c.get("/v1/workers", headers=KEY).json()["workers"]}[A[0]]
        assert w["machine"]["title"] == f"{1:d}# Maintainer 的 MacBook Air" and w["slot_total"] == 10 and w["slot_aware"]
        assert {x["adapter"]: x["slots"] for x in w["slots"]} == {"claude_code": 5, "codex": 5}
        c.patch("/v1/machines/mac-a", headers=KEY, json={"note": "前台那台"})
        assert row(smap(), "mac-a")["machine"]["sub"] == "MacBook Air · macOS · 前台那台"            # the note goes under it
        assert row(smap(), "mac-a")["machine"]["title"] == f"{1:d}# Maintainer 的 MacBook Air"
        beat(A, machine=mac | {"name": "新名字", "disk_free_mb": 90 * 1024})
        assert row(smap(), "mac-a")["machine"]["title"] == f"{1:d}# 新名字" and row(smap(), "mac-a")["machine"]["resource_warn"] == []
        print(f"machines: 工位 per executor ({0:d}#: Codex 5; {1:d}#: 5 + 5), its own name, 型号 · 系统 · 备注, disk < 2 GiB amber")

        # -- reserves: defaults, 409 over the total, offline machines only flag it
        projs = {p["name"]: p for p in c.get("/v1/projects", headers=KEY).json()["projects"]}
        assert projs["default"]["reserved_slots"] == 7, projs["default"]
        for p in ("roan", "redalert"):
            assert c.post("/v1/projects", headers=KEY, json={"name": p}).status_code == 201
        projs = {p["name"]: p for p in c.get("/v1/projects", headers=KEY).json()["projects"]}
        assert projs["roan"]["reserved_slots"] == 1 and projs["redalert"]["reserved_slots"] == 1
        reserve("default", 1)
        r = c.put("/v1/projects/roan/reserved", headers=KEY, json={"reserved_slots": 14})   # others 2: 16 > 15
        assert r.status_code == 409 and ec(r) == "RESERVED_OVER_TOTAL" and r.json()["available"] == 13, r.text
        assert r.json()["total"] == 15 and "13" in r.json()["error_msg"]
        assert reserve("roan", 13)["reserved_slots"] == 13
        for bad in (-1, "x", 1.5, None):
            r = c.put("/v1/projects/roan/reserved", headers=KEY, json={"reserved_slots": bad})
            assert r.status_code == 400 and ec(r) == "BAD_RESERVED", (bad, r.text)
        assert c.put("/v1/projects/roan/reserved", json={"reserved_slots": 1}).status_code == 401
        assert c.put("/v1/projects/nope/reserved", headers=KEY, json={"reserved_slots": 1}).status_code == 404
        appmod.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", appmod.now(-7200), B[0])   # box-b goes offline
        s = smap()
        assert s["total"] == 10 and s["reserved_sum"] == 15 and s["reserved_over"], (s["total"], s["reserved_sum"])
        assert all(x["state"] == "off" for g in row(s, "box-b")["groups"] for x in g["cells"])
        assert row(s, "box-b")["online"] is False
        assert c.get("/v1/projects", headers=KEY).status_code == 200                       # no error anywhere
        reserve("roan", 1)                                                                  # 3 <= 10: fine again
        beat(B)
        assert smap()["total"] == 15 and not smap()["reserved_over"]
        print("reserves: default 7 (new projects 1); sum over the online slots -> 409 with what is left; "
              "a machine going offline only flags it")

        # -- one free slot: 保底内优先, 超出 Example Project 保底可借, 都超保底按先后, 不打断
        set_slots("mac-a", "claude_code", 3)
        set_slots("mac-a", "codex", 0)
        set_slots("box-b", "codex", 0)
        assert beat(A)["slot_total"] == 3 and beat(B)["slot_total"] == 0
        assert smap()["total"] == 3
        r1, r2, r3 = (submit(project="roan", title=f"roan {i}") for i in (1, 2, 3))
        d1 = submit(title="default 1")
        assert lease(B) is None                                     # 0 slots: box-b takes nothing
        g1 = lease(A)
        assert g1["id"] == r1["id"], g1                             # everyone under reserve: queue order
        g2 = lease(A)
        assert g2["id"] == d1["id"], (g2["id"], "roan is at its reserve: default's order goes first")
        g3 = lease(A)
        assert g3["id"] == r2["id"], "roan borrows the slot above Example Project's reserve, over its own reserve"
        assert lease(A) is None, "3 slots, 3 running"
        s = smap()
        cells = group(s, "mac-a", "claude_code")["cells"]
        assert [x["state"] for x in cells] == ["busy", "busy", "busy"] and {x["task"]["id"] for x in cells} == {r1["id"], d1["id"], r2["id"]}
        cell = next(x["task"] for x in cells if x["task"]["id"] == r1["id"])
        assert cell["project"] == "roan" and cell["title"] == "roan 1" and cell["color"] == slots.project_color("roan")
        assert s["running"] == 3 and s["queued"] == 1 and s["longest_wait_s"] is not None
        leg = {p["name"]: p for p in s["projects"]}
        assert (leg["roan"]["running"], leg["roan"]["reserved_slots"], leg["roan"]["queued"]) == (2, 1, 1)
        done(A, g2)                                                 # default's slot is Example Project's unused reserve
        borrowed = lease(A)
        assert borrowed["id"] == r3["id"], "idle default reserve may be borrowed"
        appmod.unlease(borrowed["id"], A[0])  # model a disconnected poll before delivery
        x1 = submit(project="redalert", title="red 1")
        d2 = submit(title="default 2")
        g4 = lease(A)
        assert g4["id"] == d2["id"], "default is under reserve: its reserved slot goes to it (red 1 cannot take it)"
        done(A, g1)                                                 # roan still runs roan 2: at its reserve
        g5 = lease(A)
        assert g5["id"] == x1["id"], "redalert is under reserve, roan is at its reserve: red 1 goes first"
        done(A, g4)                                                 # default's slot back to its unused reserve
        borrowed = lease(A)
        assert borrowed["id"] == r3["id"], "idle default reserve may be borrowed"
        appmod.unlease(borrowed["id"], A[0])  # model a disconnected poll before delivery
        d3 = submit(title="default 3")
        g6 = lease(A)
        assert g6["id"] == d3["id"], "default is under reserve, roan is not: default first though roan 3 is older"
        done(A, g5)
        reserve("redalert", 0)                                      # fits: 0 + 1 + 1 <= the 3 slots online
        x2 = submit(project="redalert", title="red 2")              # now everyone waiting is at or over reserve
        g7 = lease(A)
        assert g7["id"] == r3["id"], "all at or over reserve: queue order (roan 3 came before red 2)"
        # 不打断在跑单: lower to 2 under 3 running; all go on, no new order until fewer than 2 run
        set_slots("mac-a", "claude_code", 2)
        assert beat(A)["slot_total"] == 2
        for t in (g3, g6, g7):
            r = c.post(f"/w/tasks/{t['id']}/renew", headers=A[1], json={"worker_id": A[0]})
            assert r.status_code == 200, "a running order was stopped by lowering the slots"
        assert lease(A) is None
        st = group(smap(), "mac-a", "claude_code")
        assert st["slots"] == 2 and st["running"] == 3 and len(st["cells"]) == 3
        done(A, g3)
        assert lease(A) is None, "2 running = 2 slots: still no new order"
        done(A, g7)
        g8 = lease(A)
        assert g8["id"] == x2["id"]
        done(A, g8)
        done(A, g6)
        print("dispatch: under-reserve first; Example Project's unused reserve borrowed; free slots above it borrowed; "
              "all over reserve -> queue order; lowering slots stops nothing and takes nothing new until below")

        # -- Claude Code and Codex counted apart
        set_slots("mac-a", "claude_code", 1)
        set_slots("mac-a", "codex", 1)
        c1 = submit(adapter="claude_code", title="cc 1")
        c2 = submit(adapter="claude_code", title="cc 2", source="admin")
        assert lease(A)["id"] == c1["id"]
        with previous_order(appmod):
            prev = submit(adapter="claude_code")
            assert lease(A) is None
            assert c.post(f"/v1/tasks/{prev['id']}/cancel", headers=KEY).is_success
        named = submit(adapter="claude_code")
        got = lease(A)
        assert (got["id"], got["adapter"]) == (named["id"], "codex")
        done(A, got)
        k1 = submit(adapter="codex", title="codex 1")
        got = lease(A)
        assert got["id"] == k1["id"] and got["adapter"] == "codex", "cc 2 waits for a Claude slot; the Codex slot is its own"
        assert lease(A) is None
        s = smap()
        assert (group(s, "mac-a", "claude_code")["running"], group(s, "mac-a", "codex")["running"]) == (1, 1)
        t = c.get("/v1/tasks", headers=KEY, params={"status": "queued"}).json()["tasks"]
        assert [x["id"] for x in t] == [c2["id"]] and not t[0]["no_executor"], "a full slot is a wait, not 无可用执行器"
        done(A, {"id": c1["id"]})
        assert lease(A)["id"] == c2["id"]
        done(A, {"id": c2["id"]})
        done(A, got)
        print("executors: Claude Code and Codex slots counted and taken apart; a full slot is shown as waiting")

        # -- pinned orders and project sessions stay on their machine
        D = add("w1", "mac-d", ["claude_code"], num=2, mach={"os": "macos", "name": "台式", "model": "Mac14,3"})
        assert D[2]["slot_total"] == 5
        set_slots("mac-a", "claude_code", 1)
        busy = submit(pin_worker=f"{1:d}#", title="pinned busy")
        pinned = submit(pin_worker=f"{1:d}#", title="pinned waits")
        free = submit(title="anyone")
        assert lease(A)["id"] == busy["id"]
        got = lease(D)
        assert got["id"] == free["id"], "mac-d has room but the pinned order is not its to take"
        assert lease(D) is None
        assert c.get(f"/v1/tasks/{pinned['id']}", headers=KEY).json()["status"] == "queued"
        done(D, got)
        done(A, busy)
        assert lease(A)["id"] == pinned["id"]
        done(A, pinned)
        assert c.post("/v1/projects", headers=KEY, json={"name": "psp"}).status_code == 201
        r = c.post("/v1/projects/psp/sessions", headers=KEY, json={"name": "s1", "role": "review", "display_name": "psp-review-1", "worker": A[0], "adapter": "claude_code"})
        assert r.status_code == 201, r.text
        hold = submit(pin_worker=f"{1:d}#", title="fills mac-a")
        step = submit(project="psp", session="s1", title="session step")
        assert lease(A)["id"] == hold["id"]
        assert lease(D) is None, "a project session's step does not move to another machine"
        done(A, hold)
        got = lease(A)
        assert got["id"] == step["id"] and got["session_key"] == "ps:psp/s1"
        done(A, got)
        assert row(smap(), "mac-d")["machine"]["icon"] == "ti-device-desktop"
        print("pinned: a pinned order and a session's step wait for their own machine; others take free slots elsewhere")

        # -- rule 6: a new session goes where more slots are free
        set_slots("mac-a", "claude_code", 5)
        fill = [submit(pin_worker=f"{2:d}#", title=f"d{i}") for i in range(3)]
        for _ in fill:
            assert lease(D)
        r = c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "project": "psp", "session": "auto1", "create_session": True, "role": "review",
                                                  "adapter": "claude_code"})
        assert r.status_code == 201, r.text
        assert appmod.db.one("SELECT worker_id FROM project_sessions WHERE project='psp' AND name='auto1'")["worker_id"] == A[0]
        c.post(f"/v1/tasks/{r.json()['id']}/cancel", headers=KEY)           # its step is not needed further on
        for t in appmod.db.all("SELECT id FROM tasks WHERE worker_id=? AND status IN ('leased','running')", D[0]):
            done(D, t)
        print("sessions: placed on the machine with more free slots")

        # -- an older worker: no slots feature, no machine report -> its own max_concurrency, named by its host
        C = add("old", "old-c", ["claude_code"], feats=["attachments", "prep"], maxc=1)
        assert C[2]["slot_total"] == 5                               # sent anyway; it does not read it
        set_slots("old-c", "claude_code", 0)
        for w in (A, D):
            set_slots(w[0].split(":")[0], "claude_code", 0)
        o1, o2 = submit(title="old 1"), submit(title="old 2")
        got = lease(C)
        assert got and got["id"] == o1["id"], "an older worker keeps its own concurrency (1), whatever the slots say"
        assert lease(C) is None
        s = smap()
        mc = row(s, "old-c")
        assert mc["machine"]["title"] == "未编号 old-c" and mc["machine"]["reported_name"] is None
        assert group(s, "old-c", "claude_code")["running"] == 1
        w = {x["id"]: x for x in c.get("/v1/workers", headers=KEY).json()["workers"]}[C[0]]
        assert w["slot_aware"] is False and w["machine"]["title"] == "未编号 old-c"
        done(C, got)
        assert lease(C)["id"] == o2["id"]
        done(C, {"id": o2["id"]})
        print("old worker: own max_concurrency, named by its host; register / heartbeat replies only gain fields")

        # -- a caller limited to one project: other projects' cells as 其他项目占用, its own rows only
        set_slots("mac-a", "claude_code", 3)
        rk = c.post("/v1/clients", headers=KEY, json={"name": "red-bot", "kind": "submitter", "client": "program",
                                                       "project": "redalert"})
        assert rk.status_code == 201, rk.text
        RK = {"Authorization": "Bearer " + rk.json()["key"]}
        # This check needs both cells on mac-a, even with an idle legacy peer in the pool.
        ro = submit(project="roan", title="secret roan title", pin_worker=A[0])
        rd = submit(RK, title="red visible", pin_worker=A[0])
        g_a, g_b = lease(A), lease(A)
        assert {g_a["id"], g_b["id"]} == {ro["id"], rd["id"]}
        s = smap(RK)
        assert s["scoped"] and [p["name"] for p in s["projects"]] == ["redalert"]
        cells = [x["task"] for x in group(s, "mac-a", "claude_code")["cells"] if x["state"] == "busy"]
        mine = [x for x in cells if not x.get("other")]
        assert len(cells) == 2 and len(mine) == 1 and mine[0]["title"] == "red visible"
        other = next(x for x in cells if x.get("other"))
        assert set(other) == {"other", "color"} and other["color"] == slots.OTHER_COLOR
        blob = str(s)
        for word in ("secret roan title", ro["id"], "前台那台", "mem_avail_mb", "disk_free_mb"):
            assert word not in blob, word
        assert c.put("/v1/slots/mac-a/codex", headers=RK, json={"slots": 9}).status_code == 403
        assert c.put("/v1/projects/redalert/reserved", headers=RK, json={"reserved_slots": 2}).status_code == 403
        full = smap()
        assert not full["scoped"] and {p["name"] for p in full["projects"]} >= {"default", "roan", "redalert"}
        done(A, g_a)
        done(A, g_b)
        print("scoped: other projects' cells grey without titles, only its own projects; no notes, memory or disk")

        # -- admin only, bad values
        assert c.put("/v1/slots/mac-a/codex", json={"slots": 3}).status_code == 401
        set_slots("mac-a", "codex", 51, status=400)
        set_slots("mac-a", "codex", -1, status=400)
        set_slots("nope-host", "codex", 3, status=404)
        assert set_slots("mac-a", "codex", 3)["slots"] == 3
        print("slots: admin only; 0..50; unknown machine 404")

        # -- the waits: longest wait, and the 30-minute flag
        late = submit(pin_worker="old-c:old", title="waits")
        old = appmod.now(-2 * 3600)
        appmod.db.run("UPDATE tasks SET created_at=?, queued_at=? WHERE id=?", old, old, late["id"])
        set_slots("old-c", "claude_code", 0)
        s = smap()
        assert s["long_wait"] and s["longest_wait_s"] >= 7000, (s["long_wait"], s["longest_wait_s"])
        p = {x["name"]: x for x in c.get("/v1/projects", headers=KEY).json()["projects"]}["default"]
        assert p["slot_queued"] >= 1 and p["longest_wait_s"] >= 7000 and p["reserved_slots"] == 1
        c.post(f"/v1/tasks/{late['id']}/cancel", headers=KEY)
        print("waits: longest wait per project and overall; over 30 minutes -> long_wait for the admin")

        # -- the database only gained: tables and a column, nothing renamed
        cols = {r[1] for r in appmod.db.conn.execute("PRAGMA table_info(projects)")}
        assert {"name", "note", "created_at", "archived_at", "reserved_slots"} <= cols
        for t in ("machine_slots", "machine_info"):
            assert appmod.db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", t)
    print("example-change server: ok")


def test_migration() -> None:
    """An existing database gains projects.reserved_slots; roan / redalert / default start at 18 / 10 / 7."""
    try:
        import fastapi  # noqa: F401
    except ImportError:
        import pytest
        pytest.skip("fastapi not installed")
    import sqlite3
    tmp = Path(tempfile.mkdtemp(prefix="ar-std27-mig-"))
    db = sqlite3.connect(tmp / "old.db")
    db.execute("CREATE TABLE projects(name TEXT PRIMARY KEY, note TEXT NULL, created_at TEXT, archived_at TEXT NULL)")
    for p in ("default", "roan", "redalert", "other"):
        db.execute("INSERT INTO projects(name, created_at) VALUES(?, '2026-12-01T00:00:00.000000Z')", (p,))
    db.commit()
    db.close()
    from server import app as appmod
    d = appmod.DB(str(tmp / "old.db"))
    got = {r["name"]: r["reserved_slots"] for r in d.all("SELECT name, reserved_slots FROM projects")}
    assert got == {"default": 7, "roan": 18, "redalert": 10, "other": 1}, got
    d.run("UPDATE projects SET reserved_slots=3 WHERE name='roan'")
    d.conn.close()
    d = appmod.DB(str(tmp / "old.db"))                                    # a restart keeps what an admin set
    assert d.one("SELECT reserved_slots n FROM projects WHERE name='roan'")["n"] == 3
    d.conn.close()
    print("migration: reserved_slots added once; roan 18, redalert 10, default 7, others 1; kept on restart")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("example-change test: ok")
