"""Offline integration gates. The worker and adapter checks require an earlier change/2.
No skip/xfail. Only synthetic identities, in-process ASGI and a recording executor.
"""
import asyncio
import json
from importlib.util import find_spec
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

FLAG = "gemini_personal_v1"
MODEL = "gemini-3-pro-preview"
ADMIN = {"Authorization": "Bearer gem5-admin"}
WID = "desk:w"


@pytest.fixture
def site(tmp_path, monkeypatch):
    for key, value in dict(DB=str(tmp_path / "site.db"), API_KEY="gem5-admin", WORKER_TOKEN="gem5-shared",
                           ALLOW_ADMIN_KEY_TASKS="1", PROJECT="lab", WORK_ROOT=str(tmp_path)).items():
        monkeypatch.setenv("AGENT_RUNTIME_" + key, value)
    from server import app as ar
    monkeypatch.setattr(ar, "db", ar.DB(str(tmp_path / "site.db")), raising=False)
    c = TestClient(ar.app)
    users = {}
    try:
        for name in ("alice", "bob"):
            email = name + "@example.org"
            ar.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,'member')", ar.project(), email, name)
            ar.set_member_projects(email, ["default"], None)
            ar.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                      ar.token_hash(name), ar.project(), email, ar.now(3600))
            users[name] = {"Cookie": ar.SESSION_COOKIE + "=" + name, "X-AR-Session": "1"}
        worker = {}
        yield ar, c, users, worker
    finally:
        c.close()
        ar.db.conn.close()


def register(site, owner="alice@example.org", account="subscription", features=(FLAG,),
             adapters=("gemini", "codex"), health="ok", personal=True, name="w"):
    ar, c, users, worker = site
    wid = "desk:" + name
    if not worker:
        # Only a signed-in admin can issue an enrollment. Restore the member role before dispatch.
        ar.db.run("UPDATE members SET role='admin' WHERE name='alice'")
        issued = c.post("/v1/enroll", headers=users["alice"] if personal else ADMIN, json={})
        assert issued.is_success
        enrolled = c.post("/w/enroll", json=dict(code=issued.json()["code"], host="desk", name=name))
        assert enrolled.is_success
        worker["Authorization"] = "Bearer " + enrolled.json()["worker_token"]
        ar.db.run("UPDATE members SET role='member' WHERE name='alice'")
        original = ar.db.one("SELECT owner_email FROM worker_tokens WHERE worker_id=?", wid)
        assert original["owner_email"] == ("alice@example.org" if personal else None)
    usage = {"gemini": dict(account_type=account, active_model=MODEL, health=health, exec_mode="cli")}
    r = c.post("/w/register", headers=worker, json=dict(host="desk", name=name, adapters=list(adapters),
               features=list(features), usage=usage if "gemini" in adapters else {}))
    assert r.is_success and r.json()["worker_id"] == wid
    if not personal or owner != "alice@example.org":
        assert c.put("/v1/machines/desk/owner", headers=ADMIN, json={"owner_email": owner}).is_success
    assert ar.require_worker(wid)["owner_email"] == owner


def submit(site, who="alice", adapter="gemini", **extra):
    _, c, users, _ = site
    return c.post("/v1/tasks", headers=users.get(who, ADMIN),
                  json=dict(prompt="synthetic", project="default", adapter=adapter, **extra))


def lease(site, wid=WID):
    _, c, _, worker = site
    r = c.post("/w/lease?wait=0", headers=worker, json={"worker_id": wid})
    assert r.is_success
    return r.json()["task"]


def codex_continues(site):
    r = submit(site, "bob", "codex", worker_id=WID)
    assert r.is_success
    task = lease(site)
    assert task and task["id"] == r.json()["id"] and task["adapter"] == "codex"
    assert FLAG not in task


