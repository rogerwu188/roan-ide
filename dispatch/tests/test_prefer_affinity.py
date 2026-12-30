"""soft machine preference for independent new orders.

An independent new order (no existing session, no pinned machine, not a continuation) prefers, among
machines that already pass every existing rule (safety, subscription/policy order, allow-list / pool
permission, quota, load, resource class, project fairness, concurrency), the idle machine that most
recently succeeded on the same project or the same kind of order — its local repo mirror and object
cache are already warm. It is only a tie-breaker: a busy, offline, out-of-quota, full, private or
more-loaded preferred machine never makes the order wait; any available worker takes it at once.
Session-bound, pinned and continuation orders are untouched, and no two independent tasks ever share
a writable directory, session or uncommitted work.

  python -m pytest tests/test_prefer_affinity.py
"""
import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer admin-pa"}
WORKER = {"Authorization": "Bearer worker-pa"}


def test_rank_hosts_pure():
    from server import affinity
    task = {"project": "p1", "repo_key": "org/repo", "task_type": "coding", "resource_class": "light"}
    assert affinity.rank_hosts(task, []) == []
    history = [
        {"host": "h-kind", "project": "other", "repo_key": "", "task_type": "coding",
         "resource_class": "light", "finished_at": "2026-12-19T01:00:00Z"},
        {"host": "h-repo", "project": "other", "repo_key": "org/repo", "task_type": "coding",
         "resource_class": "heavy", "finished_at": "2026-12-19T02:00:00Z"},
        {"host": "h-proj-old", "project": "p1", "repo_key": "org/other", "task_type": "other",
         "resource_class": "heavy", "finished_at": "2026-12-19T03:00:00Z"},
        {"host": "h-proj-new", "project": "p1", "repo_key": "org/other", "task_type": "other",
         "resource_class": "heavy", "finished_at": "2026-12-19T04:00:00Z"},
        {"host": "h-proj-new", "project": "p1", "repo_key": "org/other", "task_type": "other",
         "resource_class": "heavy", "finished_at": "2026-12-19T00:00:00Z"},
        {"host": "", "project": "p1", "repo_key": "org/repo", "task_type": "coding",
         "resource_class": "light", "finished_at": "2026-12-19T05:00:00Z"},
    ]
    # project match first (most recent first), then same repo; one entry per host
    assert affinity.rank_hosts(task, history) == ["h-proj-new", "h-proj-old", "h-repo"]
    # a task with no repo matches only the same project or the same task type + resource class
    bare = {"project": "p9", "repo_key": "", "task_type": "coding", "resource_class": "light"}
    assert affinity.rank_hosts(bare, history) == ["h-kind"]
    bare_heavy = {"project": "p9", "repo_key": "", "task_type": "coding", "resource_class": "heavy"}
    assert affinity.rank_hosts(bare_heavy, history) == ["h-repo"]
    assert affinity.rank_hosts({"project": "p9", "repo_key": "", "task_type": "other",
                                "resource_class": "heavy"}, history) == ["h-proj-new", "h-proj-old"]


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-pa")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-pa")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "db")), raising=False)
    for repo in ("org/repo", "org/shared"):
        s.project_repositories.grant(s.db, "default", repo, repo)
    s.polling.clear()
    c = TestClient(s.app, headers=ADMIN)
    try:
        yield s, c
    finally:
        s.polling.clear()
        c.close()
        s.db.conn.close()


def add_host(c, host, adapters=("codex",), features=("slots", "prep")):
    wid = host + ":w"
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=5,
               adapters=list(adapters), features=list(features)))
    assert r.is_success, r.text
    return wid


def submit(c, **kw):
    body = dict(prompt="job", title="代码任务", max_attempts=1, **kw)
    r = c.post("/v1/tasks", json=body)
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, wid):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]


def finish(c, wid, tid, status="succeeded"):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json={"worker_id": wid, "status": status})
    assert r.is_success, r.text
    return r.json()


def succeed(s, c, wid, **kw):
    """Run one order to success on this worker (real lease + complete path)."""
    s.polling.clear()
    tid = submit(c, **kw)
    got = lease(c, wid)
    assert got and got["id"] == tid, got
    finish(c, wid, tid)
    return tid


def poll(s, *wids):
    """Simulate idle long-pollers (workers waiting on /w/lease)."""
    s.polling.clear()
    for wid in wids:
        s.polling[wid] = 1


# ---------------------------------------------------------------- the preference itself

