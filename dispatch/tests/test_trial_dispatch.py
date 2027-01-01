"""Local in-process HTTP routes, real SQLite and synthetic member instances only."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from common import trial_isolation as boundary
from server import app as scheduler
from test_task_append_outputs_integration import rt, ADMIN, WORKER, ONE, member, submit, lease, complete

auto_open = scheduler.auto_open
openai_entry = scheduler.openai_entry
TRIAL = "visitor@example.org"
OTHER = "private-person@example.org"


@pytest.fixture
def demo(rt):
    s, c = rt.s, rt.c
    web = member(s, c, TRIAL, ())
    mid = s.member_instance(TRIAL)
    s.db.run("INSERT INTO trial_grants VALUES(?,?,?,?,NULL)", "demo", TRIAL, mid, s.now())
    response = c.post("/v1/projects", headers=web, json={"name": "mine", "trusted": True})
    assert response.is_success, response.text
    assert s.db.one("SELECT trusted FROM projects WHERE name='mine'")["trusted"]
    assert response.json()["trusted"] is False
    _, key = s.issue_client_key("device", "submitter", "desktop", None, TRIAL, "agent", owner_email=TRIAL)
    rt.m.setattr(s, "trust_host", lambda h: True)
    return SimpleNamespace(s=s, c=c, mid=mid, web=web, api={"Authorization": "Bearer " + key})


def trial_lease(c, tid):
    r = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=ONE, features=[boundary.FEATURE]))
    assert r.is_success, r.text
    task = r.json()["task"]
    assert task and task["id"] == tid
    return task


def capable(s):
    s.db.run("UPDATE workers SET features=json_insert(features,'$[#]',?)", boundary.FEATURE)


def test_fail_closed_and_move(demo):
    s, c = demo.s, demo.c
    member(s, c, "admin@example.org", ())
    s.db.run("UPDATE members SET role='admin' WHERE email='admin@example.org'")
    tid = submit(c, demo.web, project="mine")["id"]
    assert not c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=ONE)).json()["task"]
    detail = c.get("/v1/tasks/" + tid, headers=demo.web)
    assert boundary.MESSAGE in detail.text, detail.text[:700]
    auto_open.sweep(s)
    auto_open.sweep(s)
    notices = s.db.all("SELECT target FROM tasks WHERE created_by='trial-isolation'")
    assert notices == [dict(target=s.member_instance("admin@example.org"))]
    capable(s)
    task = trial_lease(c, tid)
    assert task[boundary.FEATURE] and task["trusted"] is False
    result = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=ONE, attempt=task["attempt"], leased_at=task["leased_at"],
        status="failed", error_code=boundary.UNAVAILABLE, error_msg=boundary.MESSAGE))
    assert result.is_success, result.text
    assert s.get_task(tid)["status"] == "queued"
    assert not c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=ONE)).json()["task"]
    r = c.post("/w/register", headers=WORKER, json=dict(host="two", name="w", max_concurrency=4,
               adapters=["claude_code"], features=[boundary.FEATURE, "attachments", "task_append_v1"]))
    assert r.is_success, r.text
    moved = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id="two:w", features=[boundary.FEATURE])).json()["task"]
    assert moved and moved["id"] == tid and moved[boundary.FEATURE]


def test_api_automation_continuation_and_promotion(demo):
    s, c = demo.s, demo.c
    capable(s)
    tid = submit(c, demo.api, project="mine")["id"]
    task = trial_lease(c, tid)
    assert task[boundary.FEATURE] and not task["trusted"]
    complete(c, tid, task, result=dict(exit_code=0, final_text="done"))
    child = submit(c, demo.api, project="mine", continue_from=tid)["id"]
    task = trial_lease(c, child)
    assert task[boundary.FEATURE] and not task["trusted"]
    complete(c, child, task, result=dict(exit_code=0, final_text="done"))
    schedule = dict(owner_id=demo.mid, project="mine", client_id=None, name="hello", prompt="scheduled",
                    task_type="coding", repo=None, base_ref=None)
    user, _ = s.automations._resolve(s, schedule)
    with s.db.conn.transaction():
        scheduled = s.automations._submit(s, schedule, user)
    task = trial_lease(c, scheduled)
    assert task[boundary.FEATURE] and not task["trusted"]
    complete(c, scheduled, task, result=dict(exit_code=0, final_text="done"))
    assert c.delete("/v1/members/" + TRIAL, headers=ADMIN).is_success
    formal = member(s, c, TRIAL, ["mine"])
    assert s.member_instance(TRIAL) != demo.mid
    assert auto_open.trial_member(s.db, demo.mid)
    tid = submit(c, formal, project="mine")["id"]
    task = lease(c, tid)
    assert boundary.FEATURE not in task and task["trusted"]


def test_another_member_in_same_project_is_private(demo):
    s, c = demo.s, demo.c
    other = member(s, c, OTHER, ["mine"])
    assert c.post("/v1/projects", headers=other, json={"name": "private-project"}).is_success
    s.db.run("INSERT INTO member_projects(project,email,pname,created_at,created_by) VALUES(?,?,?,?,?)",
             s.project(), TRIAL, "private-project", s.now(), OTHER)
    s.db.run("UPDATE members SET name='PrivatePerson' WHERE email=?", OTHER)
    login = "private-subscription@example.org"
    s.db.run("""INSERT OR REPLACE INTO adapter_usage(host,adapter,account_raw,account_note)
                VALUES('one','claude_code',?,?)""", login, login)
    tid = submit(c, other, project="mine", title="private-job-title")["id"]
    task = lease(c, tid)
    assert boundary.FEATURE not in task and task["trusted"]
    for headers in (demo.web, demo.api):
        for path in ("projects", "projects/mine/members", "projects/mine/lead", "projects/mine/board",
                     "bot-packages/members?project=mine", "slots", "workers", "tasks", "facets", "stats", "me", "pool/summary", "me/workbench"):
            r = c.get("/v1/" + path, headers=headers)
            assert r.is_success or (headers == demo.api and r.status_code == 403), (path, r.text[:300])
            for token in (OTHER, login, "PrivatePerson", "private-project", "private-job-title", tid):
                assert token not in r.text, (path, token)
        for suffix in ("", "/events/recent", "/result"):
            assert c.get("/v1/tasks/" + tid + suffix, headers=headers).status_code in (403, 404)
        assert c.get("/v1/members", headers=headers).status_code == 403




def test_ide_trial_and_stale_poll(demo):
    s, c = demo.s, demo.c
    features = ["ide_live_v1", "task_model_v1", "prep", "model_policy_v1", boundary.FEATURE]
    s.db.run("UPDATE workers SET features=?", json.dumps(features))
    r = c.post("/v1/live", headers=demo.api, json=dict(project="mine", adapter="claude_code", idempotency_key="live"))
    assert r.is_success, r.text
    for poll in (features[:-1], features):
        response = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=ONE, features=poll))
        assert response.is_success, response.text
        task = response.json()["task"]
        if poll == features:
            assert task and task["ide_live_v1"] and task[boundary.FEATURE] and not task["trusted"]
        else:
            assert not task