@pytest.mark.parametrize("host", ["", "mirror.example.invalid"])
@pytest.mark.parametrize("who", ["alice", "bob"])
def test_member_round_trip(site, monkeypatch, host, who):
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)
    ar, c, users, worker = site
    assert ar.primary_site() == (not host)
    register(site)
    r = submit(site, who)
    assert r.is_success
    task = lease(site)
    assert task and task["id"] == r.json()["id"] and task["adapter"] == "gemini"
    assert task.get(FLAG) is True
    path = "/w/tasks/" + task["id"]
    owner = {"worker_id": WID, **{k: task[k] for k in ("attempt", "leased_at") if k in task}}
    events = [dict(kind="stdout", payload=p) for p in [
        dict(type="gemini.init", model="gemini-test-actual"),
        dict(type="turn.completed", usage=dict(input_tokens=80, cached_input_tokens=20, output_tokens=9))]]

    def post(batch, **fields):
        return c.post(path + "/events", headers=worker, json={**owner, "events": batch, **fields})

    fake = dict(type="turn.completed", usage=dict(input_tokens=150, output_tokens=5))
    noise = [dict(kind=k, payload=fake) for k in ("stderr", "tool", "prep", "log", "mem")]
    noise += [dict(kind="stdout", payload=p) for p in (
        dict(fake, type="result"), dict(type="tool", result=fake), dict(usage=fake["usage"]),
        dict(type="turn.completed", usage={"input_tokens": 15}))]
    noise.append(dict(kind="stderr", payload=dict(type="gemini.init", model="gemini-false")))
    assert post(noise).is_success
    assert post(events, leased_at="stale").status_code == 409
    assert post(events, attempt=None).status_code == 409
    assert post(events, executor_lease=-1).status_code == 409
    for kind in ("requeued", "lease_returned", "leased", "succeeded"):
        assert post([dict(kind=kind, payload=fake)]).status_code == 400
    assert not ar.db.one("SELECT 1 FROM project_tokens WHERE adapter='gemini'")
    assert post(events + events).is_success
    assert post(events).is_success
    assert ar.db.one("SELECT tokens FROM project_tokens WHERE project='default' AND host='desk' AND adapter='gemini'")["tokens"] == 89
    assert ar.db.one("SELECT used_tokens FROM adapter_usage WHERE host='desk' AND adapter='gemini'")["used_tokens"] == 89
    assert c.post(path + "/complete", headers=worker, json=dict(owner, status="succeeded")).is_success
    data = c.get("/v1/tasks/" + task["id"] + "/result", headers=users[who]).json()
    detail = c.get("/v1/tasks/" + task["id"], headers=users[who]).json()
    assert post(events).status_code == 409
    assert detail["exec_model"]["models"] == ["gemini-test-actual"]
    assert detail["token_usage"] == data["token_usage"]
    stats, = c.get("/v1/stats/usage", headers=users[who]).json()["projects"]
    part = ar.db.one("SELECT member_id, tokens FROM task_tokens WHERE task_id=?", task["id"])
    assert part == {"member_id": ar.member_instance(who + "@example.org"), "tokens": 89}
    assert not ar.db.one("SELECT 1 FROM gemini_personal_used")
    assert stats["gemini"] == 89 and stats["details"][0]["host"] == "desk"
    assert list(ar.token_usage.historical_totals(ar.db.conn)) == [("default", "desk", "gemini", 89)]
    ar.db.run("UPDATE tasks SET run_models=NULL WHERE id=?", task["id"])
    ar.backfill_used(ar.db)
    assert ar.db.one("SELECT used_tokens FROM adapter_usage WHERE host='desk' AND adapter='gemini'")["used_tokens"] == 89
    assert ar.op_status(task["id"])["exec_model"] == detail["exec_model"]
    assert data["token_usage"]["total_tokens"] == 89 and data["token_usage"]["cache_hit_rate"] == .25


@pytest.mark.parametrize("case", ["unowned", "assigned_after_anonymous", "other", "anonymous", "shared", "old", "disabled",
                                  "api", "relay", "service_account", "quota", "auth"])
def test_pinned_machine_access(site, case):
    opts = {}
    if case == "unowned":
        opts["owner"] = None
    if case == "assigned_after_anonymous":
        opts["personal"] = False
    if case == "old":
        opts["features"] = ()
    if case == "disabled":
        opts["adapters"] = ("codex",)
    if case in ("api", "relay", "service_account"):
        opts["account"] = case
    if case in ("quota", "auth"):
        opts["health"] = case
    register(site, **opts)
    if case == "shared":
        assert site[1].put("/v1/machines/desk/pool", headers=ADMIN, json={
            "state": "private", "members": ["alice@example.org", "bob@example.org"]}).is_success
    who = "bob" if case in ("other", "shared") else "admin" if case == "anonymous" else "alice"
    r = submit(site, who, worker_id=WID, submitter="alice@example.org")
    if case == "anonymous":
        assert r.status_code == 403 and r.json()["error_code"] == "GEMINI_UNAVAILABLE"
    else:
        assert r.is_success
    offered = lease(site)
    if case in ("unowned", "assigned_after_anonymous", "other", "shared"):
        assert offered and offered["id"] == r.json()["id"] and offered[FLAG]
    else:
        assert offered is None
    codex_continues(site)


