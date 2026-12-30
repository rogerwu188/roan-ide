"""LEASE-DIAG: admin-only, opt-in, bounded in-memory lease/heartbeat diagnostics on list_workers.

Facts only (times, counts, fixed enums), in memory since the server process started; no task, file,
account, parameter or content; heartbeat and lease polling kept apart; no root-cause inference; no
change to admission, queue order, handoff, lease policy, timeouts or pages.
Isolated in-process FastAPI TestClient, throwaway SQLite, synthetic data only.
"""
import asyncio
import json
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from server import lease_diag as ld

ADMIN_TOKEN = "admin-lease-diag"
WORKER_TOKEN = "worker-lease-diag"
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?Z$")
ENUMS = set(ld.PHASES) | set(ld.RUNTIME_STATES) | set(ld.ACTIVITY_STATES) | {"server_start"}
KEYS = {
    "diagnostics": {"window_seconds", "bucket_seconds", "max_buckets", "since", "restart_boundary",
                    "lease", "heartbeat", "minutes", "runtime"},
    "lease": {"last_request_at", "last_accepted_at", "last_disconnect_return_at", "active_long_polls",
              "requests", "accepted", "disconnect_returns", "state"},
    "heartbeat": {"last_request_at", "requests", "state"},
    "minute": {"minute", "lease_requests", "accepted", "disconnect_returns", "heartbeats"},
    "runtime": {"state", "reported_at", "age_s", "limit", "running", "waiting", "phase"},
    "meta": {"window_seconds", "bucket_seconds", "max_buckets", "since", "restart_boundary"},
}


@pytest.fixture(scope="module")
def server_client(tmp_path_factory):
    """No lifespan here (the MCP session manager is single-use per process and shared with other modules);
    the per-test fixture sets its own throwaway DB, and the MCP tool is called directly as the bearer user."""
    tmp = tmp_path_factory.mktemp("leasediag")
    mp = pytest.MonkeyPatch()
    mp.setenv("AGENT_RUNTIME_API_KEY", ADMIN_TOKEN)
    mp.setenv("AGENT_RUNTIME_WORKER_TOKEN", WORKER_TOKEN)
    mp.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    mp.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp / "none"))
    mp.setenv("AGENT_RUNTIME_DB", str(tmp / "boot.db"))
    from server import app as s
    c = TestClient(s.app, headers=ADMIN)
    yield s, c
    c.close()
    mp.undo()


@pytest.fixture
def rt(tmp_path, monkeypatch, server_client):
    s, c = server_client
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", ADMIN_TOKEN)
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", WORKER_TOKEN)
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "db"))
    old = s.db
    old_diag = s.lease_diag_mod.LEASE_DIAG
    old_polling = s.polling
    s.db = s.DB(str(tmp_path / "db"))
    s.lease_diag_mod.LEASE_DIAG = s.lease_diag_mod.LeaseDiagnostics()
    s.lease_diag_mod.LEASE_DIAG.start(s.now())
    s.polling = {}
    try:
        yield s, c
    finally:
        s.db.conn.close()
        s.db = old
        s.lease_diag_mod.LEASE_DIAG = old_diag
        s.polling = old_polling


def register(c, host="a", name="w", adapters=("codex",), maxc=4, features=("lease_diag",)):
    code = c.post("/v1/enroll", headers=ADMIN, json={}).json()["code"]
    tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
    h = {"Authorization": "Bearer " + tok}
    r = c.post("/w/register", headers=h, json={"name": name, "host": host, "adapters": list(adapters),
                                              "max_concurrency": maxc, "features": list(features)})
    assert r.status_code == 200, r.text
    return r.json()["worker_id"], h


