"""an earlier change rules: heavy / light decided by what an order actually asks for, not by any substring.
v5 (维护者 2026-12-19): default light; only an explicit request to run a full test suite, a build, a 盒子包
package, a video generation or a full clone is heavy, read from the prompt only.

Only a temporary synthetic database; no real service, credential or network.
Run: python -m pytest tests/test_case_72_resource_rules.py
"""
import json
import threading

import pytest

from server import app as server
from server import resource_rules

# Ordinary coding / copy / explanation / access-limit orders: light.
LIGHT = [
    "修改工作台文案，只交任务分支，禁止发布",
    "不发布、不上线、不改发布线",
    "禁止明文落盘（包括浏览器存储、日志、URL或配置）",
    "不可从 Web 或打包下载",
    "说明旧值边界和发布条件",
    "按用户截图调整布局",
    "根据截图修改提示",
    "修改发布按钮文案",
    "仅解释如何使用 Playwright",
    "不运行浏览器测试",
    "不需要截图，也不录屏",
    "请勿发布到生产环境",
    "别发布，改完提交分支即可",
    "已发布的版本不要动",
    "把发布说明写清楚",
    "修改文案为「立即发布」",
    "调整分发布局",
    "截图不需要",
    # looking at / following a screenshot the person already has (rules v3)
    "维护者看截图指出接入区底部一句话没有意义，删除该行",
    "照截图修改导航",
    "看下截图，改页面样式",
    "根据用户提供的截图修改页面",
    "见附件截图",
    "请看截图",
    "看一下这张截图再改",
    "用户发来的截图里按钮错位，修一下",
    "Look at the screenshot and fix the CSS",
    # English: negation, explanation, nouns, references, word boundaries
    "Do not publish; don't run Playwright, or E2E.",
    "No screenshots needed.",
    "Never run the browser tests",
    "Only explain how to use Playwright",
    "Adjust the layout based on the user's screenshot",
    "Fix the alignment per the screenshot",
    "Update the screenshot button label",
    "Clear browser storage handling in the login code",
    "Refactor without running e2e",
    "Rename videoId to clipId in the API",       # not the word "video"
    "Fix the chromecast typo",                    # not the word "chrome"
]

# Heavy under rules v2-v4, light since v5 (not one of the five heavy actions). Every example stays asserted.
WAS_HEAVY_NOW_LIGHT = [
    "禁止发布，但要跑 E2E",
    "参考截图调整文案，再用浏览器截图验收",
    "不改代码只跑 E2E",
    "修改代码后发布",
    "打包并发布",
    "仅解释如何使用 Playwright 并跑一次 E2E",
    "不要忘记截图",
    "按要求对页面截图",
    "按时发布",
    "ffmpeg 转码成 mp4",
    "用浏览器自动化填表并截图",
    "录屏一下操作过程",
    "蒸馏模型",
    "Run the Playwright e2e suite",
    "Take a screenshot of the page",
    "Don't publish, but run e2e",
    "Don't forget to run e2e",
    "Record a screen recording of the flow",
    "Transcode the clips with ffmpeg",
    # asking for a new screenshot / recording, alone or after looking at an existing one (rules v3)
    "请提供截图",
    "请附上截图",
    "交付时上传截图",
    "照截图改布局，完成后截屏验收",
    "看下截图，改完后提交新截图",
    "补充录屏",
    "Please provide a screenshot",
    # also v4-era wording: past background, keep-working parts, releases and deploys
    "上次发布后多次核对",
    "保留主站、镜像隔离与发布回滚",
    "重新发版",
    "部署新版本",
]

