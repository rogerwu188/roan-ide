"""In-process scheduler only. No actual build or external worker."""
import pytest
from fastapi.testclient import TestClient

from server.fixed_admission import TEXT, requests_build

WORKER = {"Authorization": "Bearer synthetic-worker"}


@pytest.mark.parametrize("prompt", [
    "运行 esbuild", "实际跑一下 esbuild 打包", "前端构建", "打包编译", "编译前端",
    "npm run build:prod", "pnpm --filter web build", "yarn build", "bun run build",
    "npx vite build", "next build", "执行 webpack", "tsc -b && vite build",
    "只读复审完毕，然后执行 npm run build", "不发布，实际跑前端构建", "build the frontend",
])
def test_build(prompt):
    assert requests_build(None, prompt)


@pytest.mark.parametrize("prompt", [
    "只读复审 esbuild 配置", "排查 npm run build 的日志", "禁止执行 esbuild 和前端构建",
    "不要跑 pnpm build", "不构建、不打包、不编译", "Review vite build logs",
    "do not run npm run build", "修复 esbuild 版本说明", "前端构建失败日志",
    "不能跑 esbuild", "不许执行前端构建", "只读复审：\n`npm run build`\n不执行",
    "pnpm build 仅供参考", "不可调用 esbuild",
    "把图片打包成 zip", "整理工作记录", "检查 esbuild 依赖", "npm run test",
])
def test_light(prompt):
    assert not requests_build(prompt[:60], prompt)


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "missing"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "synthetic-admin")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic-worker")
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "scheduler.db")), raising=False)
    monkeypatch.setattr(s, "polling", {})
    c = TestClient(s.app, headers={"Authorization": "Bearer synthetic-admin"})
    try:
        yield s, c
    finally:
        c.close()
        s.db.conn.close()


def register(rt, host, number, name="w", adapters=("claude_code", "codex")):
    s, c = rt
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, adapters=adapters,
               features=["prep", "slots"], max_concurrency=4))
    assert r.is_success, r.text
    s.set_machine(host, {"num": number})
    return host + ":" + name


def disk(s, host, free):
    s.note_machine(host, {"disk_free_mb": free})


def submit(c, prompt="test", **kw):
    r = c.post("/v1/tasks", json=dict(prompt=prompt, title="job", max_attempts=4, **kw))
    assert r.is_success, r.text
    return r.json()


def lease(c, wid):
    r = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid})
    assert r.is_success, r.text
    return r.json()["task"]


def check(c, tid, code, expected=None):
    detail = c.get("/v1/tasks/" + tid).json()
    row = next(t for t in c.get("/v1/tasks").json()["tasks"] if t["id"] == tid)
    for t in (detail, row):
        assert (t["queue_reason"], t["expected_worker_id"]) == (code, expected)
    if code.endswith("_excluded") or code == "build_disk_pending":
        assert row["no_executor_reason"] == code.upper()
        if code == "both_excluded":
            for reason in ("该终端等待工作盘心跳，暂缓接收构建和编译任务", "该终端不接收其他机器故障后改派的编程任务"):
                assert reason in row["queue_reason_text"]
        else:
            assert TEXT[code] in row["queue_reason_text"]


def test_build_policy_and_quota(rt):
    s, c = rt
    a = register(rt, "alpha", 2)
    disk(s, "alpha", 2047)
    b = register(rt, "alpha", 2, "other")
    tid = submit(c, "npm run build", task_type="coding", resource_class="light")["id"]
    assert lease(c, a) is lease(c, b) is None
    check(c, tid, "build_excluded")
    d = register(rt, "delta", 4, adapters=["codex"])
    s.polling[a] = s.polling[b] = 1
    s.apply_usage_report("delta", {"codex": {"health": "quota"}})
    check(c, tid, "adapter_quota_exhausted", d)
    assert lease(c, d) is None
    s.db.run("DELETE FROM adapter_usage WHERE host='delta'")
    check(c, tid, "awaiting_lease", d)
    got = lease(c, d)
    assert (got["id"], got["adapter"]) == (tid, "codex")