def submit(c, **kw):
    r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "synthetic job", **kw})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def diag_all(c, headers=None):
    r = c.get("/v1/workers?diagnostics=1", headers=headers or ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def diag_of(c, wid, headers=None):
    data = diag_all(c, headers)
    return data, {w["id"]: w for w in data["workers"]}[wid]["diagnostics"]


def mcp_raw(s, token, name, **args):
    """Call an MCP tool as the user this Bearer token maps to (same mapping as the /mcp Bearer guard)."""
    from server import mcp_app
    user = s.bearer_user(token)
    ctx = mcp_app.CURRENT_USER.set(user)
    try:
        try:
            res = asyncio.run(s.mcp_server.call_tool(name, args))
        except Exception as e:   # ToolError from a REST error inside the tool
            return {"isError": True, "content": [{"text": str(e)}]}
    finally:
        mcp_app.CURRENT_USER.reset(ctx)
    is_err = bool(getattr(res, "is_error", False) or getattr(res, "isError", False))
    content = getattr(res, "content", None) or []
    structured = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
    if is_err:
        return {"isError": True, "content": [{"text": content[0].text if content else ""}]}
    if structured is None:
        structured = json.loads(content[0].text)
    return {"isError": False, "structuredContent": structured}


def mcp(s, token, name, **args):
    res = mcp_raw(s, token, name, **args)
    assert not res.get("isError"), res
    return res["structuredContent"]


def _request(disconnect_after=None):
    state = {"n": 0}

    async def is_disconnected():
        state["n"] += 1
        return disconnect_after is not None and state["n"] >= disconnect_after
    return SimpleNamespace(is_disconnected=is_disconnected)


def check_facts_only(d):
    """Every key and value in the diagnostics block is a fixed key, a time, a count/bool or a fixed enum."""
    def walk(node, kind):
        assert set(node) == KEYS[kind], (kind, set(node))
        for k, v in node.items():
            if kind == "diagnostics" and k in ("lease", "heartbeat", "runtime"):
                walk(v, k)
            elif kind == "diagnostics" and k == "minutes":
                assert isinstance(v, list) and len(v) <= ld.MAX_BUCKETS
                for row in v:
                    walk(row, "minute")
            elif v is None or isinstance(v, (bool, int)):
                continue
            else:
                assert isinstance(v, str), (k, v)
                assert v in ENUMS or TIME_RE.fullmatch(v), (k, v)
    walk(d, "diagnostics")


def test_opt_in_shape_default_unchanged_and_admin_mcp(rt):
    s, c = rt
    wid, _ = register(c)
    # existing default shape and entries untouched
    r = c.get("/v1/workers", headers=ADMIN)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"workers", "shared_token", "server"}
    assert "diagnostics" not in body["workers"][0]
    # opt-in adds bounded metadata and per-worker diagnostics
    data = diag_all(c)
    assert set(data) == {"workers", "shared_token", "server", "diagnostics"}
    meta = data["diagnostics"]
    assert set(meta) == KEYS["meta"]
    assert (meta["window_seconds"], meta["bucket_seconds"], meta["max_buckets"]) == (1800, 60, 30)
    assert meta["restart_boundary"] == "server_start" and meta["since"] == s.lease_diag_mod.LEASE_DIAG.started_at
    w = {x["id"]: x for x in data["workers"]}[wid]
    d = w["diagnostics"]
    check_facts_only(d)
    assert (d["window_seconds"], d["bucket_seconds"], d["max_buckets"]) == (1800, 60, 30)
    assert d["since"] == meta["since"] and d["restart_boundary"] == "server_start"
    assert d["lease"] == {"last_request_at": None, "last_accepted_at": None, "last_disconnect_return_at": None,
                          "active_long_polls": 0, "requests": 0, "accepted": 0, "disconnect_returns": 0,
                          "state": "none_in_window"}
    assert d["heartbeat"] == {"last_request_at": None, "requests": 0, "state": "none_in_window"}
    assert d["minutes"] == []
    # a worker that advertises the feature but has not reported yet is missing, never zeros
    assert d["runtime"] == {"state": "missing", "reported_at": None, "age_s": None, "limit": None,
                            "running": None, "waiting": None, "phase": None}
    # MCP list_workers: default shape unchanged, opt-in matches REST
    tool = next(t for t in asyncio.run(s.mcp_server.list_tools()) if t.name == "list_workers")
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", {})
    assert "diagnostics" in schema["properties"] and "diagnostics" not in schema.get("required", [])
    m = mcp(s, ADMIN_TOKEN, "list_workers")
    assert set(m) == {"workers", "shared_token", "server"} and "diagnostics" not in m["workers"][0]
    md = mcp(s, ADMIN_TOKEN, "list_workers", diagnostics=True)
    assert md["diagnostics"] == meta
    assert {x["id"]: x for x in md["workers"]}[wid]["diagnostics"] == d
    # in-memory only: no new table or workers column
    tables = {r["name"] for r in s.db.all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not any("diag" in n for n in tables)
    cols = {r["name"] for r in s.db.all("PRAGMA table_info(workers)")}
    assert not any("diag" in col or "lease_state" in col for col in cols)


def test_lease_and_heartbeat_are_separate_and_only_authenticated(rt):
    s, c = rt
    wid, h = register(c)
    # unauthenticated requests never count
    bad = {"Authorization": "Bearer not-a-token"}
    assert c.post("/w/lease?wait=0", headers=bad, json={"worker_id": wid}).status_code == 401
    assert c.post("/w/heartbeat", headers=bad, json={"worker_id": wid}).status_code == 401
    _, d = diag_of(c, wid)
    assert d["lease"]["requests"] == 0 and d["heartbeat"]["requests"] == 0
    # authenticated lease poll
    r = c.post("/w/lease?wait=0", headers=h, json={"worker_id": wid})
    assert r.status_code == 200 and r.json() == {"task": None}
    _, d = diag_of(c, wid)
    assert d["lease"]["requests"] == 1 and d["lease"]["state"] == "observed"
    assert d["lease"]["last_request_at"] is not None
    assert d["lease"]["accepted"] == 0 and d["lease"]["disconnect_returns"] == 0
    assert d["lease"]["active_long_polls"] == 0
    # the existing worker heartbeat timestamp is written by /w/lease, yet the heartbeat diagnostics stay empty
    assert s.db.one("SELECT last_heartbeat_at FROM workers WHERE id=?", wid)["last_heartbeat_at"] is not None
    assert d["heartbeat"] == {"last_request_at": None, "requests": 0, "state": "none_in_window"}
    first_lease = d["lease"]["last_request_at"]
    # a heartbeat is counted apart and never substitutes for a lease poll
    assert c.post("/w/heartbeat", headers=h, json={"worker_id": wid}).status_code == 200
    _, d = diag_of(c, wid)
    assert d["heartbeat"]["requests"] == 1 and d["heartbeat"]["state"] == "observed"
    assert d["heartbeat"]["last_request_at"] is not None
    assert d["lease"]["requests"] == 1 and d["lease"]["last_request_at"] == first_lease
    hb_at = d["heartbeat"]["last_request_at"]
    # and a lease poll never counts as a heartbeat
    assert c.post("/w/lease?wait=0", headers=h, json={"worker_id": wid}).status_code == 200
    _, d = diag_of(c, wid)
    assert d["lease"]["requests"] == 2 and d["heartbeat"]["requests"] == 1
    assert d["heartbeat"]["last_request_at"] == hb_at
    check_facts_only(d)
    # per-minute rows add up to the totals and each minute is bounded
    assert 1 <= len(d["minutes"]) <= ld.MAX_BUCKETS
    assert sum(m["lease_requests"] for m in d["minutes"]) == d["lease"]["requests"]
    assert sum(m["heartbeats"] for m in d["minutes"]) == d["heartbeat"]["requests"]
    assert sum(m["accepted"] for m in d["minutes"]) == d["lease"]["accepted"]
    assert sum(m["disconnect_returns"] for m in d["minutes"]) == d["lease"]["disconnect_returns"]
    for m in d["minutes"]:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00Z", m["minute"])


def test_accepted_disconnect_returns_active_polls_and_no_content(rt):
    s, c = rt
    wid, h = register(c, maxc=8)
    markers = ["SECRET-TITLE-77", "SECRET-PROMPT-88", "alice@example.invalid"]
    t1 = submit(c, title=markers[0], prompt=markers[1], submitter=markers[2], pin_worker=wid)
    r = c.post("/w/lease?wait=0", headers=h, json={"worker_id": wid})
    assert r.status_code == 200 and r.json()["task"]["id"] == t1
    _, d = diag_of(c, wid)
    assert d["lease"]["requests"] == 1 and d["lease"]["accepted"] == 1
    assert d["lease"]["disconnect_returns"] == 0
    assert d["lease"]["last_accepted_at"] is not None and d["lease"]["last_disconnect_return_at"] is None
    # a lease handed out and then returned because the poller disconnected is counted apart
    t2 = submit(c, prompt="second synthetic", pin_worker=wid)
    assert asyncio.run(s.lease(s.WorkerIn(worker_id=wid), _request(disconnect_after=2), wait=0)) == {"task": None}
    assert s.get_task(t2)["status"] == "queued" and s.get_task(t2)["worker_id"] is None
    _, d = diag_of(c, wid)
    assert d["lease"]["accepted"] == 1 and d["lease"]["disconnect_returns"] == 1
    assert d["lease"]["last_disconnect_return_at"] is not None
    # the queued task can be leased normally afterwards
    r = c.post("/w/lease?wait=0", headers=h, json={"worker_id": wid})
    assert r.status_code == 200 and r.json()["task"]["id"] == t2
    _, d = diag_of(c, wid)
    assert d["lease"]["accepted"] == 2 and d["lease"]["disconnect_returns"] == 1
    # two concurrent long polls are visible while they are open, then zero
    async def scenario():
        tok = s.CUR_USER.set({"role": "admin", "via": "key"})
        try:
            polls = [asyncio.create_task(s.lease(s.WorkerIn(worker_id=wid), _request(), wait=1))
                     for _ in range(2)]
            await asyncio.sleep(0.2)
            out = s.op_workers(diagnostics=True)
            live = {w["id"]: w for w in out["workers"]}[wid]["diagnostics"]
            assert live["lease"]["active_long_polls"] == 2
            await asyncio.gather(*polls)
            after = s.op_workers(diagnostics=True)
            done = {w["id"]: w for w in after["workers"]}[wid]["diagnostics"]
            assert done["lease"]["active_long_polls"] == 0
        finally:
            s.CUR_USER.reset(tok)
    asyncio.run(scenario())
    _, d = diag_of(c, wid)
    assert d["lease"]["active_long_polls"] == 0
    blob = json.dumps(d)
    for secret in markers + [t1, t2]:
        assert secret not in blob, secret
    check_facts_only(d)


def test_same_host_multiple_workers_stay_separate(rt):
    s, c = rt
    w1, h1 = register(c, host="shared", name="w1")
    w2, h2 = register(c, host="shared", name="w2")
    assert w1 != w2
    t = submit(c, pin_worker=w1)
    assert c.post("/w/lease?wait=0", headers=h1, json={"worker_id": w1}).json()["task"]["id"] == t
    assert c.post("/w/heartbeat", headers=h2, json={"worker_id": w2, "lease_state": {
        "limit": 3, "running": 1, "waiting": True, "phase": "waiting"}}).status_code == 200
    data = diag_all(c)
    rows = {w["id"]: w for w in data["workers"]}
    d1, d2 = rows[w1]["diagnostics"], rows[w2]["diagnostics"]
    assert d1["lease"]["requests"] == 1 and d1["lease"]["accepted"] == 1
    assert d1["heartbeat"]["requests"] == 0 and d1["runtime"]["state"] == "missing"
    assert d2["lease"]["requests"] == 0 and d2["lease"]["accepted"] == 0
    assert d2["heartbeat"]["requests"] == 1 and d2["runtime"]["state"] == "reported"
    assert (d2["runtime"]["limit"], d2["runtime"]["running"], d2["runtime"]["waiting"], d2["runtime"]["phase"]) == \
        (3, 1, True, "waiting")
    assert d1["lease"]["active_long_polls"] == 0 and d2["lease"]["active_long_polls"] == 0
    # existing shared-host capacity figures still agree (no scheduling change)
    for wid in (w1, w2):
        assert rows[wid]["slot_total"] == rows[w2]["slot_total"]


def test_runtime_report_strict_optional_and_old_workers_compatible(rt):
    s, c = rt
    wid, h = register(c, features=("lease_diag",))
    old_wid, old_h = register(c, host="b", name="old", features=())
    # old worker (does not advertise the feature) keeps working; no report is expected of it
    assert c.post("/w/heartbeat", headers=old_h, json={"worker_id": old_wid}).status_code == 200
    _, old_d = diag_of(c, old_wid)
    assert old_d["runtime"]["state"] == "not_reported"
    assert (old_d["runtime"]["limit"], old_d["runtime"]["running"], old_d["runtime"]["waiting"],
            old_d["runtime"]["phase"], old_d["runtime"]["reported_at"]) == (None, None, None, None, None)
    # new worker reports the optional fixed shape
    good = {"limit": 5, "running": 2, "waiting": False, "phase": "running"}
    assert c.post("/w/heartbeat", headers=h, json={"worker_id": wid, "lease_state": good}).status_code == 200
    _, d = diag_of(c, wid)
    rs = d["runtime"]
    assert (rs["state"], rs["limit"], rs["running"], rs["waiting"], rs["phase"]) == ("reported", 5, 2, False, "running")
    assert rs["reported_at"] is not None and rs["age_s"] == 0
    stored_at = rs["reported_at"]
    # extra/personal keys, bad types, unknown enums or a non-object drop the whole report; heartbeat still 200
    bads = [
        good | {"task_id": "t_secret_1"}, good | {"path": "/Users/alice/project"},
        good | {"email": "alice@example.invalid"}, good | {"token": "tok-secret"},
        {"limit": True, "running": 0, "waiting": False, "phase": "idle"},
        {"limit": 5, "running": -1, "waiting": False, "phase": "idle"},
        {"limit": 5, "running": 0, "waiting": "yes", "phase": "idle"},
        {"limit": 5, "running": 0, "waiting": False, "phase": "stuck"},
        {"limit": 5, "running": 0, "waiting": False},
        "garbage", [1, 2, 3], 7,
    ]
    for bad in bads:
        r = c.post("/w/heartbeat", headers=h, json={"worker_id": wid, "lease_state": bad})
        assert r.status_code == 200, (bad, r.text)
        _, d = diag_of(c, wid)
        rs = d["runtime"]
        assert (rs["state"], rs["reported_at"], rs["limit"], rs["running"], rs["waiting"], rs["phase"]) == \
            ("reported", stored_at, 5, 2, False, "running"), bad
    blob = json.dumps(d)
    for secret in ("t_secret_1", "/Users/alice", "alice@example.invalid", "tok-secret"):
        assert secret not in blob
    # every fixed phase is accepted
    for phase in ld.PHASES:
        rep = {"limit": 3, "running": 3 if phase == "at_limit" else 1,
               "waiting": phase == "waiting", "phase": phase}
        assert c.post("/w/heartbeat", headers=h, json={"worker_id": wid, "lease_state": rep}).status_code == 200
        _, d = diag_of(c, wid)
        assert d["runtime"]["state"] == "reported" and d["runtime"]["phase"] == phase
        assert d["runtime"]["waiting"] is (phase == "waiting")
    check_facts_only(d)


def test_restart_stale_missing_and_server_restart_boundary(rt, monkeypatch):
    s, c = rt
    wid, h = register(c, features=("lease_diag",))
    tick = SimpleNamespace(t=0)
    origin = s.datetime.now(s.timezone.utc)
    monkeypatch.setattr(s, "now", lambda offset=0: (origin + s.timedelta(seconds=tick.t + offset)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"))
    dg = s.lease_diag_mod.LEASE_DIAG
    dg.start(s.now())

    def view():
        tok = s.CUR_USER.set({"role": "admin", "via": "key"})
        try:
            return {w["id"]: w for w in s.op_workers(diagnostics=True)["workers"]}[wid]["diagnostics"]
        finally:
            s.CUR_USER.reset(tok)

    # advertised, never reported since start -> missing (distinct from old worker's not_reported)
    assert view()["runtime"]["state"] == "missing"
    # fresh report
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id=wid, lease_state={
        "limit": 4, "running": 1, "waiting": True, "phase": "waiting"})))
    v = view()
    assert v["runtime"]["state"] == "reported" and v["runtime"]["age_s"] == 0
    # expired report -> stale, facts kept but marked stale (heartbeat never counts as a lease poll)
    tick.t = ld.REPORT_STALE_SECONDS + 1
    v = view()
    assert v["runtime"]["state"] == "stale"
    assert v["runtime"]["age_s"] == ld.REPORT_STALE_SECONDS + 1
    assert (v["runtime"]["limit"], v["runtime"]["phase"]) == (4, "waiting")
    assert v["lease"]["requests"] == 0 and v["lease"]["last_request_at"] is None
    assert v["heartbeat"]["requests"] == 1   # the heartbeat is counted apart, never as a lease poll
    # a fresh report clears stale
    tick.t += 5
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id=wid, lease_state={
        "limit": 4, "running": 0, "waiting": False, "phase": "idle"})))
    v = view()
    assert v["runtime"]["state"] == "reported" and v["runtime"]["phase"] == "idle"
    # worker restart (re-registration of the same worker id) discards the previous process report
    tick.t += 1
    r = c.post("/w/register", headers=h, json={"name": "w", "host": "a", "adapters": ["codex"],
                                              "max_concurrency": 4, "features": ["lease_diag"]})
    assert r.status_code == 200, r.text
    v = view()
    assert v["runtime"]["state"] == "restart" and v["runtime"]["reported_at"] is None
    assert v["runtime"]["limit"] is None and v["runtime"]["phase"] is None
    # next report from the new process -> reported again
    tick.t += 1
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id=wid, lease_state={
        "limit": 6, "running": 2, "waiting": False, "phase": "running"})))
    v = view()
    assert v["runtime"]["state"] == "reported" and v["runtime"]["limit"] == 6
    # observed lease poll, then the server process restarts: explicit boundary clears everything before it
    tick.t += 2
    asyncio.run(s.lease(s.WorkerIn(worker_id=wid), _request(), wait=0))
    v = view()
    assert v["lease"]["requests"] == 1 and v["lease"]["last_request_at"] is not None
    tick.t += 10
    new_since = s.now()
    dg.start(new_since)
    v = view()
    assert v["since"] == new_since
    assert v["lease"]["requests"] == 0 and v["lease"]["last_request_at"] is None
    assert v["lease"]["state"] == "none_in_window" and v["minutes"] == []
    assert v["heartbeat"]["requests"] == 0 and v["heartbeat"]["state"] == "none_in_window"
    assert v["runtime"]["state"] == "missing"
    check_facts_only(v)