# v5: what is light whatever its words (read back, review, status, explanation, background, negation,
# examples, local unit tests, zipping files, screenshots, releases), in Chinese and English.
V5_LIGHT = [
    "回读数据库里的任务状态",
    "复审上次的提交",
    "查一下构建状态",
    "解释全量测试为什么慢",
    "上次全量测试后多次核对",
    "上次跑全量测试失败了，这次只跑相关用例",
    "不跑全量测试",
    "禁止全库测试",
    "例如跑全量测试会很慢，所以只跑相关用例",
    "举例：跑全量测试",
    "只跑相关单测",
    "跑 tests/test_x.py 局部单测",
    "把日志打包成 zip",
    "压缩这些文件",
    "修改构建脚本",
    "构建失败，看下日志",
    "全量测试太慢，改为只跑相关",
    "视频生成页面的按钮文案",
    "修改视频生成接口的参数校验",
    "git clone 仓库后修改 README",
    "浅克隆仓库",
    "保留完整构建流程",
    "兼容盒子包格式",
    "不需要出片",
    "出片的配置说明",
    "说明如何完整克隆",
    "修改「执行构建」按钮文案",
    "ffmpeg 转码",
    "Don't run the full test suite",
    "Explain how to build the docker image",
    "e.g. run the full test suite",
    "Skip the full build",
    "Review the build logs",
    "Check build status",
    "Run unit tests for this module",
    "Zip the files",
    "Take a screenshot",
    "Fix the video player component",
    "Keep the full test suite green",
    "Make sure the video plays",
    "Last time we cloned the entire repo it was slow",
]

# v5: the five heavy actions, alone or after a prohibition / background, in Chinese and English.
HEAVY = [
    "跑全量测试",
    "执行全部用例",
    "全量回归跑一遍",
    "请跑一遍完整测试",
    "禁止发布，但要跑全量测试",
    "不改代码只跑全量测试",
    "上次全量测试失败了，这次请重跑全量测试",
    "执行构建",
    "完整构建一次",
    "构建安装包",
    "重新构建 Docker 镜像",
    "运行 npm run build",
    "保留主站，执行构建",
    "打盒子包",
    "盒子包打包后交付",
    "生成新的盒子包",
    "请渲染 4K 视频并打包出片",
    "生成一段 30 秒宣传视频",
    "剪辑视频",
    "出片",
    "视频生成：主题为新品发布",
    "完整克隆仓库",
    "克隆整个仓库并分析历史",
    "git clone --mirror git@example.invalid:org/repo.git",
    "git fetch --unshallow",
    "Run the full test suite",
    "run all tests",
    "Do a full build",
    "npm run build then report",
    "Build the docker image",
    "Build the box package",
    "Render a product demo video",
    "Generate a video from these clips",
    "Clone the entire repository",
    "Make a full clone of the repo",
]


@pytest.mark.parametrize("prompt", LIGHT + WAS_HEAVY_NOW_LIGHT + V5_LIGHT)
def test_light_orders(prompt):
    assert resource_rules.heavy_terms(None, prompt) == [], prompt
    assert server.resource_classify(None, prompt) == ("light", "default")
    # also when the same text is the title (the prompt being unrelated) or the auto-made title
    assert server.resource_classify(prompt, "按需求改代码") == ("light", "default")
    assert server.resource_classify(server.default_title(prompt), prompt) == ("light", "default")


@pytest.mark.parametrize("prompt", HEAVY)
def test_heavy_orders(prompt):
    assert resource_rules.heavy_terms(None, prompt), prompt
    assert server.resource_classify(None, prompt) == ("heavy", "keyword")
    # v5: the title is never read, so the same text as a title alone is light
    assert server.resource_classify(prompt, "x") == ("light", "default")
    assert server.resource_classify("x", prompt) == ("heavy", "keyword")


def test_multi_sentence_uses_the_real_action():
    prompt = "修改工作台文案。不发布、不上线。\n验收：用 Playwright 跑登录页 E2E 并截图。"
    assert server.resource_classify("改文案", prompt) == ("light", "default")       # v5: E2E / 截图 are light
    prompt = "修改工作台文案。不发布、不上线。\n验收：跑全量测试并截图。"
    assert server.resource_classify("改文案", prompt) == ("heavy", "keyword")
    prompt = "修改工作台文案。不发布、不上线。\n验收：只看代码，不运行浏览器测试。"
    assert server.resource_classify("改文案", prompt) == ("light", "default")