def test_prefers_recent_success_machine(rt):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    succeed(s, c, a, repo="org/repo")
    poll(s, a, b)
    tid = submit(c, repo="org/repo")
    # b is equally eligible but has no warm cache for this project/kind: it yields to idle a
    assert lease(c, b) is None
    got = lease(c, a)
    assert got and got["id"] == tid


@pytest.fixture
def broadcast(rt, monkeypatch):
    # Keep the ordered HTTP calls inside a single 150 ms preference window.
    # The separate wall-clock tests exercise real wake-ups, including timeout.
    from datetime import datetime, timedelta
    from itertools import count
    s = rt[0]
    stamp = datetime.fromisoformat(s.now())
    ticks = count()
    monkeypatch.setattr(s, "now", lambda offset=0: (
        stamp + timedelta(seconds=offset, microseconds=next(ticks))).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))


def test_most_recent_success_wins(rt, broadcast):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    succeed(s, c, a, repo="org/repo")
    succeed(s, c, b, repo="org/repo")
    poll(s, a, b)
    tid = submit(c, repo="org/repo")
    assert lease(c, a) is None             # b succeeded later on the same repo
    assert lease(c, b)["id"] == tid


def test_project_match_and_kind_scope(rt, broadcast):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    s.op_project_create(s.ProjectIn(name="alpha"))
    s.op_project_create(s.ProjectIn(name="beta"))
    succeed(s, c, a, project="alpha")
    # same project, no repo: a is preferred over b even though b succeeded later elsewhere
    succeed(s, c, b, project="beta")
    poll(s, a, b)
    t1 = submit(c, project="alpha")
    assert lease(c, b) is None and lease(c, a)["id"] == t1
    finish(c, a, t1)

    # same repo under another project counts as the same kind -> a preferred
    s.op_project_create(s.ProjectIn(name="gamma"))
    s.project_repositories.grant(s.db, "gamma", "org/shared", "org/shared")
    succeed(s, c, a, repo="org/shared")
    poll(s, a, b)
    t2 = submit(c, project="gamma", repo="org/shared")
    assert lease(c, b) is None and lease(c, a)["id"] == t2
    finish(c, a, t2)

    # different repo and a project with no success history: no preference, b takes it at once
    s.op_project_create(s.ProjectIn(name="delta"))
    s.project_repositories.grant(s.db, "delta", "org/other", "org/other")
    poll(s, a, b)
    t3 = submit(c, project="delta", repo="org/other")
    assert lease(c, b)["id"] == t3


def test_failed_orders_do_not_attract(rt):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    succeed(s, c, a, repo="org/repo")
    s.polling.clear()
    tid = submit(c, repo="org/repo")
    assert lease(c, a)["id"] == tid
    finish(c, a, tid, status="failed")
    poll(s, a, b)
    t2 = submit(c, repo="org/repo")
    # a is still the only successful machine; a failure on b adds nothing
    assert lease(c, b) is None and lease(c, a)["id"] == t2


# ---------------------------------------------------------------- never blocks: immediate fallback

@pytest.mark.parametrize("why", ["not_polling", "offline", "quota", "slots_full", "private", "more_loaded"])
def test_preferred_unavailable_is_taken_by_available_worker_at_once(rt, why):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    succeed(s, c, a, repo="org/repo")
    if why == "offline":
        poll(s, a, b)
        s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", s.now(-3600), a)
    elif why == "quota":
        poll(s, a, b)
        s.db.run("INSERT OR REPLACE INTO adapter_usage(host,adapter,quota_until) VALUES('a','codex',?)",
                 s.now(3600))
        assert "codex" in s.blocked_adapters("a")
    elif why == "slots_full":
        poll(s, a, b)
        s.db.run("INSERT OR REPLACE INTO machine_slots(host,adapter,slots,updated_at) VALUES('a','codex',0,?)",
                 s.now())
    elif why == "private":
        poll(s, a, b)
        s.record_pool("a", "private", [], "admin")
    elif why == "more_loaded":
        # a carries two running orders, b none: load rule stays in force
        s.polling.clear()
        for _ in range(2):   # pinned: an earlier change would otherwise leave them to the idle b while building the load
            tid = submit(c, repo="org/repo", worker_id=a)
            assert lease(c, a)["id"] == tid
        poll(s, a, b)
    else:  # not_polling: a has no worker waiting on /w/lease
        poll(s, b)
    tid = submit(c, repo="org/repo")
    got = lease(c, b)
    assert got and got["id"] == tid, (why, got)