def test_window_per_minute_expiry_cleanup_bounds_and_lru():
    base = 1_800_000_000.0   # exact minute boundary
    d = ld.LeaseDiagnostics()
    d.start(ld.stamp(base))
    # same minute aggregates into one row
    for i in range(3):
        d.record_lease_request("w", ld.stamp(base + 10 + i))
    d.record_heartbeat("w", ld.stamp(base + 20))
    v = d.worker_view("w", features=[ld.FEATURE], at=ld.stamp(base + 30))
    assert v["minutes"] == [{"minute": ld.minute_label(base), "lease_requests": 3, "accepted": 0,
                             "disconnect_returns": 0, "heartbeats": 1}]
    assert v["lease"]["requests"] == 3 and v["heartbeat"]["requests"] == 1
    # 40 minutes of activity: never more than 30 minute buckets, totals only the window
    d2 = ld.LeaseDiagnostics()
    d2.start(ld.stamp(base))
    for m in range(40):
        d2.record_lease_request("w2", ld.stamp(base + m * 60 + 5))
    v2 = d2.worker_view("w2", features=[ld.FEATURE], at=ld.stamp(base + 39 * 60 + 10))
    assert len(v2["minutes"]) == ld.MAX_BUCKETS == 30
    assert v2["minutes"][0]["minute"] == ld.minute_label(base + 10 * 60)
    assert v2["lease"]["requests"] == 30
    assert v2["lease"]["last_request_at"] == ld.stamp(base + 39 * 60 + 5)
    # expired data and the idle worker entry are cleaned up
    later = base + 39 * 60 + 5 + ld.WINDOW_SECONDS + 1
    v3 = d2.worker_view("w2", features=[ld.FEATURE], at=ld.stamp(later))
    assert v3["minutes"] == [] and v3["lease"]["requests"] == 0
    assert v3["lease"]["last_request_at"] is None and v3["lease"]["state"] == "none_in_window"
    assert d2.worker_count() == 0
    # an old bucket is also dropped when a later record arrives
    d2.record_lease_request("w2", ld.stamp(base + 80 * 60 + 1))
    v4 = d2.worker_view("w2", features=[ld.FEATURE], at=ld.stamp(base + 80 * 60 + 2))
    assert v4["lease"]["requests"] == 1 and len(v4["minutes"]) == 1
    # bounded worker count: least recently seen entry evicted
    d3 = ld.LeaseDiagnostics(max_workers=3)
    d3.start(ld.stamp(base))
    for name in ("a", "b", "c"):
        d3.record_lease_request(name, ld.stamp(base + 1))
    d3.record_lease_request("a", ld.stamp(base + 2))
    d3.record_lease_request("d", ld.stamp(base + 3))
    assert d3.worker_count() == 3
    assert d3.worker_view("b", features=[ld.FEATURE], at=ld.stamp(base + 4))["lease"]["requests"] == 0
    assert d3.worker_view("a", features=[ld.FEATURE], at=ld.stamp(base + 4))["lease"]["requests"] == 2


