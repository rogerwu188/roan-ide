"""A mailbox is received by its session's machine, independently of who sent the ticket."""
import pytest

from test_worker_authorization import call, enroll, rt, site, submit  # noqa: F401


@pytest.mark.parametrize("operation", ["ack", "done"])
@pytest.mark.parametrize("via", ["rest", "mcp"])
def test_sender_may_read_but_never_receive(rt, operation, via):
    s, c, a, b = rt
    c.get("/v1/inbox/local", headers=a)
    tid = submit(c, b, target="local", kind="inbox")
    assert c.get(f"/v1/tasks/{tid}", headers=b).status_code == 200
    data = {"receipt": "test"} if operation == "done" else {}
    if via == "rest":
        response = c.post(f"/v1/tasks/{tid}/{operation}", headers=b, json=data)
        assert response.status_code == 403
    else:
        result = call(c, b, operation + "_ticket", task_id=tid, **data)
        assert result["isError"] and "403" in str(result)
    assert s.db.one("SELECT status,result FROM tasks WHERE id=?", tid) == {"status": "queued", "result": None}


def test_receipt_after_poll_and_upgrade(rt):
    s, c, a, b = rt
    tid = submit(c, b, target="Coordinator", kind="inbox")
    assert c.post(f"/v1/tasks/{tid}/ack", headers=b).status_code == 403
    assert tid in str(call(c, a, "check_inbox", target="Coordinator"))
    assert c.post(f"/v1/tasks/{tid}/ack", headers=a).json()["changed"]
    assert not call(c, a, "ack_ticket", task_id=tid).get("isError")
    # Another process on the same enrolled machine may take over without a new ar.py configuration.
    same = enroll(c, "one", "second")
    assert not call(c, same, "done_ticket", task_id=tid, receipt="完成").get("isError")
    assert not c.post(f"/v1/tasks/{tid}/done", headers=a, json={"receipt": "完成"}).json()["changed"]
    assert c.get(f"/v1/tasks/{tid}/result", headers=b).json()["result"]["receipt"] == "完成"


def test_binding_can_be_set_before_first_poll_or_corrected(rt):
    s, c, a, b = rt
    path = "/v1/projects/default/staff/inbox"
    assert c.post(path, json=dict(target="letter", display_name="信箱", role="收件",
                                  bound_worker_id="one:desk")).status_code == 201
    tid = submit(c, target="letter", kind="inbox")
    assert c.get("/v1/inbox/letter", headers=b).status_code == 403
    assert c.patch(path + "/letter", headers=b, json={"bound_worker_id": "two:desk"}).status_code == 403
    assert c.post(f"/v1/tasks/{tid}/ack", headers=a).status_code == 200
    assert c.patch(path + "/letter", json={"bound_worker_id": "two:desk"}).status_code == 200
    assert c.post(f"/v1/tasks/{tid}/done", headers=a, json={"receipt": "x"}).status_code == 403
    assert c.post(f"/v1/tasks/{tid}/done", headers=b, json={"receipt": "ok"}).status_code == 200


def test_same_name_in_another_project_does_not_grant_receipt(rt):
    s, c, a, b = rt
    s.db.run("INSERT INTO projects(name,created_at) VALUES('other',?)", s.now())
    for p, wid in (("default", "one:desk"), ("other", "two:desk")):
        s.db.ensure_inbox(p, "desk")
        s.db.run("UPDATE inbox_staff SET bound_worker_id=? WHERE project=? AND target='desk'", wid, p)
    tid = submit(c, a, target="desk", project="other", kind="inbox")
    assert c.get("/v1/inbox/desk", headers=a).json()["tasks"] == []
    assert c.post(f"/v1/tasks/{tid}/ack", headers=a).status_code == 403
    assert c.post(f"/v1/tasks/{tid}/done", headers=b, json={"receipt": "ok"}).status_code == 200


def test_release_success_auto_receipt_is_limited_to_own_notice(rt):
    _, c, a, b = rt
    args = dict(kind="inbox", target="Operations", submitter="release-monitor", title="发布 测试 成功")
    tid = submit(c, a, **args, idempotency_key="release-" + "a"*40 + "-成功")
    unrelated = submit(c, a, **args)
    assert c.post(f"/v1/tasks/{unrelated}/ack", headers=a).status_code == 403
    assert c.post(f"/v1/tasks/{tid}/ack", headers=b).status_code == 403
    assert c.post(f"/v1/tasks/{tid}/ack", headers=a).status_code == 200
    assert c.post(f"/v1/tasks/{tid}/done", headers=a, json={"receipt": "ok"}).status_code == 200


def test_legacy_combined_poll_pins_only_the_old_group(rt):
    s, c, a, b = rt
    for name in ("other", "later"):
        s.db.run("INSERT INTO projects(name,created_at) VALUES(?,?)", name, s.now())
    old = {submit(c, target="old", kind="inbox", project=p) for p in ("default", "other")}
    s.db.run("INSERT INTO inbox_sessions(target,last_poll_at) VALUES('old',?)", s.now())
    new = submit(c, target="old", kind="inbox", project="later")
    for _ in range(2):
        assert {t["id"] for t in c.get("/v1/inbox/old", headers=a).json()["tasks"]} == old
        assert c.get("/v1/inbox/old", headers=b).status_code == 403
        assert c.post(f"/v1/tasks/{new}/ack", headers=a).status_code == 403
