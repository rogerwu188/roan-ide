"""Registration, lease ledger and rescue ownership. Only local TestClient calls."""
import hashlib
import sqlite3
from contextlib import nullcontext

from test_worker_authorization import enroll, lease, rt, site, store  # noqa: F401


def register(c, auth, host, wid=None):
    info = {"host": host, "name": "desk", "adapters": ["codex"], "machine": {"model": "test"}}
    if wid:
        info["id"] = wid
    return c.post("/w/register", headers=auth, json=info)


def finish(c, a):
    tid = lease(c, a)
    who = {"worker_id": "one:desk"}
    assert c.post("/w/heartbeat", headers=a, json=who).status_code == 200
    base = f"/w/tasks/{tid}"
    event = {"kind": "started", "payload": {"adapter": "codex"}}
    assert c.post(base + "/events", headers=a, json=dict(who, events=[event])).json()["ok"]
    assert c.post(base + "/renew", headers=a, json=who).status_code == 200
    result = dict(status="succeeded", result={"final_text": "ok"})
    assert c.post(base + "/complete", headers=a, json=who | result).json()["ok"]
    assert c.get(f"/v1/tasks/{tid}/result", headers=a).json()["status"] == "succeeded"
    return tid


def status(c, auth, wid, tid):
    return c.post("/w/tasks/status", headers=auth, json={"worker_id": wid, "ids": [tid]}).json()


def rescue(wid, tid):
    return {"worker_id": wid, "name": f"未推送改动-{tid}.bundle", "size": 4, "sha256": "0"*64}


def test_registration_never_adopts_an_existing_machine(rt):
    s, c, a, _ = rt
    enroll(c, "three", "different")
    for host, wid in (("two", "one:desk"), ("three", None), ("two", None), ("two", "two:desk")):
        assert register(c, a, host, wid).status_code in (401, 403, 409)
        assert s.require_worker("one:desk")["host"] == "one"
        assert not s.db.one("SELECT 1 FROM machine_info WHERE host=? AND model='test'", host)


def test_other_worker_on_same_host_cannot_settle_or_rescue(rt, store):
    s, c, a, _ = rt
    tid = finish(c, a)
    other = enroll(c, "one", "neighbor")
    wid = "one:neighbor"
    assert status(c, other, wid, tid) == {"tasks": {}, "unknown": [tid]}
    assert c.post(f"/w/tasks/{tid}/rescue", headers=other, json=rescue(wid, tid)).status_code == 409
    s.db.run("UPDATE tasks SET finished_at=?, repo='test/project' WHERE id=?", s.now(-30*86400), tid)
    cleanup = c.post("/w/tasks/cleanup", headers=other, json=dict(worker_id=wid, ids=[tid])).json()
    assert not cleanup["eligible"] and not cleanup["confirmed"] and not cleanup["repos"]


def test_lease_worker_not_metering_host_controls_history(rt, store):
    s, c, a, b = rt
    tid = finish(c, a)
    s.db.run("UPDATE tasks SET worker_id=NULL WHERE id=?", tid)
    s.db.run("UPDATE token_leases SET host='two'")
    assert tid in status(c, a, "one:desk", tid)["tasks"]
    assert tid in status(c, b, "two:desk", tid)["unknown"]
    assert c.post(f"/w/tasks/{tid}/rescue", headers=b, json=rescue("two:desk", tid)).status_code == 409


def test_admin_approves_exact_pending_name_and_preserves_machine(rt):
    s, c, a, b = rt
    s.set_machine("one", {"num": 6})
    c.get("/v1/inbox/desk", headers=a)
    assert register(c, a, "one").status_code == 200
    assert register(c, a, "one", "one:desk").status_code == 200
    assert register(c, a, "new", "one:desk").status_code == 403
    assert not s.db.one("SELECT 1 FROM machine_info WHERE host='new'")
    worker = next(w for w in c.get("/v1/workers").json()["workers"] if w["id"] == "one:desk")
    assert (worker["bound_host"], worker["pending_host"]) == ("one", "new")
    path = "/v1/machines/one/confirm-host"
    change = {"worker_id": "one:desk", "pending_host": "new"}
    assert c.post(path, headers=b, json=change).status_code == 403
    assert c.post(path, json=dict(change, pending_host="other")).status_code == 409
    assert c.post(path, json=change).json()["bound_host"] == "new"
    assert c.post(path, json=change).status_code == 409
    for wid in ("one:desk", None):
        assert register(c, a, "new", wid).json()["worker_id"] == "one:desk"
    identity = c.get("/v1/me", headers=a).json()
    assert (identity["machine"], identity["bound_host"]) == ("6#机", "new")
    assert c.get("/v1/inbox/desk", headers=a).status_code == 200
    assert register(c, b, "new", "two:desk").status_code == 401
    assert register(c, a, "one", "one:desk").status_code == 403
    page = c.get("/admin")
    assert page.headers["X-Admin-Source-Sha256"] == hashlib.sha256(s.ADMIN_HTML.read_bytes()).hexdigest()
    assert "变更主机名？" in page.text and "请核实终端身份" in page.text and "/confirm-host" in page.text