def test_runtime_report_unit_stale_boundary_restart_and_validation():
    base = 1_800_000_000.0
    d = ld.LeaseDiagnostics()
    d.start(ld.stamp(base))
    rep = {"limit": 3, "running": 1, "waiting": False, "phase": "running"}
    assert d.record_runtime("w", rep, ld.stamp(base))
    v = d.worker_view("w", features=[ld.FEATURE], at=ld.stamp(base + ld.REPORT_STALE_SECONDS))
    assert v["runtime"]["state"] == "reported" and v["runtime"]["age_s"] == ld.REPORT_STALE_SECONDS
    v = d.worker_view("w", features=[ld.FEATURE], at=ld.stamp(base + ld.REPORT_STALE_SECONDS + 1))
    assert v["runtime"]["state"] == "stale"
    assert d.worker_view("old", features=[], at=ld.stamp(base))["runtime"]["state"] == "not_reported"
    assert d.worker_view("new", features=[ld.FEATURE], at=ld.stamp(base))["runtime"]["state"] == "missing"
    d.note_register("w", ld.stamp(base + 70))
    v = d.worker_view("w", features=[ld.FEATURE], at=ld.stamp(base + 71))
    assert v["runtime"]["state"] == "restart" and v["runtime"]["reported_at"] is None
    assert d.record_runtime("w", rep, ld.stamp(base + 72))
    assert d.worker_view("w", features=[ld.FEATURE], at=ld.stamp(base + 72))["runtime"]["state"] == "reported"
    assert not d.record_runtime("w", rep | {"secret": "x"}, ld.stamp(base + 73))
    assert not d.record_runtime("w", "x", ld.stamp(base + 73))
    assert not d.record_runtime("w", rep, "not-a-time")
    assert d.worker_view("w", features=[ld.FEATURE], at=ld.stamp(base + 73))["runtime"]["reported_at"] == \
        ld.stamp(base + 72)