def test_title_shortened_or_qualified_by_prompt():
    # an automatically shortened title cannot lose the qualifier that the prompt still carries
    prompt = "修改工作台的发布按钮文案和提示，把说明写得更清楚一些，" + "保持原有布局" * 10
    assert server.resource_classify(server.default_title(prompt), prompt) == ("light", "default")
    assert server.resource_classify(prompt[:30] + "…", prompt) == ("light", "default")
    # a heavy title word that the prompt mentions only as a reference: the prompt decides
    assert server.resource_classify("截图", "按用户截图调整布局") == ("light", "default")
    # v5: a title alone never makes an order heavy (it was heavy in v2-v4)
    assert server.resource_classify("跑 E2E", "x") == ("light", "default")
    assert server.resource_classify("出片", "x") == ("light", "default")
    assert server.resource_classify("跑全量测试", "改个文案") == ("light", "default")


def test_explicit_always_wins():
    assert server.resource_classify("修改发布按钮文案", "禁止发布", "heavy") == ("heavy", "explicit")
    assert server.resource_classify("跑 E2E", "用 Playwright 截图", "light") == ("light", "explicit")


def test_long_text_is_cheap(monkeypatch):
    text = ("不发布、不打包，" + " " * 500 + "按用户截图调整布局。") * 2000 + "  " * 50000 + "跑全量测试"
    # Count work on this input instead of including scheduling delays in a deadline.
    scanned = []
    clauses = resource_rules._clauses

    def counted(normalized):
        scanned.append(len(normalized))
        yield from clauses(normalized)

    monkeypatch.setattr(resource_rules, "_clauses", counted)
    assert resource_rules.heavy_terms(None, text) == ["full_test"]
    assert len(scanned) == 1 and 0 < scanned[0] < len(text) // 10


# ---------------------------------------------------------------- server: submit, dispatch, queued orders

@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-72r")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    path = str(tmp_path / "std72r.db")
    db = server.DB(path)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','host-1','["claude_code","codex"]','["attachments","prep","slots"]','online',10,?)""",
           server.now())
    yield db, path
    server.db.conn.close()


def submit(**kw):
    kw.setdefault("prompt", "x")
    return server.op_submit(server.TaskIn(**kw), {"via": "key"})


def worker():
    return server.db.one("SELECT * FROM workers WHERE id='w'")


def fill_heavy(n=3):
    for i in range(n):
        t = submit(title=f"heavy {i}", prompt="跑全量测试")
        assert t["resource_class"] == "heavy"
        assert server.try_lease(worker())["id"] == t["id"]


def test_submit_and_lease_light_while_heavy_full(runtime):
    fill_heavy()
    waiting = submit(title="出片", prompt="ffmpeg 转码后出片")
    assert (waiting["resource_class"], waiting["resource_class_from"]) == ("heavy", "keyword")
    ordinary = [submit(prompt=p) for p in LIGHT[:6]]   # 3 heavy + 6 light within the 10 slots
    for t in ordinary:
        assert (t["resource_class"], t["resource_class_from"]) == ("light", "default"), t
    # the heavy order waits for a heavy slot; every ordinary order takes a free slot
    got = [server.try_lease(worker())["id"] for _ in ordinary]
    assert sorted(got) == sorted(t["id"] for t in ordinary)
    assert server.try_lease(worker()) is None
    assert server.op_status(waiting["id"])["wait_reason"] == "heavy_limit"
    # receipts carry what the record says
    for t in ordinary[:2]:
        receipt = json.loads(server.db.one("SELECT payload FROM receipts WHERE task_id=? AND type='accepted'",
                                           t["id"])["payload"])
        assert (receipt["resource_class"], receipt["resource_class_from"]) == ("light", "default")


def old_rule_heavy(prompt, status="queued", kind_from="keyword", explicit=None):
    """An order as the old substring rule stored it."""
    # Historical worker jobs predate the direct video provider route.
    t = submit(prompt=prompt, resource_class=explicit, task_type="other")
    server.db.run("UPDATE tasks SET resource_class='heavy', resource_class_from=? WHERE id=?",
                  "explicit" if explicit else kind_from, t["id"])
    if status != "queued":
        server.db.run("UPDATE tasks SET status=?, worker_id='w' WHERE id=?", status, t["id"])
    return t["id"]