def test_pin_continuation_and_live_lease(rt):
    s, c = rt
    a = register(rt, "alpha", 2)
    disk(s, "alpha", 2047)
    b = register(rt, "beta", 1)
    pinned = submit(c, "运行 esbuild", pin_worker=f"{2:d}#", adapter="codex")
    check(c, pinned["id"], "build_excluded")
    assert lease(c, a) is lease(c, b) is None
    first = submit(c, "只读复审 npm run build 日志")
    assert lease(c, a)["id"] == first["id"]
    assert c.post(f"/w/tasks/{first['id']}/complete", headers=WORKER,
                  json=dict(worker_id=a, status="succeeded")).is_success
    child = submit(c, "前端打包", continue_from=first["id"])
    check(c, child["id"], "build_excluded")
    assert lease(c, b) is lease(c, a) is None
    tid = submit(c, "vite build")["id"]
    assert lease(c, b)["id"] == tid
    disk(s, "beta", 0)
    assert s.placement_block(s.get_task(tid), {"host": "beta"}) is None
    assert s.get_task(tid)["status"] == "leased"
    disk(s, "alpha", 2048)
    assert lease(c, a)["id"] == pinned["id"]
    assert c.post(f"/w/tasks/{pinned['id']}/complete", headers=WORKER,
                  json=dict(worker_id=a, status="succeeded")).is_success
    check(c, child["id"], "awaiting_lease", a)
    assert lease(c, a)["id"] == child["id"]


@pytest.mark.parametrize("mirror,kind", [(False, "coding"), (True, "coding"), (False, "other")])
def test_offline(rt, monkeypatch, mirror, kind):
    s, c = rt
    if mirror:
        monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "mirror.invalid")
    a = register(rt, "alpha", 2)
    z = register(rt, "zeta", 0)
    tid = submit(c, "运行 esbuild" if mirror else "test", task_type=kind)["id"]
    assert lease(c, a)["id"] == tid
    assert c.post("/w/offline", headers=WORKER, json={"worker_id": a}).is_success
    if mirror or kind == "other":
        assert lease(c, z)["id"] == tid
    else:
        assert lease(c, z) is None
        check(c, tid, "failover_excluded")
        fresh = submit(c, task_type="coding")
        assert lease(c, z)["id"] == fresh["id"]


@pytest.mark.parametrize("reason", ["LEASE_EXPIRED", "WORKER_UPGRADE", "AGENT_SIGTERM", "INTERRUPTED", "MEM_PRESSURE"])
def test_retry_history(rt, reason):
    s, c = rt
    a = register(rt, "alpha", 1, adapters=["codex"])
    z = register(rt, "zeta", 0)
    tid = submit(c, task_type="coding")["id"]
    assert lease(c, a)["id"] == tid
    if reason in ("AGENT_SIGTERM", "INTERRUPTED"):
        r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
            worker_id=a, status="failed", error_code="AGENT_FAILED" if reason == "AGENT_SIGTERM" else reason,
            result={"exit_code": 137} if reason == "AGENT_SIGTERM" else {}))
        assert r.json()["status"] == "queued"
    else:
        assert s.stop_task(s.get_task(tid), reason, "synthetic", "server") == "queued"
    s.polling[z] = 1
    assert lease(c, z) is None
    assert lease(c, a)["id"] == tid
    s.redispatch(s.get_task(tid), "MODEL_LIMIT", "synthetic")
    assert lease(c, z) is None
    b = register(rt, "beta", 3)
    assert lease(c, b)["id"] == tid