def test_diagnostics_permissions_admin_only(rt):
    s, c = rt
    wid, h = register(c)
    # admin key (existing permission)
    assert c.get("/v1/workers?diagnostics=1", headers=ADMIN).status_code == 200
    # admin web session (existing permission)
    email_admin = "admin@example.org"
    r = c.post("/v1/members", headers=ADMIN, json={"email": email_admin, "role": "admin", "invite": False})
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("admin-session"), s.project(), email_admin, s.now(3600))
    ac = TestClient(s.app, headers={"Cookie": s.SESSION_COOKIE + "=admin-session", "X-AR-Session": "1"})
    try:
        r = ac.get("/v1/workers?diagnostics=1")
        assert r.status_code == 200, r.text
        assert r.json()["workers"][0]["diagnostics"]["window_seconds"] == 1800
    finally:
        ac.close()
    # project owner session: default view unchanged (no diagnostics), explicit request refused
    email_owner = "owner@example.org"
    assert c.post("/v1/members", headers=ADMIN, json={"email": email_owner, "role": "owner", "invite": False,
                                                     "projects": ["default"]}).status_code == 201
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("owner-session"), s.project(), email_owner, s.now(3600))
    oc = TestClient(s.app, headers={"Cookie": s.SESSION_COOKIE + "=owner-session", "X-AR-Session": "1"})
    try:
        r = oc.get("/v1/workers")
        assert r.status_code == 200 and all("diagnostics" not in w for w in r.json()["workers"])
        r = oc.get("/v1/workers?diagnostics=1")
        assert r.status_code == 403 and r.json()["error_code"] == "ADMIN_ONLY"
    finally:
        oc.close()
    # project client key (member role): REST refused, MCP refused, default MCP still works
    key = c.post("/v1/clients", headers=ADMIN, json={"name": "bot", "kind": "submitter", "client": "program"}).json()["key"]
    ck = {"Authorization": "Bearer " + key}
    r = c.get("/v1/workers?diagnostics=1", headers=ck)
    assert r.status_code == 403 and r.json()["error_code"] == "ADMIN_ONLY"
    assert c.get("/v1/workers", headers=ck).status_code == 200
    assert "workers" in mcp(s, key, "list_workers")
    res = mcp_raw(s, key, "list_workers", diagnostics=True)
    assert res.get("isError") and "403" in json.dumps(res)
    # a worker token is not an admin either
    r = c.get("/v1/workers?diagnostics=1", headers=h)
    assert r.status_code == 403 and r.json()["error_code"] == "ADMIN_ONLY"