@pytest.mark.parametrize("change", ["owner", "grant", "account"])
def test_recheck_after_queueing(site, change):
    ar, c, _, worker = site
    register(site)
    assert submit(site).is_success
    if change == "owner":
        assert c.put("/v1/machines/desk/owner", headers=ADMIN, json={"owner_email": "bob@example.org"}).is_success
    elif change == "grant":
        ar.set_member_projects("alice@example.org", [], None)
    else:
        assert c.post("/w/heartbeat", headers=worker, json=dict(worker_id=WID, usage={
            "gemini": dict(account_type="api", health="ok", active_model=MODEL)})).is_success
    offered = lease(site)
    if change == "owner":
        assert offered and offered[FLAG]
    else:
        assert offered is None
    codex_continues(site)


@pytest.mark.parametrize("host", ["", "mirror.example.invalid"])
def test_legacy_site(site, monkeypatch, host):
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)
    assert site[0].primary_site() == (not host)
    register(site, owner=None, adapters=("codex",), features=())
    codex_continues(site)


def test_no_implicit_selection(site):
    register(site, adapters=())
    r = submit(site, adapter=None)
    assert r.is_success
    offered = lease(site)
    assert offered is None


def test_probe_without_opt_in_leaves_codex_available(site):
    ar, c, users, worker = site
    register(site, adapters=("codex",))
    # Capability and a successful diagnostic alone never enable a worker.
    assert c.post("/w/heartbeat", headers=worker, json=dict(worker_id=WID, usage={
        "gemini": dict(account_type="subscription", health="ok", active_model=MODEL)})).is_success
    w, = c.get("/v1/workers", headers=users["alice"]).json()["workers"]
    assert w["gemini_setup"] and "gemini" not in w["adapters"]
    assert next(u for u in w["usage"] if u["adapter"] == "gemini")["blocked"]
    ar.db.run("UPDATE projects SET default_adapter='gemini' WHERE name='default'")
    r = submit(site, adapter=None)
    assert r.is_success
    task = lease(site)
    assert task["id"] == r.json()["id"] and task["adapter"] == "codex" and FLAG not in task


def test_opted_in_automatic_selection(site):
    register(site, adapters=("gemini",))
    r = submit(site, adapter=None)
    assert r.is_success
    task = lease(site)
    assert task["id"] == r.json()["id"] and task[FLAG] is True


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    from worker import clean_policy
    monkeypatch.setattr(clean_policy, "opened", lambda path: False)
    fake = tmp_path / "agy"
    fake.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$0.probes"
case "$*" in
    --version) echo '1.5.22'; exit 0 ;;
    'login --status') echo 'signed in'; exit 0 ;;
    models) echo 'gemini-3-pro-preview Synthetic'; exit 0 ;;
    'usage --json') echo '{"status":"SUCCESS","response":"Gemini models | weekly | 8 | unknown"}'; exit 0 ;;