def test_project_sessions_and_pool(rt):
    s, c = rt
    a = register(rt, "alpha", 2)
    disk(s, "alpha", 2047)
    b = register(rt, "beta", 1)
    d = register(rt, "delta", 3)
    s.op_project_create(s.ProjectIn(name="studio"))
    for host in ("alpha", "beta"):
        r = c.post("/v1/projects/studio/sessions", json=dict(
            name=host, worker=host + ":w", adapter="codex", role="review", display_name=host))
        assert r.is_success, r.text
    tid = submit(c, "执行 esbuild", project="studio")["id"]
    s.record_pool("beta", "private", "[]", "synthetic")
    check(c, tid, "build_excluded")
    assert lease(c, a) is lease(c, b) is lease(c, d) is None
    s.record_pool("beta", "public", "[]", "synthetic")
    check(c, tid, "awaiting_lease", b)
    assert lease(c, b)["session_key"] == "ps:studio/beta"


def test_no_transfer_from_same_machine_or_quota(rt):
    s, c = rt
    a = register(rt, "alpha", 1)
    z = register(rt, "zeta", 0)
    tid = submit(c, task_type="coding")["id"]
    assert lease(c, a)["id"] == tid
    s.redispatch(s.get_task(tid), "QUOTA", "synthetic")
    assert lease(c, z)["id"] == tid
    assert s.stop_task(s.get_task(tid), "AGENT_SIGTERM", "synthetic", "worker") == "queued"
    s.db.run("UPDATE workers SET maintenance_at=? WHERE id=?", s.now(), a)
    assert lease(c, z)["id"] == tid


def test_title_and_negation():
    assert not requests_build("前端构建", "不要发布")
    assert not requests_build("前端构建", "仅做只读复审，不实际运行")
    assert not requests_build("npm run build", "禁止构建")
    assert not requests_build(None, "不运行 esbuild，禁止 npm run build，pnpm build")
    assert requests_build(None, "不发布，执行 esbuild")


def test_cached_repo_denial_does_not_clear_conflicting_pin(rt):
    s, c = rt
    a = register(rt, "alpha", 2)
    b = register(rt, "beta", 1)
    s.project_repositories.add(s, s.DEFAULT_PROJECT, "org/repo")
    s.db.run("INSERT INTO repo_denials VALUES(?,?,?)", a, s.normalize_repo("org/repo"), s.now(120))
    tid = submit(c, "npm run build", pin_worker=f"{2:d}#", repo="org/repo")["id"]
    check(c, tid, "build_disk_pending")
    assert lease(c, b) is lease(c, a) is None
    assert s.get_task(tid)["pin_worker"] == a
    assert TEXT["build_disk_pending"] in s.waiting_reason(s.get_task(tid), s.online_executors())["wait_reason_text"]


def test_combined_restrictions_and_degraded_policy(rt):
    s, c = rt
    a = register(rt, "alpha", 1)
    b = register(rt, "beta", 2)
    z = register(rt, "zeta", 0)
    tid = submit(c, "pnpm run build", resource_class="light", task_type="coding")["id"]
    assert lease(c, a)["id"] == tid
    assert c.post("/w/offline", headers=WORKER, json={"worker_id": a}).is_success
    assert lease(c, z) is lease(c, b) is None
    check(c, tid, "both_excluded")
    s.polling[z] = s.polling[b] = 1
    d = register(rt, "delta", 4, adapters=["codex"])
    check(c, tid, "awaiting_lease", d)
    assert lease(c, d)["id"] == tid


def test_compat_no_fallback(rt):
    s, c = rt
    register(rt, "alpha", 2)
    synthetic = s.issue_client_key("desk", "submitter", "desktop", "desktop", None, project="default")[1]
    r = c.post("/openai/v1/responses", headers={"Authorization": "Bearer " + synthetic},
               json=dict(input="npm run build", model="codex", background=True))
    assert r.status_code == 503 and TEXT["build_disk_pending"] in r.json()["error"]["message"]


def test_site_identity_and_active_work(rt, monkeypatch):
    s, c = rt
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", s.PRIMARY_HOST.upper() + ",alias.invalid")
    c.headers["Host"] = "mirror.invalid"
    a = register(rt, "random", 2)
    tid = submit(c, "npx vite build")["id"]
    assert lease(c, a) is None
    disk(s, "random", 2048)
    assert lease(c, a)["id"] == tid
    s.db.run("UPDATE tasks SET status='running' WHERE id=?", tid)
    disk(s, "random", 2047)
    assert s.placement_block(s.get_task(tid), {"host": "random"}) is None
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(worker_id=a, status="succeeded"))
    assert r.is_success and s.get_task(tid)["status"] == "succeeded"