def test_worker_side_lease_state_report_register_feature_and_heartbeat(monkeypatch):
    import httpx
    from worker import main as wm

    # stand-in without the new attributes (tests / older construction): safe defaults
    w0 = wm.Worker.__new__(wm.Worker)
    assert wm.Worker.lease_state_report(w0) == {"limit": 0, "running": 0, "waiting": False, "phase": "idle"}

    w = wm.Worker.__new__(wm.Worker)
    w.max_concurrency, w.running, w.lease_poll, w.lease_backoff = 3, {}, None, False
    assert wm.Worker.lease_state_report(w) == {"limit": 3, "running": 0, "waiting": False, "phase": "idle"}
    w.running = {"t1": object()}
    assert wm.Worker.lease_state_report(w) == {"limit": 3, "running": 1, "waiting": False, "phase": "running"}

    class OpenPoll:
        def done(self):
            return False
    w.lease_poll = OpenPoll()
    assert wm.Worker.lease_state_report(w) == {"limit": 3, "running": 1, "waiting": True, "phase": "waiting"}
    w.running = {"t1": object(), "t2": object(), "t3": object()}
    assert wm.Worker.lease_state_report(w) == {"limit": 3, "running": 3, "waiting": True, "phase": "at_limit"}
    w.lease_backoff = True
    assert wm.Worker.lease_state_report(w)["phase"] == "backoff"
    w.lease_backoff = False
    w.max_concurrency = 7   # effective limit after the server's slots were applied
    assert wm.Worker.lease_state_report(w)["limit"] == 7

    # register advertises the optional capability
    wr = wm.Worker.__new__(wm.Worker)
    wr.name, wr.host, wr.adapters, wr.url = "n", "h", ["codex"], "https://worker.invalid"
    wr.local_concurrency = wr.max_concurrency = 2
    wr.code_report = wr.runtime_report = wr.onboard_report = lambda: {}
    async def empty_report():
        return {}
    wr.machine_report = empty_report
    wr.note_package = wr.note_slots = wr.note_onboard = lambda r: None
    wr.backoff = wm.Backoff()
    bodies = []

    async def post_register(path, body):
        bodies.append((path, body))
        return httpx.Response(200, json={"worker_id": "h:n"}, request=httpx.Request("POST", wr.url))
    wr.post = post_register
    asyncio.run(wr.register())
    assert bodies[0][0] == "/w/register" and "lease_diag" in bodies[0][1]["features"]
    assert {"prep", "branch_repair"} <= set(bodies[0][1]["features"])

    # the heartbeat carries the fixed lease_state shape
    sent = {}
    w2 = wm.Worker.__new__(wm.Worker)
    w2.running, w2.max_concurrency, w2.lease_poll, w2.lease_backoff = {}, 4, None, False
    w2.machine_report = empty_report
    w2.check_disk = lambda *a, **k: None
    w2.cleanup_report = None
    w2.storage_report = None
    w2.retrying = {}
    w2.worker_id = "h:n"
    w2.guard_limits = None
    w2.work_root_warning = None
    w2.rustdesk_at = wm.time.monotonic()
    w2.rustdesk_state = None

    class Resp:
        status_code = 200
        content = b""

    async def post_heartbeat(path, body, **kw):
        sent["path"], sent["body"] = path, body
        return Resp()
    w2.post = post_heartbeat
    asyncio.run(wm.Worker.send_heartbeat(w2, {}))
    assert sent["path"] == "/w/heartbeat"
    assert sent["body"]["features"] == bodies[0][1]["features"]
    assert sent["body"]["lease_state"] == {"limit": 4, "running": 0, "waiting": False, "phase": "idle"}
    assert set(sent["body"]["lease_state"]) == {"limit", "running", "waiting", "phase"}