esac
printf '%s\\n' "$*" >> "$0.log"
MODEL=$(printf '%s\\n' "$*" | sed -n 's/.*--model \\([^ ]*\\).*/\\1/p')
printf '{"event":"init","conversation_id":"conv-quota-0001","init":{"cwd":"%s","permission_mode":"request-review","model":"%s"}}\\n' "$(pwd -P)" "$MODEL"
while read -r line; do :; done
echo 'Quota exhausted. Additional credits required.' >&2
exit 1
""")
    fake.chmod(0o700)
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_BIN", str(fake))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "gemini")
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_PERSONAL", "owner-only-v1")
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path / "agy.probes"


@pytest.fixture
def registry_entry(monkeypatch):
    from adapters import ADAPTERS
    # Only simulate presence when the parallel module is absent, not when it fails to load.
    if "gemini" not in ADAPTERS:
        assert find_spec("adapters.gemini") is None
        monkeypatch.setitem(ADAPTERS, "gemini", object)


def test_worker_registration_without_opt_in(monkeypatch, fake_agy, registry_entry, tmp_path):
    from common import config
    from worker import main
    from adapters import available
    monkeypatch.delenv("AGENT_RUNTIME_GEMINI_PERSONAL")
    monkeypatch.delenv("AGENT_RUNTIME_ADAPTERS", raising=False)
    codex = tmp_path / "codex"
    codex.write_text("#!/bin/sh\nexit 1\n")
    codex.chmod(0o700)
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_BIN", str(codex))
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", str(tmp_path / "absent"))
    monkeypatch.setattr("adapters._resolved", None)
    names = available(config.get("AGENT_RUNTIME_ADAPTERS").split(","))
    assert "gemini" not in names and "codex" in names
    worker = main.Worker.__new__(main.Worker)
    post = AsyncMock(return_value=httpx.Response(200, json={"worker_id": WID},
                                                request=httpx.Request("POST", "http://testserver/w/register")))
    worker.__dict__.update(name="w", host="desk", url="testserver", adapters=names, local_concurrency=1,
                           max_concurrency=1, post=post, code_report=dict, runtime_report=dict, onboard_report=dict,
                           machine_report=AsyncMock(return_value={}), note_package=Mock(), note_slots=Mock(),
                           note_onboard=Mock(), backoff=Mock())
    asyncio.run(worker.register())
    body = post.await_args.args[1]
    assert FLAG in body["features"] and "gemini" not in body["adapters"]
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "gemini")
    assert "gemini" not in available(["gemini"])
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_PERSONAL", "owner-only-v1")
    assert "gemini" in available(["gemini"])
    assert not fake_agy.exists()


@pytest.mark.parametrize("flag", [None, False, "true", 1, True])
def test_worker_requires_server_flag(tmp_path, monkeypatch, flag, fake_agy):
    from worker import main
    calls, sent = [], []

    class Recorder:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, *args, **kwargs):
            calls.append("submit")

        async def result(self):
            return {"ok": True, "exit_code": 0}

    async def post(path, body):
        sent.append((path, body))
        return httpx.Response(200, json={})

    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "gemini")
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    monkeypatch.setitem(main.ADAPTERS, "gemini", Recorder)
    w = main.Worker.__new__(main.Worker)
    w.__dict__.update(work_root=tmp_path, worker_id=WID, live_adapters={}, stopping=False, busy_dirs=set(),
                      retrying={}, adapters=["gemini"], procs=Mock(), task_residue=Mock(), post=post)
    task = dict(id="t_synthetic", adapter="gemini", prompt="synthetic", attempt=1)
    if flag is not None:
        task[FLAG] = flag
    asyncio.run(w.run_task(task))
    assert calls == (["submit"] if flag is True else [])
    if flag is True:
        assert fake_agy.read_text().splitlines() == ["--version", "login --status", "models", "usage --json"]
    else:
        assert not fake_agy.exists()
    assert sent[-1][0].endswith("/complete")
    assert sent[-1][1]["status"] == ("succeeded" if flag is True else "failed")


def test_merged_adapter_quota_does_not_retry_with_credits(tmp_path, fake_agy):
    """Only a local fake agy. A second generation attempt, even under a new model, fails the gate."""
    from adapters import ADAPTERS
    assert "gemini" in ADAPTERS, "requires example-change adapters/gemini.py"
    from worker import probe
    assert asyncio.run(probe.probe("gemini"))["health"] == "ok"
    assert fake_agy.read_text().splitlines() == ["--version", "login --status", "models", "usage --json"]
    calls = tmp_path / "agy.log"
    adapter = ADAPTERS["gemini"](AsyncMock())

    async def run():
        await adapter.submit("synthetic", str(tmp_path))
        return await adapter.result()

    result = asyncio.run(run())
    assert not result["ok"]
    argv, = calls.read_text().splitlines()
    assert MODEL in argv
    settings = argv.split("--settings ", 1)[1]
    assert json.JSONDecoder().raw_decode(settings)[0]["useG1Credits"] is False
    assert not any(x in argv.lower().split() for x in ("--use-credits", "--allow-paid", "--api-key"))


def test_probe_missing_binary_is_local(tmp_path, monkeypatch, fake_agy, registry_entry):
    from worker import probe
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_BIN", str(tmp_path / "absent" / "agy"))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "gemini")
    monkeypatch.setenv("PATH", str(tmp_path))
    report = asyncio.run(probe.probe("gemini"))
    assert report and report["health"] == "missing"
    assert not report.get("quota") and not fake_agy.exists()


def test_old_lease_cannot_report_after_return(site):
    ar, c, users, worker = site
    register(site)
    assert submit(site).is_success
    old = lease(site)
    ar.unlease(old["id"], WID, leased_at=old["leased_at"], attempt=old["attempt"])
    current = lease(site)
    assert old["leased_at"] != current["leased_at"] and old["attempt"] == current["attempt"]
    url = "/w/tasks/" + current["id"] + "/events"
    batch = [dict(kind="stdout", payload=dict(type="gemini.init", model="gemini-old")),
             dict(kind="stdout", payload=dict(type="turn.completed", usage=dict(input_tokens=3, output_tokens=8)))]

    def report(task):
        return c.post(url, headers=worker, json=dict(worker_id=WID, attempt=task["attempt"],
                                                      leased_at=task["leased_at"], events=batch))

    assert report(old).status_code == 409
    ar.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", ar.now(-60), current["id"])
    assert report(current).status_code == 409
    assert ar.op_status(current["id"])["exec_model"]["models"] == []
    assert not ar.db.one("SELECT 1 FROM project_tokens WHERE adapter='gemini'")


@pytest.mark.parametrize("separate", [True, False])
def test_mixed_gemini_turns_align_realtime_record_and_backfill(site, separate):
    """an earlier change review: known turn (100/12/60) + turn with missing input (out 2, cache 4) in one lease is
    partial; live counters (added then taken back when the unknown turn arrives, or never added in one
    batch), task_tokens/result, project stats and historical backfill all agree on no numeric total."""
    ar, c, users, worker = site
    register(site)
    assert submit(site).is_success
    task = lease(site)
    assert task and task["adapter"] == "gemini"
    owner = {"worker_id": WID, **{k: task[k] for k in ("attempt", "leased_at") if k in task}}
    base = "/w/tasks/" + task["id"]
    first = dict(type="turn.completed", turn_id="first",
                 usage=dict(input_tokens=100, output_tokens=12, cached_input_tokens=60))
    second = dict(type="turn.completed", turn_id="second",
                  usage=dict(output_tokens=2, cached_input_tokens=4))

    def post(*payloads):
        batch = [dict(kind="stdout", payload=p) for p in payloads]
        return c.post(base + "/events", headers=worker, json={**owner, "events": batch})

    def live():
        row = ar.db.one("SELECT tokens FROM project_tokens WHERE project='default' AND host='desk'"
                        " AND adapter='gemini'")
        used = ar.db.one("SELECT used_tokens FROM adapter_usage WHERE host='desk' AND adapter='gemini'")
        member = ar.db.one("SELECT submitter_member_id FROM tasks WHERE id=?", task["id"])["submitter_member_id"]
        personal = ar.db.one("SELECT used_tokens FROM gemini_personal_used WHERE member_id=? AND worker_id=?",
                             member, WID) if member else None
        return ((row or {}).get("tokens") or 0, (used or {}).get("used_tokens") or 0,
                (personal or {}).get("used_tokens") or 0)

    if separate:
        assert post(first).is_success
        assert live() == (112, 112, 0)
        assert post(second).is_success
    else:
        assert post(first, second).is_success
    assert live() == (0, 0, 0)
    assert c.post(base + "/complete", headers=worker, json=dict(owner, status="succeeded")).is_success
    result = c.get("/v1/tasks/" + task["id"] + "/result", headers=users["alice"]).json()["token_usage"]
    assert (result["state"], result["input_tokens"], result["output_tokens"], result["cache_read_tokens"],
            result["total_tokens"], result["cache_hit_rate"]) == ("partial", None, 14, 64, None, None)
    assert result["attempts"][0]["cache_hit_rate"] is None
    stats, = c.get("/v1/stats/usage", headers=users["alice"]).json()["projects"]
    assert (stats["tasks"], stats["missing"], stats["gemini"]) == (1, 1, 0)
    assert list(ar.token_usage.historical_totals(ar.db.conn)) == []
    member = ar.db.one("SELECT submitter_member_id FROM tasks WHERE id=?", task["id"])["submitter_member_id"]
    assert ar.db.one("SELECT used_tokens FROM gemini_personal_used WHERE member_id=? AND worker_id=?",
                     member, WID) is None
    ar.backfill_used(ar.db)
    assert ar.db.one("SELECT used_tokens FROM adapter_usage WHERE host='desk' AND adapter='gemini'")[
        "used_tokens"] == 0