@pytest.mark.parametrize("prompt", [
    "查看日志，执行 npm run build", "构建这个项目", "请构建镜像", "构建项目", "运行 esbuild", "npm run build",
    "请构建安装包", "先查构建状态，再构建镜像", "不发布但要运行 esbuild",
    "执行 docker compose build", "cmake --build .", "pnpm exec esbuild src/index.ts --bundle",
    "npx webpack", "打包项目", "执行 mvn clean package", "构建后端",
])
def test_body_build_intent(prompt):
    assert requests_build("轻单", prompt)


@pytest.mark.parametrize("prompt", [
    "整理记录", "背景：上次运行 esbuild 触发 OOM，本次只整理结果", "背景：npm run build",
    "请把文档打包成 zip", "执行打包文档", "把项目文档打包", "只读复审构建这个项目的脚本",
    "请解释如何构建镜像", "禁止构建：npm run build、运行 esbuild", "禁止：运行 esbuild",
    "运行 esbuild --version", "排查日志：npm run build", "上次构建项目失败",
    "保留 npm run build 配置", "执行 npm run test", "请勿构建这个项目",
])
def test_title_and_background_never_request_build(prompt):
    assert not requests_build("前端构建 npm run build", prompt)


def test_old_snapshot_cannot_claim_after_concurrent_retry(rt, monkeypatch):
    s, c = rt
    z = register(rt, "zeta", 0)
    tid = submit(c, task_type="coding")["id"]
    # Project fullness is now sorted up front, before the task snapshot.
    # Inject the same concurrent retry after the snapshot and before commit.
    original = s.policy_trace

    def requeued(task, workers, selected=None):
        s.db.run("""UPDATE tasks SET stops='[{"reason":"LEASE_EXPIRED","host":"alpha"}]'
                    WHERE id=?""", tid)
        return original(task, workers, selected)

    monkeypatch.setattr(s, "policy_trace", requeued)
    assert lease(c, z) is None
    check(c, tid, "failover_excluded")


def test_manual_light_and_managed_mirror(rt, tmp_path, monkeypatch):
    s, c = rt
    w = register(rt, "alpha", 2)
    disk(s, "alpha", 2047)
    tid = submit(c, "构建这个项目", resource_class="light")["id"]
    check(c, tid, "build_excluded")
    assert lease(c, w) is None
    monkeypatch.setattr(s.mirror_storage, "ROOT", tmp_path)
    monkeypatch.setattr(s.config, "ENV_FILE", tmp_path / "mirror" / "missing")
    assert lease(c, w)["id"] == tid


def test_failover_pin_and_multiple_executors(rt):
    s, c = rt
    a = register(rt, "alpha", 1)
    z = register(rt, "zeta", 0)
    other = register(rt, "zeta", 0, "other", ["codex"])
    tid = submit(c, task_type="coding")["id"]
    assert lease(c, a)["id"] == tid
    assert c.post("/w/offline", headers=WORKER, json={"worker_id": a}).is_success
    assert lease(c, z) is lease(c, other) is None
    check(c, tid, "failover_excluded")
    # Simulate an existing hard constraint retained on a requeued task.
    s.db.run("UPDATE tasks SET pin_worker=? WHERE id=?", z, tid)
    d = register(rt, "delta", 3)
    check(c, tid, "failover_excluded")
    assert lease(c, z) is lease(c, d) is None
    assert s.get_task(tid)["pin_worker"] == z


