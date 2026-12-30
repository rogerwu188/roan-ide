"""opt-in continuation via the same submission path as ordinary tasks."""
import pytest

from test_case_45_receipts import ADMIN, WORKER, WID, events, lease, register, runtime, submit


@pytest.fixture(autouse=True)
def allow_test_repo(runtime):
    s, *_ = runtime
    s.project_repositories.grant(s.db, "default", "org/repo", "org/repo")


def test_existing_session(runtime):
    s, c, a, b, advance = runtime
    parent = submit(c, a, session_key="thread", repo="org/repo", base_ref="main", adapter="codex")
    child = submit(c, a, continue_from=parent["id"])
    assert child["session_key"] == "thread"
    assert (child["repo"], child["base_ref"], child["adapter"]) == ("org/repo", "main", "codex")
    assert child["continued_from"] == events(c, a)[-1]["continued_from"] == parent["id"]
    step = submit(c, a, continue_from=child["id"], base_ref="next")
    assert step["session_key"] == "thread" and step["base_ref"] == "next"
    assert step["continued_from"] == child["id"]


def test_scope(runtime, monkeypatch):
    s, c, a, b, advance = runtime
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "other"}).is_success
    parent = submit(c, ADMIN, project="other")
    body = dict(prompt="change", continue_from=parent["id"])
    assert c.post("/v1/tasks", headers=a, json=body).status_code in (403, 404)
    assert c.post("/v1/tasks", headers=ADMIN, json=dict(body, project="default")).status_code == 400
    assert not s.get_task(parent["id"])["session_key"]
    assert submit(c, ADMIN, **body)["project"] == "other"


def test_parallel_then_resume(runtime):
    s, c, a, b, advance = runtime
    register(c)
    register(c, "two")
    first = submit(c, a)
    advance(1)
    second = submit(c, a)
    assert first["session_key"] is second["session_key"] is None
    lease(c, first["id"])
    lease(c, second["id"], "two:w")
    assert c.post(f"/w/tasks/{first['id']}/complete", headers=WORKER, json=dict(
        worker_id=WID, status="succeeded", native_session_id="private-native")).is_success
    child = submit(c, a, continue_from=first["id"])
    assert child["session_key"] and child["session_key"] == s.get_task(first["id"])["session_key"]
    assert "private-native" not in str(child)
    task = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": WID}).json()["task"]
    assert task["id"] == child["id"] and task["native_session_id"] == "private-native"
    assert events(c, a)[-1]["continued_from"] == first["id"]


def test_offline(runtime):
    s, c, a, b, advance = runtime
    register(c)
    parent = submit(c, a)
    lease(c, parent["id"])
    assert c.post(f"/w/tasks/{parent['id']}/complete", headers=WORKER, json=dict(
        worker_id=WID, status="succeeded")).is_success
    s.db.run("UPDATE workers SET status='offline'")
    child = submit(c, a, continue_from=parent["id"])
    assert child["wait_reason"] == "SESSION_OFFLINE" and child["resume_warning"]
    assert events(c, a)[-1]["expect"] == child["expect"]
    register(c, "two")
    assert not c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "two:w"}).json()["task"]


def test_push_inherited(runtime):
    """A continuation pushes like its chain unless push=false is given; a chain without push stays null."""
    s, c, a, b, advance = runtime
    root = submit(c, a, repo="org/repo", push=True)
    plain = submit(c, a, continue_from=root["id"])            # inherits: push to its own ar/<id>
    deep = submit(c, a, continue_from=plain["id"])             # inherits through the chain
    assert s.get_task(plain["id"])["push"] == s.get_task(deep["id"])["push"] == "1"
    assert plain["push"] == "1"
    off = submit(c, a, continue_from=deep["id"], push=False)
    assert s.get_task(off["id"])["push"] is None
    named = submit(c, a, repo="org/repo", push="feature/x")
    assert s.get_task(submit(c, a, continue_from=named["id"])["id"])["push"] == "feature/x"
    bare = submit(c, a, repo="org/repo")
    assert s.get_task(submit(c, a, continue_from=bare["id"])["id"])["push"] is None


def test_push_inherited_reaches_worker(runtime):
    s, c, a, b, advance = runtime
    parent = submit(c, a, repo="org/repo", push=True, adapter="codex")
    child = submit(c, a, continue_from=parent["id"])
    assert s.get_task(child["id"])["push"] == "1"      # stored as the worker reads it at lease time
