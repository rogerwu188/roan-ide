"""Synthetic worker requests. No executor, other site or account is contacted."""
import pytest

from server import app as s
from test_lease_admission import client, heartbeat, lease, register, submit, occupy, WORKER  # noqa: F401


@pytest.mark.parametrize("reason", ["quota", "auth", "offline", "pressure", "memory", "local", "cap", "slot",
                                    "maintenance", "lease_pause", "append", "prep", "disk", "repository"])
def test_bad_preferred_host_does_not_block_another_poll(client, reason):
    first = register(client, adapters=("claude_code",), features=("slots",) if reason == "prep" else ("slots","prep"))
    second = register(client, 4, features=("slots", "prep", "task_append_v1"))
    options = dict(task_type="coding")
    if reason in ("quota","auth"):
        s.apply_usage_report("host3", {"claude_code": {"health": reason}})
    elif reason == "offline":
        s.db.run("UPDATE workers SET status='offline' WHERE id=?", first)
    elif reason in ("pressure","memory","disk"):
        heartbeat(client, first, machine={"mem_avail_mb": 1023 if reason == "memory" else 3100,
                  "disk_free_mb": 80 if reason == "disk" else 6000, "mem": {"high": reason == "pressure"}})
        if reason == "disk":
            options.update(prompt="执行构建")
    elif reason == "local":
        heartbeat(client, first, admission_paused=True)
    elif reason == "cap":
        heartbeat(client, first, slot_cap=1)
        occupy(client, first, "claude_code")
    elif reason == "slot":
        s.op_set_slots("host3", "claude_code", 0)
    elif reason == "maintenance":
        s.db.run("UPDATE workers SET maintenance_at=? WHERE id=?", s.now(), first)
    elif reason == "lease_pause":
        s.db.run("INSERT OR REPLACE INTO machine_leases(host,paused_at) VALUES(?,?)", "host3", s.now())
    elif reason in ("prep","repository"):
        s.project_repositories.grant(s.db, "default", "owner/sample", "owner/sample")
        options.update(repo="owner/sample")
        if reason == "repository":
            s.db.run("INSERT INTO repo_denials VALUES(?,?,?)", first, s.normalize_repo("owner/sample"), s.now(300))
    tid = submit(client, **options)
    if reason == "append":
        s.db.run("""INSERT INTO task_additions(id,task_id,seq,prompt,state,created_at)
                    VALUES('a',?,1,'extra','pending',?)""", tid, s.now())
    assert lease(client, first) is None
    s.polling[first] = 1
    assert lease(client, second)["id"] == tid


def test_heavy_limit_and_pressure_are_independent(client):
    wid = register(client)
    s.op_set_machine_heavy_limit("host3", 1)
    active = occupy(client, wid, resource_class="heavy")
    tid = submit(client, resource_class="heavy")
    assert lease(client, wid) is None
    heartbeat(client, wid, machine={"mem_avail_mb":4096, "mem":{"high":False}})
    assert lease(client, wid) is None  # memory cannot override this machine's heavy limit
    s.op_set_machine_heavy_limit("host3", 2)
    for avail, high in [(1023,False),(4096,True)]:
        heartbeat(client, wid, machine={"mem_avail_mb":avail, "mem":{"high":high}})
        assert lease(client, wid) is None
    heartbeat(client, wid, machine={"mem_avail_mb":1024, "mem":{"high":False}})
    assert lease(client, wid)["id"] == tid
    assert s.get_task(active)["status"] == "leased"


@pytest.mark.parametrize("offline", [False, True])
def test_user_pin_requires_click_even_after_deadline(client, offline):
    first, second = register(client, 0), register(client, 4)
    if offline:
        s.db.run("UPDATE workers SET status='offline' WHERE id=?", first)
    else:
        s.op_set_slots("host0", "codex", 1)
        occupy(client, first)
    tid = submit(client, pin_worker=f"{0:d}#")
    path = "/v1/tasks/" + tid
    assert "pin_release" not in client.get(path).json()
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-11), tid)
    assert lease(client, second) is None
    assert client.get(path).json()["pin_release"] == f"任务依赖 {0:d}# 上的文件或软件，仅可在 {0:d}# 运行。"
    assert client.post(path + "/release-pin", headers=WORKER).status_code in (401,403)
    assert client.post(path + "/release-pin").is_success
    assert lease(client, second)["id"] == tid
    assert client.post(path + "/release-pin").status_code == 409


def test_only_server_generated_public_pins_expire(client):
    first, second = register(client, 0), register(client, 4)
    t, _ = s.create_task(s.TaskIn(prompt="inherited", pin_worker=first), inherited_pin=True)
    assert lease(client, second) is None
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-11), t["id"])
    assert lease(client, second)["id"] == t["id"]
    assert s.get_task(t["id"])["pin_worker"] is None