def snapshot():
    return (server.db.all("SELECT * FROM receipts ORDER BY rowid"), server.db.all("SELECT * FROM events ORDER BY id"))


def test_queued_old_keyword_heavy_rechecked_once(runtime):
    db, path = runtime
    misjudged = [old_rule_heavy(p) for p in ("修改工作台文案，只交任务分支，禁止发布", "按用户截图调整布局",
                                             "仅解释如何使用 Playwright")]
    real = old_rule_heavy("禁止发布，但要跑全量测试")
    explicit = old_rule_heavy("修改发布按钮文案", explicit="heavy")
    leased = old_rule_heavy("不运行浏览器测试", status="leased")
    running = old_rule_heavy("根据截图修改提示", status="running")
    done = {s: old_rule_heavy("说明旧值边界和发布条件", status=s) for s in ("succeeded", "failed", "cancelled")}
    before = snapshot()
    db.run("DELETE FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)   # as on a database from before v2

    assert server.reclassify_queued_keyword_heavy(db) == 3
    row = lambda tid: db.one("SELECT status, resource_class, resource_class_from, worker_id FROM tasks WHERE id=?", tid)
    for tid in misjudged:
        assert row(tid) == {"status": "queued", "resource_class": "light", "resource_class_from": "default",
                            "worker_id": None}
    assert row(real)["resource_class"] == "heavy" and row(real)["resource_class_from"] == "keyword"
    assert (row(explicit)["resource_class"], row(explicit)["resource_class_from"]) == ("heavy", "explicit")
    for tid, status in [(leased, "leased"), (running, "running")] + [(t, s) for s, t in done.items()]:
        assert row(tid) == {"status": status, "resource_class": "heavy", "resource_class_from": "keyword",
                            "worker_id": "w"}, tid
    assert snapshot() == before                       # receipts and events untouched
    assert db.one("SELECT value FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)["value"] == server.RESOURCE_RULES_VERSION

    # idempotent: done once per database; a restart does not scan again
    late = old_rule_heavy("不发布、不上线、不改发布线")
    assert server.reclassify_queued_keyword_heavy(db) == 0
    db.conn.close()
    server.db = db2 = server.DB(path)
    assert db2.one("SELECT resource_class FROM tasks WHERE id=?", late)["resource_class"] == "heavy"
    assert db2.one("SELECT resource_class FROM tasks WHERE id=?", misjudged[0])["resource_class"] == "light"


def test_recheck_runs_at_startup_and_lets_orders_use_free_slots(runtime):
    db, path = runtime
    fill_heavy()                                       # 3 heavy running: the machine's heavy slots are full
    misjudged = old_rule_heavy("修改发布按钮文案")
    real = old_rule_heavy("构建安装包并上传")
    assert server.try_lease(worker()) is None          # before: both wait for a heavy slot
    assert server.op_status(misjudged)["wait_reason"] == "heavy_limit"

    db.run("DELETE FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)
    db.conn.close()
    server.db = server.DB(path)                        # restart: the one-time recheck runs during startup
    assert server.op_status(misjudged).get("wait_reason") != "heavy_limit"
    assert server.op_status(real)["wait_reason"] == "heavy_limit"
    assert server.try_lease(worker())["id"] == misjudged
    assert server.try_lease(worker()) is None
    assert server.db.one("SELECT status FROM tasks WHERE id=?", real)["status"] == "queued"


def test_recheck_concurrent_processes_change_each_order_once(runtime):
    db, path = runtime
    ids = [old_rule_heavy("按用户截图调整布局") for _ in range(20)]
    db.run("DELETE FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)
    others = [server.DB.__new__(server.DB) for _ in range(4)]
    import sqlite3
    for o in others:                                   # separate connections to the same file, as separate processes
        raw = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        raw.row_factory = sqlite3.Row
        o.conn = server._LockedConn(raw)
    results, barrier = [], threading.Barrier(len(others))

    def go(o):
        barrier.wait()
        results.append(server.reclassify_queued_keyword_heavy(o))

    threads = [threading.Thread(target=go, args=(o,)) for o in others]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for o in others:
        o.conn.close()
    assert sorted(results) == [0, 0, 0, 20]
    assert {r["resource_class"] for r in db.all(f"SELECT resource_class FROM tasks WHERE id IN ({','.join('?' * 20)})",
                                                *ids)} == {"light"}


@pytest.mark.parametrize("stored", [None, "2", "3", "4", "abc"])
def test_recheck_from_each_earlier_version(runtime, stored):
    """v1 (no marker: the substring rule), v2, v3, v4 and a broken marker all recheck once with the current rules."""
    db, path = runtime
    v2_heavy = old_rule_heavy("维护者看截图指出接入区底部一句话没有意义，删除该行")   # heavy under v1 and v2
    new_shot = old_rule_heavy("生成一段产品演示视频")                               # really heavy (v5: video)
    explicit = old_rule_heavy("照截图修改导航", explicit="heavy")
    running = old_rule_heavy("照截图修改导航", status="running")
    light = submit(prompt="请附上截图")["id"]                     # a light record is never raised
    db.run("UPDATE tasks SET resource_class='light', resource_class_from='default' WHERE id=?", light)
    db.run("DELETE FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)
    if stored is not None:
        db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.RESOURCE_RULES_KEY, stored)
    before = snapshot()

    assert server.reclassify_queued_keyword_heavy(db) == 1
    cls = lambda tid: tuple(db.one("SELECT resource_class, resource_class_from, status FROM tasks WHERE id=?",
                                   tid).values())
    assert cls(v2_heavy) == ("light", "default", "queued")
    assert cls(new_shot) == ("heavy", "keyword", "queued")
    assert cls(explicit) == ("heavy", "explicit", "queued")
    assert cls(running) == ("heavy", "keyword", "running")
    assert cls(light) == ("light", "default", "queued")
    assert snapshot() == before
    assert db.one("SELECT value FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)["value"] == server.RESOURCE_RULES_VERSION
    assert server.reclassify_queued_keyword_heavy(db) == 0


def test_newer_marker_is_not_rechecked_or_lowered(runtime):
    db, _ = runtime
    tid = old_rule_heavy("照截图修改导航")
    db.run("UPDATE meta SET value='9' WHERE key=?", server.RESOURCE_RULES_KEY)
    assert server.reclassify_queued_keyword_heavy(db) == 0
    assert db.one("SELECT resource_class FROM tasks WHERE id=?", tid)["resource_class"] == "heavy"
    assert db.one("SELECT value FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)["value"] == "9"


def test_v5_recheck_of_queued_orders(runtime):
    """A database at v3: queued orders the earlier rules made heavy from their words (E2E, 截图, 发布 ...) become
    light once; the five heavy actions, explicit, leased, running and finished orders stay as they are."""
    db, path = runtime
    fill_heavy()                                                        # the machine's heavy slots are full
    e2e = old_rule_heavy("用 Playwright 跑 E2E 并截图验收")
    release = old_rule_heavy("发布到生产并重新部署")
    full = old_rule_heavy("跑全量测试后汇报")
    explicit = old_rule_heavy("用 Playwright 跑 E2E", explicit="heavy")
    leased = old_rule_heavy("用 Playwright 跑 E2E", status="leased")
    running = old_rule_heavy("用 Playwright 跑 E2E", status="running")
    finished = old_rule_heavy("用 Playwright 跑 E2E", status="succeeded")
    null_class = submit(prompt="请提供截图")["id"]                        # an old row without a class at all
    db.run("UPDATE tasks SET resource_class=NULL, resource_class_from=NULL WHERE id=?", null_class)
    db.run("UPDATE meta SET value='3' WHERE key=?", server.RESOURCE_RULES_KEY)
    before = snapshot()
    db.conn.close()
    server.db = db = server.DB(path)                                    # restart: the v5 recheck runs once
    cls = lambda tid: tuple(db.one("SELECT resource_class, resource_class_from, status FROM tasks WHERE id=?",
                                   tid).values())
    assert cls(e2e) == ("light", "default", "queued")
    assert cls(release) == ("light", "default", "queued")
    assert cls(full) == ("heavy", "keyword", "queued")
    assert cls(explicit) == ("heavy", "explicit", "queued")
    assert cls(leased) == ("heavy", "keyword", "leased")
    assert cls(running) == ("heavy", "keyword", "running")
    assert cls(finished) == ("heavy", "keyword", "succeeded")
    assert cls(null_class) == (None, None, "queued")                   # NULL rows: classified when read
    assert server.resource_class_of(server.get_task(null_class)) == "light"
    assert snapshot() == before
    assert db.one("SELECT value FROM meta WHERE key=?", server.RESOURCE_RULES_KEY)["value"] == "5"
    got = {server.try_lease(worker())["id"] for _ in range(3)}          # light orders take free slots
    assert got == {e2e, release, null_class}
    assert server.try_lease(worker()) is None                          # the full test run still waits
    assert server.op_status(full)["wait_reason"] == "heavy_limit"
    assert server.reclassify_queued_keyword_heavy(db) == 0


def test_old_client_without_resource_class(runtime):
    """Old callers send no resource_class (or null): light by default, heavy only for the five actions."""
    t = server.op_submit(server.TaskIn(prompt="用 Playwright 截图并发布"), {"via": "key"})
    assert (t["resource_class"], t["resource_class_from"]) == ("light", "default")
    t = server.op_submit(server.TaskIn(prompt="跑全量测试", resource_class=None), {"via": "key"})
    assert (t["resource_class"], t["resource_class_from"]) == ("heavy", "keyword")
    t = server.op_submit(server.TaskIn(prompt="跑全量测试", resource_class="LIGHT"), {"via": "key"})
    assert (t["resource_class"], t["resource_class_from"]) == ("light", "explicit")


# ---------------------------------------------------------------- v5 follow-up: queries, reviews, 不生成, English build

# Only reads, reviews, checks or asks about one of the five actions, or negates it with 不生成 / 不正式: light.
V5_QUERY_LIGHT = [
    "查询构建镜像是否完成",
    "复审盒子包打包方案",
    "本次不生成视频，只修改配置",
    "看一下全量测试跑完没有",
    "核对完整克隆是否成功",
    "只看盒子包打包方案和文档",
    "回读构建日志",
    "只读检查构建配置",
    "确认视频生成是否完成",
    "检查是否需要完整克隆",
    "要不要跑全量测试？",
    "本次不正式构建",
    "不生成盒子包",
    "审阅出片方案",
    "查看 docker build 的输出",
    "Check whether the docker image build is finished",
    "Review the box package plan",
    "Is the full test suite done?",
    "Read the build docs",
    "Verify the video generation status",
    "Don't generate the video, only change the config",
    "See if we need to build the project",
    "Look at the build output",
]

# An explicit build in English, and a check first followed by a real action: heavy.
V5_FOLLOWUP_HEAVY = [
    "build the project",
    "Build the app",
    "rebuild the frontend",
    "先查构建状态，再构建镜像",
    "查询构建状态后执行构建",
    "看完方案后打盒子包",
    "read the docs and build the project",
    "Check the logs, then run the full test suite",
    "核对配置，生成宣传视频",
    "不改配置，生成视频",
    "本次只生成视频",
    "生产构建",
    "不生效的问题修好后执行构建",
]


@pytest.mark.parametrize("prompt", V5_QUERY_LIGHT)
def test_v5_queries_and_reviews_are_light(prompt):
    assert resource_rules.heavy_terms(None, prompt) == [], prompt
    assert server.resource_classify(None, prompt) == ("light", "default")
    assert server.resource_classify(None, prompt, "heavy") == ("heavy", "explicit")      # explicit still wins


@pytest.mark.parametrize("prompt", V5_FOLLOWUP_HEAVY)
def test_v5_real_actions_after_checks_are_heavy(prompt):
    assert resource_rules.heavy_terms(None, prompt), prompt
    assert server.resource_classify("查询构建镜像是否完成", prompt) == ("heavy", "keyword")  # title not read
    assert server.resource_classify(prompt, "复审盒子包打包方案") == ("light", "default")
    assert server.resource_classify(None, prompt, "light") == ("light", "explicit")


def test_v5_followup_submit(runtime):
    query = submit(prompt="查询构建镜像是否完成")
    build = submit(prompt="先查构建状态，再构建镜像")
    assert (query["resource_class"], query["resource_class_from"]) == ("light", "default")
    assert (build["resource_class"], build["resource_class_from"]) == ("heavy", "keyword")


# ---------------------------------------------------------------- v5 follow-up 2: bare commands, copy about a video

# A short command that is the whole instruction: heavy.
V5_BARE_COMMAND_HEAVY = [
    "全量测试",
    "全量测试项目",
    "请全量测试一下",
    "全量回归",
    "改完后全量测试",
    "构建项目",
    "构建这个项目",
    "构建前端",
    "构建后端",
    "构建一下当前项目",
    "编译整个工程",
    "修复 bug，然后构建前端",
    "build frontend",
    "Build the backend",
    "run full tests",
    "mvn clean package",
    "make release",
]

# The same words as a subject, an object of review / query, or the topic of copy / scripts / settings: light.
V5_BARE_COMMAND_LIGHT = [
    "生成视频的产品介绍文案",
    "生成视频的脚本",
    "渲染视频的旁白稿子",
    "只做生成视频的设置页",
    "构建项目的说明文档",
    "查询构建项目的状态",
    "构建项目是否成功",
    "看一下构建前端的日志",
    "不构建项目",
    "复审全量测试",
    "全量测试太慢",
    "全量测试结果发我",
    "全量测试的覆盖率要求",
    "不要全量测试",
    "构建索引",
    "构建索引并重建缓存",
    "只改构建脚本",
    "只读",
    "回读",
    "Generate copy for the product video",
    "Write the script for the video",
    "Generate a description of the video",
]


@pytest.mark.parametrize("prompt", V5_BARE_COMMAND_HEAVY)
def test_v5_bare_commands_are_heavy(prompt):
    assert resource_rules.heavy_terms(None, prompt), prompt
    assert server.resource_classify(None, prompt) == ("heavy", "keyword")
    assert server.resource_classify(prompt, "改一行代码") == ("light", "default")         # title not read
    assert server.resource_classify(None, prompt, "light") == ("light", "explicit")        # manual first


@pytest.mark.parametrize("prompt", V5_BARE_COMMAND_LIGHT)
def test_v5_copy_and_mentions_are_light(prompt):
    assert resource_rules.heavy_terms(None, prompt) == [], prompt
    assert server.resource_classify("全量测试", prompt) == ("light", "default")            # title not read
    assert server.resource_classify(None, prompt, "heavy") == ("heavy", "explicit")


def test_v5_bare_command_recheck(runtime):
    """Queued orders an older rule made heavy are rechecked once with the current rules: a bare 「构建项目」 stays
    heavy, 「生成视频的产品介绍文案」 becomes light."""
    db, _ = runtime
    build = old_rule_heavy("构建项目")
    copy = old_rule_heavy("生成视频的产品介绍文案")
    db.run("UPDATE meta SET value='3' WHERE key=?", server.RESOURCE_RULES_KEY)
    assert server.reclassify_queued_keyword_heavy(db) == 1
    assert db.one("SELECT resource_class FROM tasks WHERE id=?", build)["resource_class"] == "heavy"
    assert db.one("SELECT resource_class, resource_class_from FROM tasks WHERE id=?", copy) == {
        "resource_class": "light", "resource_class_from": "default"}
    assert server.reclassify_queued_keyword_heavy(db) == 0
