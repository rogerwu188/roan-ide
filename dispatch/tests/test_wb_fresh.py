"""WB-FRESH: a first workbench turn cancelled before any lease, then the top box again.

Real REST handlers with synthetic members and workers in an in-memory database.
"""
import pytest

from test_backlog15_acceptance import A, OLD, PROJECT, pool as synthetic_pool  # noqa: F401
from test_wb_turns import pool, send, web  # noqa: F401


def test_cancelled_unleased_first_turn_keeps_chain(pool):
    p = pool
    p.register(A)
    first = send(p, "make sky")
    p.request(f"/v1/tasks/{first['id']}/cancel", headers=web())
    again = send(p, "make sky, please")
    assert again["continued_from"] == first["id"] and again["session_key"] == first["session_key"]
    assert "make sky" in p.take(A, again["id"])["prompt"]
    p.finish(again["id"], OLD)
    follow = send(p, "address?")
    assert follow["continued_from"] == again["id"]


def test_prequeued_before_cancel_still_continues(pool):
    p = pool
    p.register(A)
    first = send(p, "make sky")
    second = send(p, "only blue", priority=0)
    p.request(f"/v1/tasks/{first['id']}/cancel", headers=web())
    assert second["continued_from"] == first["id"] and p.take(A, second["id"])
    p.finish(second["id"], OLD)
    assert send(p, "address?")["continued_from"] == second["id"]


@pytest.mark.parametrize("case", ["prep_failed", "mapping_lost", "detail"])
def test_stranded_chain_continues_in_place(pool, case):
    from server import app as s
    p = pool
    p.register(A)
    first = send(p, "make sky")
    if case == "detail":
        p.request(f"/v1/tasks/{first['id']}/cancel", headers=web())
    else:
        p.take(A, first["id"])
        if case == "prep_failed":
            p.request(f"/w/tasks/{first['id']}/complete", worker_id=p.active.pop(first["id"]), status="failed",
                      error_code="ATTACHMENT_DOWNLOAD")
        else:
            p.finish(first["id"], OLD)
            s.db.run("DELETE FROM sessions WHERE session_key=?", first["session_key"])
    before = s.db.one("SELECT COUNT(*) n FROM tasks")["n"]
    if case == "detail":
        r = p.client.post(f"/v1/tasks/{first['id']}/messages", headers=web(), json={"prompt": "address?"})
    else:
        r = p.client.post("/v1/tasks", headers=web(), json=dict(project=PROJECT, prompt="address?"))
    assert r.is_success, r.text
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == before + 1
    follow = s.db.one("SELECT * FROM tasks WHERE continued_from=?", first["id"])
    assert follow["session_key"] == first["session_key"]
    job = p.take(A, follow["id"])
    assert "make sky" in job["prompt"] and "address?" in job["prompt"]
    assert not job["native_session_id"] and job["work_subdir"].endswith(follow["id"])