def test_watch_retries_real_polls_only_and_clears_on_claim(client, monkeypatch):
    wid = register(client, slot_cap=1)
    tid = submit(client)
    check = lambda: s.lease_watch.check(s)
    check()
    assert not s.db.one("SELECT * FROM lease_watch")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-4), tid)
    generation = s.db.lease_wakeup.snapshot()
    check()
    check()
    assert s.db.lease_wakeup.snapshot() == generation
    assert s.db.one("SELECT code,retries,alert FROM lease_watch") == dict(code="no_poll", retries=0, alert=0)
    assert not s.op_slots()["lease_attention"]
    with monkeypatch.context() as m:
        m.setattr(s, "polling", {wid: 1})
        check()
        check()  # elapsed patrol rounds are not failed dispatch attempts
        assert s.db.one("SELECT code,retries FROM lease_watch") == dict(code="unclaimed", retries=1)
        assert not s.op_slots()["lease_attention"]
        s.op_set_slots("host3", "codex", 2)
        check()
    alert, = client.get("/v1/slots").json()["lease_attention"]
    assert alert["id"] == tid and alert["can_retry"] and "已发起" in alert["reason"]
    assert not s.lease_watch.attention(s, ["other"], {})
    assert client.post(f"/v1/tasks/{tid}/retry-lease").is_success
    assert lease(client, wid)["id"] == tid
    assert not s.op_slots()["lease_attention"]
    waiting = submit(client)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-5), waiting)
    check()
    check()
    assert not s.op_slots()["lease_attention"]
    assert s.db.one("SELECT code FROM lease_watch WHERE task_id=?", waiting)["code"] == "local_limit"
    assert s.get_task(tid)["status"] == "leased"


def test_current_request_exclusion_has_no_vote_in_account_preference(client, monkeypatch):
    first = register(client, adapters=("claude_code",))
    second = register(client, 4)
    tid = submit(client, task_type="coding")
    s.polling[first] = 1
    offer = dict(_checkout_poll=set(), _repair_poll=False, _gateway_poll=False,
                 _exclude_adapters={"claude_code"})
    monkeypatch.setattr(s, "poll_offers", {first: [offer]})
    excluded = client.post("/w/lease?wait=0", headers=WORKER,
                           json={"worker_id": first, "exclude_adapters": ["claude_code"]})
    assert excluded.json()["task"] is None
    assert lease(client, second)["id"] == tid
    assert s.get_task(tid)["adapter"] == "codex"


def test_user_pin_and_local_checkout_are_never_automatically_moved(client):
    first, second = register(client), register(client, 4)
    t, _ = s.create_task(s.TaskIn(prompt="local only", pin_worker=first), inherited_pin=True)
    s.db.run("UPDATE tasks SET workdir=?,queued_at=? WHERE id=?", "/synthetic/local", s.now(-12), t["id"])
    assert not lease(client, second)
    assert client.post(f"/v1/tasks/{t['id']}/release-pin").status_code == 409
    assert s.get_task(t["id"])["pin_worker"] == first
    assert lease(client, first)["id"] == t["id"]


def test_queued_watch_names_protocol_and_retry_preserves_authority(client, monkeypatch):
    first = register(client)
    tid = submit(client, adapter="codex")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-4), tid)
    s.polling[first] = 1
    offer = dict(_checkout_poll=set(), _repair_poll=False, _gateway_poll=False, _exclude_adapters={"codex"})
    monkeypatch.setattr(s, "poll_offers", {first:[offer]})
    s.lease_watch.check(s)
    assert s.db.one("SELECT code FROM lease_watch WHERE task_id=?", tid)["code"] == "poll_protocol"
    assert client.post(f"/v1/tasks/{tid}/retry-lease", headers=WORKER).status_code in (401, 403)
    assert s.get_task(tid)["status"] == "queued"
    assert lease(client, first)["id"] == tid


def test_watch_reaches_orders_on_the_second_page_without_claiming(client):
    register(client)
    for i in range(101):
        s.db.run("""INSERT INTO tasks(id, title, prompt, status, kind, project, created_at, queued_at)
                    VALUES(?, 'test','test','queued','run','default',?,?)""",
                 "sample-" + str(i), s.now(-5), s.now(-5))
    s.lease_watch.check(s)
    assert s.db.one("SELECT COUNT(*) n FROM lease_watch WHERE code='no_poll' AND retries=0")["n"] == 101
    assert s.db.one("SELECT COUNT(*) n FROM tasks WHERE status='queued'")["n"] == 101


def test_first_poll_after_stale_heartbeat_can_claim_but_offline_cannot(client):
    wid = register(client)
    tid = submit(client)
    s.db.run("UPDATE workers SET last_heartbeat_at=?,status='offline' WHERE id=?", s.now(-3600), wid)
    assert lease(client, wid) is None
    s.db.run("UPDATE workers SET status='online' WHERE id=?", wid)
    assert lease(client, wid)["id"] == tid