def test_partial_minute_rolling_expiry():
    d = ld.LeaseDiagnostics()
    def at(t):
        return "2026-01-01T12:" + t + ".000000Z"

    d.start(at("00:00"))
    d.record_lease_request("single", at("00:59"))
    single = d.worker_view("single", at=at("30:00"))
    assert single["lease"]["requests"] == 1 and single["lease"]["state"] == "observed"
    assert single["lease"]["last_request_at"] == at("00:59")
    assert single["minutes"][0]["minute"] == "2026-01-01T12:00:00Z"
    for t in ("00:01", "00:59"):
        d.record_lease_request("w", at(t))
    v = d.worker_view("w", at=at("30:00"))
    assert v["lease"]["requests"] == 2 and v["lease"]["state"] == "observed"
    assert v["lease"]["last_request_at"] == at("00:59")
    v = d.worker_view("w", at=at("30:02"))
    assert v["lease"]["requests"] == v["minutes"][0]["lease_requests"] == 1
    assert v["lease"]["last_request_at"] == at("00:59")
    v = d.worker_view("w", at=at("31:00"))
    assert v["minutes"] == [] and v["lease"]["last_request_at"] is None
    assert v["lease"]["requests"] == 0 and v["lease"]["state"] == "none_in_window"


def test_old_snapshot_and_late_writes():
    d = ld.LeaseDiagnostics()
    old, new, after = [f"2026-01-01T12:{t}.000000Z" for t in ("00:59", "01:00", "01:01")]
    d.record_lease_request("w", new)
    early = d.worker_view("w", at=old)
    assert early["lease"]["requests"] == 0 and early["lease"]["last_request_at"] is None
    assert d.worker_view("w", at=after)["lease"]["requests"] == 1
    report = dict(limit=3, running=1, waiting=False, phase="running")
    d.record_runtime("w", report, new)
    d.note_register("w", old)
    d.record_runtime("w", report | dict(limit=2), old)
    for record in (d.record_heartbeat, d.record_accepted, d.record_disconnect_return):
        record("w", new)
        record("w", old)
    d.record_lease_request("w", old)
    v = d.worker_view("w", at=after)
    assert v["runtime"]["limit"] == 3 and v["runtime"]["reported_at"] == new
    assert v["heartbeat"] == dict(requests=2, state="observed", last_request_at=new)
    assert v["lease"] == dict(requests=2, accepted=2, disconnect_returns=2, active_long_polls=0,
                              last_request_at=new, last_accepted_at=new, last_disconnect_return_at=new,
                              state="observed")
    assert [m["lease_requests"] for m in v["minutes"]] == [1, 1]