def test_approval_rechecks_conflict_and_revocation(rt):
    s, c, a, _ = rt
    path = "/v1/machines/one/confirm-host"
    for host in ("third", "fourth"):
        assert register(c, a, host, "one:desk").status_code == 403
        if host == "third":
            enroll(c, host, "other")
        else:
            assert c.post("/v1/workers/one:desk/revoke").status_code == 200
        assert c.post(path, json={"worker_id": "one:desk", "pending_host": host}).status_code == 409
    assert s.require_worker("one:desk")["host"] == "one"


def test_real_lease_report_finish_and_rescue(rt, store, monkeypatch):
    s, c, a, b = rt
    tid = finish(c, a)
    assert status(c, a, "one:desk", tid)["tasks"][tid]["status"] == "succeeded"
    path = f"/w/tasks/{tid}/rescue"
    own = rescue("one:desk", tid)
    start = c.post(path, headers=a, json=own)
    assert start.status_code == 201
    upload = path + "/" + start.json()["id"]
    for op in ("parts", "complete"):
        denied = c.post(upload + "/" + op, headers=b, json={"worker_id": "two:desk", "numbers": [1]})
        assert denied.status_code == 409
    result = c.post(upload + "/complete", headers=a, json={"worker_id": "one:desk"}).json()
    assert result["role"] == "output" and result["status"] == "ready"
    assert status(c, a, "one:desk", tid)["tasks"][tid]["outputs"] == "uploaded"
    path_download = f"/v1/tasks/{tid}/outputs/{result['id']}/download"
    monkeypatch.setattr(s, "trusted_storage_url", lambda url: url == "https://storage.invalid/object")
    monkeypatch.setattr(s.httpx, "stream", lambda *a, **k: nullcontext(s.httpx.Response(200, content=b"data")))
    assert c.get(path_download, headers=b).status_code == 403
    assert c.get(path_download, headers=a).content == b"data"
    s.db.run("UPDATE tasks SET finished_at=? WHERE id=?", s.now(-30*86400), tid)
    assert c.get(f"/v1/tasks/{tid}", headers=a).status_code == 403
    assert c.get(path_download, headers=a).status_code == 403
    assert c.post(path, headers=a, json=own).json()["id"] == result["id"]
    cleanup = c.post("/w/tasks/cleanup", headers=a, json=dict(worker_id="one:desk", ids=[tid])).json()
    assert cleanup["eligible"] == [tid]


def test_unconfirmed_alias_never_becomes_a_machine(rt):
    s, c, a, _ = rt
    assert register(c, a, "temporary").json()["worker_id"] == "one:desk"
    assert s.require_worker("one:desk")["host"] == "one"
    row = s.db.one("SELECT bound_host,pending_host FROM worker_tokens WHERE worker_id='one:desk'")
    assert row == {"bound_host": "one", "pending_host": "temporary"}
    assert register(c, a, "one").status_code == 200
    assert c.post("/v1/machines/one/confirm-host",
                  json={"worker_id": "one:desk", "pending_host": "temporary"}).status_code == 409


def test_legacy_enrollment_keeps_original_identity_on_upgrade(site, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_ACCESS_MODE", "enforce")
    s, c = site
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as old:
        old.executescript(s.SCHEMA + s.UI2_SCHEMA)
        old.execute("INSERT INTO worker_meta VALUES('old:desk','old',1,?)", (s.now(),))
        old.execute("INSERT INTO workers(id,name,host) VALUES('old:desk','desk','wrong')")
        old.execute("INSERT INTO worker_tokens(token_hash,worker_id,created_at) VALUES(?,'old:desk',?)",
                    (s.token_hash("test-old"), s.now()))
    old.close()
    db = s.DB(path)
    monkeypatch.setattr(s, "db", db, raising=False)
    try:
        assert s.require_worker("old:desk")["host"] == "old"
        assert db.one("SELECT bound_host FROM worker_tokens")["bound_host"] == "old"
        auth = {"Authorization": "Bearer test-old"}
        assert register(c, auth, "old").json()["worker_id"] == "old:desk"
    finally:
        db.conn.close()