def test_policy_rank_and_subscription_still_win(rt):
    s, c = rt
    sub, paid = add_host(c, "sub", adapters=("codex",)), add_host(c, "paid", adapters=("codex",))
    # paid recently succeeded; sub is a subscription account and ranks higher in policy
    s.db.run("INSERT OR IGNORE INTO adapter_usage(host,adapter) VALUES('paid','codex')")
    s.db.run("UPDATE adapter_usage SET account_auto='relay' WHERE host='paid' AND adapter='codex'")
    succeed(s, c, paid, repo="org/repo")
    poll(s, sub, paid)
    tid = submit(c, repo="org/repo")
    assert lease(c, paid) is None, "higher-policy subscription machine must still take the order"
    assert lease(c, sub)["id"] == tid


# ---------------------------------------------------------------- untouched protocols

def test_pinned_and_continuation_keep_their_machine(rt):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    parent = succeed(s, c, a, repo="org/repo")
    # pinned to b: a's warm cache never pulls it away
    poll(s, a, b)
    pinned = submit(c, repo="org/repo", worker_id=b)
    assert lease(c, a) is None
    assert lease(c, b)["id"] == pinned
    finish(c, b, pinned)
    # continuation of the order made on a stays on a's session (follow-up keeps session affinity)
    poll(s, a, b)
    follow = submit(c, continue_from=parent)
    assert s.get_task(follow)["session_key"]
    assert lease(c, b) is None
    assert lease(c, a)["id"] == follow


def test_project_session_step_stays_in_its_session(rt):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    s.op_project_create(s.ProjectIn(name="alpha"))
    succeed(s, c, a, project="alpha")
    s.polling.clear()
    # open a project session on b through the real path
    r = c.post("/v1/projects/alpha/sessions", json={"name": "work1", "worker": b, "adapter": "codex",
                                                    "role": "review", "display_name": "work1"})
    assert r.status_code == 201, r.text
    poll(s, b)
    first = submit(c, project="alpha", session="work1")
    got = lease(c, b)
    assert got and got["id"] == first
    finish(c, b, first)
    poll(s, a, b)
    step = submit(c, project="alpha", session="work1")
    # a has the project's warm cache but the step belongs to b's project session
    assert lease(c, a) is None
    assert lease(c, b)["id"] == step


# ---------------------------------------------------------------- concurrency, priority, isolation

def test_concurrent_workers_claim_once(rt):
    from concurrent.futures import ThreadPoolExecutor
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    succeed(s, c, a, repo="org/repo")
    poll(s, a, b)
    tid = submit(c, repo="org/repo")

    def grab(wid):
        client = TestClient(s.app, headers=ADMIN)
        try:
            return client.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(grab, [a, b, a, b]))
    claimed = [r for r in results if r]
    assert len(claimed) == 1 and claimed[0]["id"] == tid, results
    assert s.get_task(tid)["worker_id"] in (a, b)


def test_priority_fairness_and_quota_unchanged(rt):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b", adapters=("claude_code",))
    succeed(s, c, a, repo="org/repo")
    # higher priority (smaller number) first regardless of affinity
    poll(s, b)
    low = submit(c, repo="org/repo", priority=8)
    high = submit(c, repo="org/repo", priority=1)
    assert lease(c, b)["id"] == high
    assert lease(c, b)["id"] == low
    # separate tasks get separate work subdirs: no shared writable directory
    t1 = s.get_task(high)
    t2 = s.get_task(low)
    assert t1["workdir"] is None and t2["workdir"] is None
    assert high != low
    # With no competing order the project may borrow the free slot.
    s.op_project_create(s.ProjectIn(name="gamma"))
    s.db.run("UPDATE projects SET concurrency_limit=1 WHERE name='gamma'")
    s.polling.clear()
    g1 = submit(c, project="gamma")
    g2 = submit(c, project="gamma")
    assert lease(c, a)["id"] == g1
    poll(s, b)
    assert lease(c, b)["id"] == g2
    assert s.get_task(g1)["status"] == "leased"

def test_stuck_preferred_request_releases_the_order(rt, broadcast):
    s, c = rt
    a, b = add_host(c, "a"), add_host(c, "b")
    succeed(s, c, a, repo="org/repo")
    poll(s, a, b)
    tid = submit(c, repo="org/repo")
    assert lease(c, b) is None
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-.16), tid)
    assert lease(c, b)["id"] == tid
    assert lease(c, a) is None