def test_full_window_edges_and_late_writes_at_capacity():
    d = ld.LeaseDiagnostics(max_workers=1)
    base = 1_800_000_000
    d.start(ld.stamp(base))
    for minute in range(31):
        assert d.record_lease_request("w", ld.stamp(base + minute * 60 + 5))
    now = base + 1805
    assert not d.record_heartbeat("other", ld.stamp(now - 1))
    assert not d.record_lease_request("w", ld.stamp(base + 4))
    v = d.worker_view("w", at=ld.stamp(now))
    assert len(v["minutes"]) == 30
    assert sum(m["lease_requests"] for m in v["minutes"]) == v["lease"]["requests"] == 31
    assert v["lease"]["last_request_at"] == ld.stamp(now)
    assert d.worker_view("w", at=ld.stamp(now + 1))["lease"]["requests"] == 30
    d.start(ld.stamp(now + 2))
    assert not d.record_lease_request("w", ld.stamp(now))
    d.note_register("w", ld.stamp(now + 4))
    d.worker_view("w", at=ld.stamp(now + 3))
    report = dict(limit=1, running=0, waiting=False, phase="idle")
    assert not d.record_runtime("w", report, ld.stamp(now + 3))
    assert d.record_runtime("w", report, ld.stamp(now + 5))
