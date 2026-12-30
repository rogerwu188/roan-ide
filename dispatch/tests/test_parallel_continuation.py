"""CONT-PARALLEL: a continuation never queues only because its predecessor has not finished.
Public REST and worker protocol on the synthetic CONT-QUOTA site; no network, no real machine."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from test_cont_quota_acceptance import ADMIN, BASE, PROJECT, REPO, WORKER, lease, register, rt, submit, task

A, B = "a" * 40, "b" * 40
POOL = [f"m{i}:w" for i in range(6)]


def stations(c, n=6, adapters=("claude_code", "codex"), **kw):
    for i in range(n):
        register(c, f"m{i}", "w", list(adapters))


def start(c, tid, wid, commit=A, workdir=None):
    r = c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=wid, events=[dict(kind="started", payload={
        "worker_id": wid, "workdir": workdir or f"/w/projects/{PROJECT}/{tid}",
        "repo": {"commit": commit, "base_ref": BASE}})]))
    assert r.is_success, r.text


def finish(c, tid, wid, sha=None, base=A, status="succeeded"):
    branch = f"ar/{PROJECT}-{tid}"
    result = {"final_text": "done", "base_commit": base, "commit_sha": sha or base}
    if sha:
        event = dict(pushed=True, branch=branch, commit_sha=sha)
        result.update(branch=branch, code_changed=True, push=event)
        c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=wid, events=[dict(kind="push", payload=event)]))
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=wid, status=status, result=result, native_session_id="native-" + tid,
        error_code=None if status == "succeeded" else "AGENT_FAILED"))
    assert r.is_success, r.text


def running_root(c, key, wid="m0:w", **kw):
    root = submit(c, key, **(dict(prompt="page step 0", repo=REPO, base_ref=BASE, push=True) | kw))
    assert lease(c, wid)["id"] == root
    return root


def steps(c, key, parent, n, **kw):
    out = []
    for i in range(n):
        parent = submit(c, key, prompt=f"page step {i + 1}", continue_from=parent, **kw)
        out.append(parent)
    return out


@pytest.mark.parametrize("coding", [False, True])
def test_chain_of_five_starts_in_one_pass(rt, coding):
    s, c, key = rt
    stations(c)
    s.db.run("UPDATE projects SET concurrency_limit=6 WHERE name=?", PROJECT)   # the default 5 still applies
    extra = {"task_type": "coding"} if coding else {}
    root = running_root(c, key, **extra)
    start(c, root, "m0:w")
    chain = steps(c, key, root, 5, **extra)
    for tid in chain:
        view = task(c, key, tid)
        assert view["queue_reason"] == "awaiting_lease" and s.get_task(tid)["session_key"] == "continue:" + root
    got = {t["id"]: t for t in (lease(c, w) for w in POOL[1:]) if t}
    assert set(got) == set(chain)
    parent = root
    for tid in chain:
        row, out = s.get_task(tid), got[tid]
        assert row["session_key"] == out["session_key"] == "continue:" + tid
        assert (row["continued_from"], row["parallel_with"], row["parallel_base"]) == (parent, parent, A)
        assert out["base_ref"] == A and not out["native_session_id"] and out["work_subdir"].endswith(tid)
        assert parent in out["prompt"] and A[:10] in out["prompt"] and "前序单还在做，本单与它并行" in out["prompt"]
        assert "回执写清哪些地方依赖前序单" in out["prompt"]
        assert row["base_ref"] == BASE   # the branch it belongs to is still known
        parent = tid
    assert task(c, key, chain[0])["parallel_with"] == root


def test_queue_view_and_slots_have_no_released_rows(rt):
    s, c, key = rt
    root = running_root(c, key, "two:w")
    free, held = submit(c, key, prompt="a", continue_from=root), submit(c, key, prompt="b", continue_from=root, when_busy="wait")
    rows = {t["id"]: t for t in c.get("/v1/tasks", headers=key).json()["tasks"]}
    assert rows[free]["queue_reason"] == "awaiting_lease" and rows[free]["parallel_with"] == root
    assert rows[held]["queue_reason"] == "session_busy" and root in rows[held]["queue_reason_text"]
    assert "when_busy=wait" in rows[held]["queue_reason_text_en"] and rows[held]["session_wait"] == "when_busy"
    data = c.get("/v1/slots", headers=ADMIN).json()
    # Waiting for the previous order in the same session is reported separately, not in 排队.
    assert {(g["queue_reason"], g["detail"], g["count"]) for g in data["queue_reasons"]} == {
        ("awaiting_lease", None, 1)}
    assert data["waiting_previous"] == 1
    wait = data["waiting_previous_tasks"][0]
    assert (wait["id"], wait["predecessor_id"]) == (held, root)


@pytest.mark.parametrize("coding", [False, True])
def test_orders_queued_before_the_upgrade_are_released(rt, coding):
    s, c, key = rt
    stations(c)
    extra = {"task_type": "coding"} if coding else {}
    root = running_root(c, key, **extra)
    chain = steps(c, key, root, 3, **extra)
    s.db.run("UPDATE tasks SET adapter_inherited=NULL, policy_overridden=1 WHERE continued_from IS NOT NULL")
    path = s.db.path
    s.db.conn.close()
    import sqlite3
    raw = sqlite3.connect(path)
    for col in ("when_busy", "parallel_with", "parallel_base", "parallel_worker"):
        raw.execute(f"ALTER TABLE tasks DROP COLUMN {col}")
    raw.commit()
    raw.close()
    s.db = s.DB(path)
    assert {lease(c, w)["id"] for w in POOL[1:4]} == set(chain)


def test_old_explicit_parent_delivery_still_waits(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key, task_type="coding")
    review = submit(c, key, prompt="review", continue_from=root, push=False, require_parent_delivery=True)
    s.db.run("UPDATE tasks SET when_busy=NULL WHERE id=?", review)
    assert not lease(c, "m1:w") and task(c, key, review)["session_wait"] == "delivery"


def test_two_stations_claim_once(rt, monkeypatch):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    child = submit(c, key, prompt="next", continue_from=root)
    real, gate = s.mem_ok, Barrier(2, timeout=20)
    waited = set()

    def together(w, t=None):
        if t and t["id"] == child and w["id"] not in waited:
            waited.add(w["id"])
            gate.wait()
        return real(w, t) if t else real(w)

    monkeypatch.setattr(s, "mem_ok", together)
    monkeypatch.setattr(s, "idle_polls", lambda wid: 0)
    rows = [s.db.one("SELECT * FROM workers WHERE id=?", w) for w in ("m1:w", "m2:w")]
    with ThreadPoolExecutor(2) as pool:
        got = list(pool.map(s.try_lease, rows))
    assert [t["id"] for t in got if t] == [child] and len(waited) == 2
    assert len(s.db.all("SELECT 1 FROM events WHERE task_id=? AND kind='leased'", child)) == 1


def test_nothing_is_stored_when_the_claim_does_not_happen(rt):
    s, c, key = rt
    root = running_root(c, key, "two:w")
    child = submit(c, key, prompt="next", continue_from=root)
    before = s.get_task(child)
    task(c, key, child)
    c.get("/v1/slots", headers=ADMIN)
    assert s.get_task(child) == before


@pytest.mark.parametrize("case", ["wait", "delivery", "push_branch", "custom", "project_session", "local_repo",
                                  "branch_repair", "raw_key"])
def test_still_waits(rt, case):
    s, c, key = rt
    stations(c)
    first, step = dict(prompt="root", repo=REPO, base_ref=BASE, push=True), {}
    if case == "wait":
        step = {"when_busy": "wait"}
    elif case == "delivery":
        step = {"require_parent_delivery": True}
    elif case == "push_branch":
        first["push"] = "feature/one"      # inherited: the same branch
    elif case == "custom":
        first["session_key"] = "my-session"
    elif case == "raw_key":
        first["session_key"] = "continue:mine"
    elif case == "project_session":
        assert c.post(f"/v1/projects/{PROJECT}/sessions", headers=ADMIN, json=dict(
            name="desk", display_name="Desk", worker_id="m0:w", adapter="codex", role="r")).is_success
        first["session"] = "desk"
    elif case == "branch_repair":
        first["task_type"] = "coding"
        step = dict(task_type="coding", base_ref="ar-release", require_parent_delivery=False, push=True)
    root = submit(c, key, **first)
    assert lease(c, "m0:w")["id"] == root
    child = submit(c, key, prompt="next", continue_from=root, **step)
    if case == "local_repo":
        s.db.run("UPDATE tasks SET repo='/srv/code' WHERE id IN (?,?)", root, child)
    assert not any(lease(c, w) for w in POOL)
    view = task(c, key, child)
    assert view["queue_reason"] == ("parent_not_delivered" if case == "delivery" else "session_busy")
    if case not in ("custom", "project_session", "raw_key"):
        assert view["session_wait"] == ("when_busy" if case == "wait" else case)
        assert root in view["queue_reason_text"] and root in view["queue_reason_text_en"]
    assert s.get_task(child)["session_key"] == s.get_task(root)["session_key"]


def test_bad_when_busy_is_refused(rt):
    s, c, key = rt
    assert c.post("/v1/tasks", headers=key, json=dict(prompt="x", when_busy="later")).status_code == 422


def test_waiting_step_follows_its_own_parent(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    middle = submit(c, key, prompt="middle", continue_from=root)
    tail = submit(c, key, prompt="tail", continue_from=middle, when_busy="wait")
    late_root = submit(c, key, prompt="root again", continue_from=root, when_busy="wait")
    assert lease(c, "m1:w")["id"] == middle
    assert not lease(c, "m2:w")
    assert s.get_task(tail)["session_key"] == "continue:" + middle
    assert s.get_task(late_root)["session_key"] == "continue:" + root
    finish(c, middle, "m1:w", B)
    got = lease(c, "m1:w")
    assert got["id"] == tail and got["native_session_id"] == "native-" + middle and not s.get_task(tail)["parallel_with"]
    assert not lease(c, "m2:w")
    finish(c, root, "m0:w", "c" * 40)
    got = lease(c, "m0:w")
    assert got["id"] == late_root and got["native_session_id"] == "native-" + root


@pytest.mark.parametrize("base", ["explicit", "delivered", "own", "unpushed"])
def test_start(rt, base):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    start(c, root, "m0:w")
    if base == "delivered":
        finish(c, root, "m0:w", B)
    elif base == "unpushed":
        # Work left on the first machine only; the next turn's shared directory starts from that local commit.
        s.db.run("UPDATE tasks SET status='succeeded', finished_at=?, result=? WHERE id=?", s.now(),
                 json.dumps({"base_commit": A, "commit_sha": "d" * 40}), root)
    parent = root
    if base in ("delivered", "unpushed"):
        parent = submit(c, key, prompt="serial", continue_from=root)
        assert lease(c, "m0:w")["id"] == parent
        start(c, parent, "m0:w", "d" * 40, workdir="/w/s_shared")
    child = submit(c, key, prompt="next", continue_from=parent, **({"base_ref": "release/9"} if base == "explicit" else {}))
    got = lease(c, "m1:w")
    assert "start_from" not in got and not s.get_task(child)["start_commit"]
    want = {"explicit": "release/9", "delivered": B, "own": A, "unpushed": A}[base]
    assert got["id"] == child and got["base_ref"] == want == s.get_task(child)["parallel_base"]


def test_missing_start_is_a_clear_error(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    start(c, root, "m0:w")
    child = submit(c, key, prompt="next", continue_from=root)
    assert lease(c, "m1:w")["id"] == child
    c.post(f"/w/tasks/{child}/complete", headers=WORKER, json=dict(
        worker_id="m1:w", status="failed", error_code="BASE_REF_NOT_FOUND", error_msg="not in the repository"))
    view = task(c, key, child)
    assert view["status"] == "failed" and view["error_code"] == "BASE_REF_NOT_FOUND"
    assert A[:10] in view["error_msg"] and "base_ref" in view["error_msg"]


@pytest.mark.parametrize("end", ["succeeded", "failed", "cancelled", "child_first"])
def test_parent_end_does_not_touch_the_child(rt, end):
    s, c, key = rt
    stations(c)
    root = running_root(c, key, task_type="coding")
    start(c, root, "m0:w")
    child = submit(c, key, prompt="next", continue_from=root, task_type="coding")
    assert lease(c, "m1:w")["id"] == child
    start(c, child, "m1:w")
    before = s.get_task(child)
    if end == "cancelled":
        assert c.post(f"/v1/tasks/{root}/cancel", headers=key).is_success
    elif end != "child_first":
        finish(c, root, "m0:w", B if end == "succeeded" else None, status=end)
    assert s.get_task(child) == before
    finish(c, child, "m1:w", "c" * 40)
    assert task(c, key, child)["status"] == "succeeded", task(c, key, child)["error_msg"]
    if end == "child_first":
        assert s.get_task(root)["status"] in ("leased", "running")
        finish(c, root, "m0:w", B)
        assert task(c, key, root)["status"] == "succeeded"
    # Each keeps its own chain.
    again = submit(c, key, prompt="after child", continue_from=child)
    assert s.get_task(again)["session_key"] == "continue:" + child


@pytest.mark.parametrize("status", ["failed", "succeeded"])
def test_requeued_parallel_step_stays_parallel(rt, status):
    s, c, key = rt
    stations(c)
    root = running_root(c, key, task_type="coding")
    start(c, root, "m0:w")
    child = submit(c, key, prompt="next", continue_from=root, task_type="coding")
    assert lease(c, "m1:w")["id"] == child
    s.unlease(child, "m1:w")
    finish(c, root, "m0:w", B if status == "succeeded" else None, status=status)
    got = lease(c, "m2:w")
    assert "start_from" not in got and not s.get_task(child)["start_commit"]
    start(c, child, "m2:w")
    assert not s.get_task(child)["start_warning"]
    assert not s.start_point.audit(s, "2000")
    assert got["id"] == child and got["base_ref"] == A and "前序单在本单开工后已结束" in got["prompt"]


def test_cancelled_queued_link_is_looked_past(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    middle = submit(c, key, prompt="middle", continue_from=root)
    tail = submit(c, key, prompt="tail", continue_from=middle)
    assert c.post(f"/v1/tasks/{middle}/cancel", headers=key).is_success
    assert lease(c, "m1:w")["id"] == tail and s.get_task(tail)["parallel_with"] == root


def test_finished_parent_is_unchanged(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    finish(c, root, "m0:w", B)
    child = submit(c, key, prompt="next", continue_from=root)
    got = lease(c, "m0:w")
    assert got["id"] == child and got["session_key"] == "continue:" + root
    assert got["native_session_id"] == "native-" + root and got["base_ref"] == B
    assert got["start_from"] == {"task": root, "commit": B}
    side = submit(c, key, prompt="fork", continue_from=root)
    assert not lease(c, "m1:w")
    assert task(c, key, side)["session_wait"] == "sibling"


def test_limits_are_not_bypassed(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    child = submit(c, key, prompt="next", continue_from=root)
    s.db.run("UPDATE projects SET concurrency_limit=1 WHERE name=?", PROJECT)
    assert task(c, key, child)["queue_reason"] == "awaiting_lease"
    s.db.run("INSERT OR REPLACE INTO repo_denials VALUES(?,?,?)", "m1:w", s.normalize_repo(REPO), s.now(9999))
    assert not lease(c, "m1:w")
    kid = s.get_task(child)["client_key_id"]
    s.db.run("UPDATE client_keys SET revoked_at=? WHERE id=?", s.now(), kid)
    assert not lease(c, "m2:w") and s.get_task(child)["status"] == "queued"
    s.db.run("UPDATE client_keys SET revoked_at=NULL WHERE id=?", kid)
    assert lease(c, "m2:w")["id"] == child


def test_idle_reserve_borrowed_but_inherited_pin_respected_for_ten_seconds(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key, pin_worker="m0:w")
    child = submit(c, key, prompt="next", continue_from=root)
    register(c, "m0", "z", ["claude_code", "codex"])
    s.db.run("UPDATE workers SET max_concurrency=3 WHERE id='m0:w'")
    s.db.run("UPDATE projects SET concurrency_limit=5 WHERE name=?", PROJECT)
    s.db.run("UPDATE projects SET reserved_slots=50 WHERE name='default'")
    assert not lease(c, "m1:w") and not lease(c, "m0:z")
    got = lease(c, "m0:w")
    assert got["id"] == child and s.get_task(child)["parallel_worker"] == "m0:w" and not s.get_task(child)["pin_worker"]
    s.unlease(child, "m0:w")
    assert not lease(c, "m1:w")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-11), child)
    assert lease(c, "m1:w")["id"] == child
    assert s.get_task(root)["worker_id"] == "m0:w"


@pytest.mark.parametrize("queued", [False, True])
def test_private_station(rt, queued):
    s, c, _ = rt
    stations(c)
    s.db.run("UPDATE workers SET max_concurrency=3 WHERE id='m0:w'")
    s.record_pool("m0", "private", [s.ADMIN_KEY_ID], "synthetic")
    root = submit(c, ADMIN, prompt="root", repo=REPO, base_ref=BASE, pin_worker="m0:w", project=PROJECT)
    if not queued:
        assert lease(c, "m0:w")["id"] == root
    child = submit(c, ADMIN, prompt="next", continue_from=root)
    assert s.get_task(child)["pin_worker"] == "m0:w"
    assert not any(lease(c, w) for w in POOL[1:])
    assert {lease(c, "m0:w")["id"] for _ in range(1 + queued)} == {child, root} - (set() if queued else {root})
    assert s.get_task(child)["parallel_with"] == root


def test_station_turned_private_keeps_the_chain(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key)
    child = submit(c, key, prompt="next", continue_from=root)
    s.record_pool("m0", "private", [], "synthetic")
    assert not any(lease(c, w) for w in POOL) and task(c, key, child)["session_wait"] == "private"


def test_brief_is_redacted_and_bounded(rt):
    s, c, key = rt
    stations(c)
    root = running_root(c, key, title="首页", prompt="token: abc123secret " + "长" * 5000)
    child = submit(c, key, prompt="只改页脚", continue_from=root)
    got = lease(c, "m1:w")["prompt"]
    assert "abc123secret" not in got and "首页" in got and "备料中" in got
    assert 3900 < got.count("长") <= 4000 and got.rstrip().endswith("只改页脚")


def test_compat_conversation_key(rt):
    s, c, key = rt
    stations(c)
    first = c.post("/v1/openai/v1/responses", headers=key, json={"model": "auto", "input": "hi", "background": True})
    if first.status_code == 404:
        first = c.post("/v1/openai/responses", headers=key, json={"model": "auto", "input": "hi", "background": True})
    assert first.is_success, first.text
    root = "t_" + first.json()["id"].removeprefix("resp_").removeprefix("t_")
    assert s.get_task(root)["session_key"].startswith("std36-") and lease(c, "m0:w")["id"] == root
    child = submit(c, key, prompt="next", continue_from=root)
    got = lease(c, "m1:w")
    assert got["id"] == child and got["session_key"] == "continue:" + child


def test_timeout_releases_legacy_chain_and_forwarded_addition_in_one_pass(rt):
    s, c, key = rt
    for wid in POOL:
        assert c.post("/w/register", headers=WORKER, json=dict(
            host=wid.split(":")[0], name="w", max_concurrency=1, adapters=["claude_code", "codex"],
            features=["slots", "prep", "task_append_v1"])).is_success
    s.db.run("UPDATE projects SET concurrency_limit=6 WHERE name=?", PROJECT)
    root = running_root(c, key, prompt="A", task_type="coding", max_attempts=1)
    start(c, root, POOL[0])
    added = c.post(f"/v1/tasks/{root}/append", headers=key, json={"prompt": "private addition"})
    assert added.is_success
    chain = []
    parent = root
    for name in "BCDEF":
        parent = submit(c, key, continue_from=parent, prompt=name)
        chain.append(parent)
    s.db.run("UPDATE tasks SET when_busy=NULL WHERE continued_from IS NOT NULL")
    result = dict(base_commit=A, commit_sha=B, code_changed=True, push={"pushed": False})
    done = c.post(f"/w/tasks/{root}/complete", headers=WORKER, json=dict(
        worker_id=POOL[0], status="failed", error_code="RUN_TIMEOUT", result=result))
    assert done.is_success and done.json()["status"] == "failed"
    source = s.get_task(root)
    saved = json.loads(source["result"])
    assert source["error_code"] == "RUN_TIMEOUT" and saved["commit_sha"] == B and not saved["push"]["pushed"]
    forwarded = s.db.one("SELECT task_id FROM task_append_forward WHERE addition_id=?", added.json()["addition"]["id"])
    g = forwarded["task_id"]
    assert s.get_task(g)["title"] == "接续未处理的追加"
    queued = s.db.all("SELECT * FROM tasks WHERE status='queued' ORDER BY rowid")
    assert [t["id"] for t in queued] == [*chain, g]
    assert [t["continued_from"] for t in queued] == [root, *chain[:-1], root]
    assert all(t["session_key"] == "continue:" + root and t["when_busy"] is None for t in queued)
    assert all(t["require_parent_delivery"] == 1 for t in queued[:-1])
    views = {t["id"]: t["queue_reason"] for t in c.get("/v1/tasks", headers=key).json()["tasks"]
             if t["status"] == "queued"}
    groups = c.get("/v1/slots", headers=ADMIN).json()["queue_reasons"]

    got = {job["id"]: job for wid in POOL if (job := lease(c, wid))}
    assert set(got) == {*chain, g}, views
    assert views == dict.fromkeys(got, "awaiting_lease")
    assert sum(g["count"] for g in groups if g["queue_reason"] == "awaiting_lease") == 6
    for tid, job in got.items():
        assert job["session_key"] == "continue:" + tid and not job["native_session_id"]
        assert job["base_ref"] == s.get_task(tid)["parallel_base"] == A
        assert "start_from" not in job and B not in job["prompt"]
        assert "private addition" not in job["prompt"]
    for tid in (chain[0], g):
        assert root in got[tid]["prompt"] and "未交付代码" in got[tid]["prompt"] and "不含" in got[tid]["prompt"]
    assert got[g]["task_append_v1"]


@pytest.mark.parametrize("when_busy", ["parallel", "wait"])
def test_explicit_delivery_wait_explains_failed_parent(rt, when_busy):
    s, c, key = rt
    root = running_root(c, key, "one:w", task_type="coding")
    child = submit(c, key, prompt="requires delivery", continue_from=root,
                   require_parent_delivery=True, when_busy=when_busy)
    finish(c, root, "one:w", status="failed")
    assert not lease(c, "one:w") and not lease(c, "two:w")
    reason = f"前序任务 {root} 失败，需等待其交付代码"
    view = task(c, key, child)
    assert view["queue_reason"] == "parent_not_delivered" and view["queue_reason_text"] == reason
    assert s.waiting_reason(s.get_task(child), s.online_executors())["wait_reason_text"] == reason


@pytest.mark.parametrize("ended", ["failed", "cancelled"])
def test_undelivered_parent_uses_nearest_delivery(rt, ended):
    s, c, key = rt
    root = running_root(c, key, "one:w", task_type="coding")
    finish(c, root, "one:w", B)
    parent = submit(c, key, prompt="middle", continue_from=root)
    assert lease(c, "one:w")["base_ref"] == B
    child = submit(c, key, prompt="wait for end only", continue_from=parent, when_busy="wait")
    assert not lease(c, "two:w")
    if ended == "cancelled":
        assert c.post(f"/v1/tasks/{parent}/cancel", headers=key).is_success
    else:
        finish(c, parent, "one:w", status="failed")
    got = lease(c, "two:w")
    assert got and got["id"] == child and got["base_ref"] == B
    assert parent in got["prompt"] and "未交付代码" in got["prompt"] and "不含" in got["prompt"]


@pytest.mark.parametrize("ended", ["failed", "cancelled"])
def test_siblings_can_pass_an_explicit_waiter_after_parent_ends(rt, ended):
    s, c, key = rt
    root = submit(c, key, prompt="root", repo=REPO, push=True, base_ref=BASE, task_type="coding")
    if ended == "failed":
        assert lease(c, "one:w")["id"] == root
        # A legacy result may have a base_commit but no started event.
        assert c.post(f"/w/tasks/{root}/complete", headers=WORKER, json=dict(
            worker_id="one:w", status="failed", error_code="AGENT_FAILED",
            result=dict(base_commit=A, commit_sha=B))).is_success
    else:
        assert c.post(f"/v1/tasks/{root}/cancel", headers=key).is_success
    held = submit(c, key, prompt="must wait", continue_from=root, require_parent_delivery=True)
    inherit = submit(c, key, prompt="inherit", continue_from=root)
    explicit = submit(c, key, prompt="choose", continue_from=root, base_ref="release/9")
    status = "失败" if ended == "failed" else "已取消"
    reason = f"前序任务 {root} {status}，需等待其交付代码"
    assert task(c, key, held)["queue_reason_text"] == reason
    jobs = {job["id"]: job["base_ref"] for w in ("one:w", "two:w") if (job := lease(c, w))}
    assert jobs == {inherit: A if ended == "failed" else BASE, explicit: "release/9"}
    assert not lease(c, "one:x")
    assert s.get_task(held)["status"] == "queued"


@pytest.mark.parametrize("returned", [False, True])
def test_inherited_parallel_hint_releases_under_pressure(rt, returned):
    s, c, key = rt
    stations(c, 2)
    root = running_root(c, key, pin_worker="m0:w")
    child = submit(c, key, prompt="next", continue_from=root)
    if returned:
        assert lease(c, "m0:w")["id"] == child
        s.unlease(child, "m0:w")
    c.post("/w/heartbeat", headers=WORKER, json={"worker_id": "m0:w", "machine": {
        "mem_avail_mb": 4096, "mem_total_mb": 8192, "mem": {"high": True}}}).raise_for_status()
    got = lease(c, "m1:w")
    assert got["id"] == child and got["native_session_id"] is None
    assert s.get_task(root)["worker_id"] == "m0:w" and s.get_task(root)["status"] == "leased"