def test_build_unavailable_alternative_then_recovered(rt):
    s, c = rt
    a = register(rt, "alpha", 2)
    b = register(rt, "beta", 3, adapters=["codex"])
    s.db.run("UPDATE workers SET maintenance_at=? WHERE id=?", s.now(), b)
    tid = submit(c, "请构建镜像", resource_class="light", task_type="coding")["id"]
    assert lease(c, a) is lease(c, b) is None
    check(c, tid, "build_disk_pending")
    s.db.run("UPDATE workers SET maintenance_at=NULL WHERE id=?", b)
    s.polling[a] = 1
    check(c, tid, "awaiting_lease", b)
    assert lease(c, b)["id"] == tid
    assert TEXT["build_disk_pending"] in s.get_task(tid)["policy_attempts"]


def test_empty_machine_actions_cannot_bypass_build_exclusion(rt):
    s, c = rt
    w = register(rt, "alpha", 2)
    disk(s, "alpha", 2047)
    s.op_set_machine_heavy_limit("alpha", 0, heavy_rules=s.default_machine_rules() | {"actions": []})
    tid = submit(c, "执行构建", pin_worker=w)["id"]
    check(c, tid, "build_excluded")
    assert lease(c, w) is None


@pytest.mark.parametrize("number", [0, 1, 2, 5])
@pytest.mark.parametrize("free", [0, 2047, 2048, 2049])
def test_disk_boundary_and_recovery(rt, number, free):
    s, c = rt
    w = register(rt, "alpha", number)
    disk(s, "alpha", free)
    s.db.run("INSERT OR REPLACE INTO disk_policy(host,low) VALUES('alpha',1)")
    tid = submit(c, "编译项目", resource_class="light")["id"]
    if free < 2048:
        check(c, tid, "build_excluded")
        assert lease(c, w) is None
        disk(s, "alpha", 2048)
    check(c, tid, "awaiting_lease", w)
    assert lease(c, w)["id"] == tid


@pytest.mark.parametrize("number", [1, 2])
@pytest.mark.parametrize("free,age", [(0, -181), (4096, -181), (0, 60), (0, None),
                                      (None, 0), (-1, 0), ("bad", 0)])
def test_unknown_reading(rt, number, free, age):
    s, c = rt
    w = register(rt, "alpha", number)
    s.db.run("INSERT INTO machine_info(host,disk_free_mb,reported_at) VALUES('alpha',?,?)",
             free, s.now(age) if age is not None else "invalid")
    tid = submit(c, "npm run build", pin_worker=w)["id"]
    if number == 2:
        check(c, tid, "build_disk_pending")
        assert lease(c, w) is None
        disk(s, "alpha", 2048)
    check(c, tid, "awaiting_lease", w)
    assert lease(c, w)["id"] == tid


@pytest.mark.parametrize("prompt", ["只读复审 npm run build 日志", "禁止编译项目", "运行全量测试", "整理项目文档"])
def test_low_disk_other_work(rt, prompt):
    s, c = rt
    w = register(rt, "beta", 3)
    disk(s, "beta", 0)
    tid = submit(c, prompt, resource_class="heavy")["id"]
    assert lease(c, w)["id"] == tid


def test_disk_rechecked_at_claim(rt, monkeypatch):
    s, c = rt
    w = register(rt, "alpha", 2)
    disk(s, "alpha", 2048)
    tid = submit(c, "npm run build")["id"]
    original = s.policy_trace

    def changed(task, workers, selected=None):
        disk(s, "alpha", 2047)
        return original(task, workers, selected)

    monkeypatch.setattr(s, "policy_trace", changed)
    assert lease(c, w) is None
    check(c, tid, "build_excluded")


def test_missing_and_low_disk_do_not_imply_failover(rt):
    s, c = rt
    a = register(rt, "alpha", 2)
    b = register(rt, "beta", 3)
    disk(s, "beta", 2047)
    tid = submit(c, "npm run build")["id"]
    check(c, tid, "build_disk_pending")
    assert lease(c, a) is lease(c, b) is None
    disk(s, "alpha", 2047)
    check(c, tid, "build_excluded")
    disk(s, "beta", 2048)
    check(c, tid, "awaiting_lease", b)
    assert lease(c, b)["id"] == tid
