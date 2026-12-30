"""GET /v1/projects/{p}/board and get_project_board. Synthetic SQLite and worker protocol, no network."""
import asyncio
import json
import re

import pytest

from test_cont_quota_acceptance import ADMIN, PROJECT, REPO, WORKER, lease, rt  # noqa: F401
from test_merge_queue import A, B, W, err, finish, person, run, submit
from test_case_79_personal_key_projects import mcp_call, mcp_runtime

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.\w+")
LIMITED = {"id", "title", "dispatcher", "mine", "state", "state_text", "created_at", "started_at", "finished_at",
           "last_output_at", "running_s"}   # all a member gets of someone else's order


def board(c, auth, window=None, project=PROJECT):
    return c.get(f"/v1/projects/{project}/board" + (f"?window={window}" if window else ""), headers=auth)


def fail(c, tid, code, text=None):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=W, status="failed", error_code=code, error_msg="synthetic", native_session_id="synthetic",
        result={"final_text": text} if text else {}))
    assert r.is_success, r.text


def age(s, tid, days):
    s.db.run("UPDATE tasks SET created_at=?, finished_at=CASE WHEN finished_at IS NULL THEN NULL ELSE ? END WHERE id=?",
             s.now(-86400 * days), s.now(-86400 * days + 60), tid)


def leased(c, auth, **kw):
    tid = submit(c, auth, **kw)
    assert lease(c, W)["id"] == tid
    return tid


def by_name(data):
    return {m["dispatcher"]["name"]: m for m in data["members"]}


@pytest.fixture
def filled(rt):
    s, c, _ = rt
    assert c.post(f"/v1/projects/{PROJECT}/repos", headers=ADMIN, json={"repo": REPO}).is_success
    people = {n: person(c, s, f"{n}@example.invalid", "admin" if n == "boss" else "member")
              for n in ("lead", "bob", "amy", "boss")}
    s.project_roles.set_lead(s.db, PROJECT, "lead@example.invalid", "test", s.now())
    bob, amy = people["bob"][1], people["amy"][1]
    ids = {"ok": run(c, bob, title="改登录页 联系 someone@example.invalid"), "amy_ok": run(c, amy, title="加导出")}
    ids["nochange"] = leased(c, bob, title="等决定的单")
    finish(c, ids["nochange"], A, B, code_changed=False, final_text="## 需要你决定用方案一还是方案二\n细节")
    ids["bad"] = leased(c, bob, title="失败的单")
    fail(c, ids["bad"], "AGENT_FAILED", "\n**编译不过**，请找 dev@example.invalid 用 ark_c_" + "x" * 30 + " " + "长" * 100)
    ids["amy_bad"] = leased(c, amy, title="缺回执的单")
    fail(c, ids["amy_bad"], "AGENT_FAILED")
    ids["old3"], ids["old7"], ids["old9"] = (run(c, bob, title=f"{n} 天前", head=h * 40) for n, h in ((2, "c"), (5, "d"), (9, "e")))
    for key, days in (("old3", 2), ("old7", 5), ("old9", 9)):
        age(s, ids[key], days)
    ids["running"] = leased(c, bob, title="在跑的单")
    ids["queued"] = submit(c, amy, title="排队的单")
    return s, c, people, ids


@pytest.mark.parametrize("who", ["boss", "lead", "key"])
def test_admin_and_lead_see_everything(filled, who):
    s, c, people, ids = filled
    r = board(c, ADMIN if who == "key" else people[who][0])
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["view"], d["window"], d["lead"]["name"], d["member_count"]) == ("full", "24h", "lead", 3)   # an admin is not a project member
    assert d["counts"] == {"running": 1, "queued": 1, "merge_pending": 5}
    assert set(d["code_defaults"]) == {"repo", "base_ref", "push", "summary"}
    run_, queued = d["active"]
    assert (run_["id"], run_["dispatcher"]["name"], run_["state"]) == (ids["running"], "bob", "running")
    assert run_["machine"] and run_["running_s"] >= 0 and "last_output_at" in run_
    assert (queued["id"], queued["state"]) == (ids["queued"], "queued") and queued["queue_reason_text"]
    assert d["merge"]["can_resolve"] is True and d["merge"]["count"] == 5
    assert {i["task_id"] for i in d["merge"]["items"]} >= {ids["ok"], ids["amy_ok"]}
    done = {t["id"]: t for t in d["finished"]}
    assert len(done) == 8 and ids["running"] not in done
    # the receipt's first line, plain, at most 80 characters; without a receipt the code in words
    assert done[ids["bad"]]["reason"].startswith("编译不过") and len(done[ids["bad"]]["reason"]) <= 80
    assert done[ids["amy_bad"]]["reason"] == "执行器运行失败"
    assert "reason" not in done[ids["ok"]]


def test_no_changes_is_not_a_failure(filled):
    s, c, people, ids = filled
    d = board(c, people["lead"][0]).json()
    t = next(t for t in d["finished"] if t["id"] == ids["nochange"])
    assert s.db.one("SELECT error_code FROM tasks WHERE id=?", ids["nochange"])["error_code"] == "DELIVERY_NO_CHANGES"
    assert (t["state"], t["state_text"], t["reason"]) == ("no_changes", "未交付改动", "需要你决定用方案一还是方案二")
    assert (by_name(d)["bob"]["failed"], by_name(d)["bob"]["no_changes"]) == (1, 1)


def test_counts_by_dispatcher_and_windows(filled):
    s, c, people, ids = filled
    want = {None: (4, 1), "24h": (4, 1), "3d": (5, 2), "7d": (6, 3)}   # bob: sent, succeeded
    for window, (sent, ok) in want.items():
        m = by_name(board(c, people["lead"][0], window).json())
        assert set(m) == {"bob", "amy"}
        b, a = m["bob"], m["amy"]
        assert (b["sent"], b["succeeded"], b["failed"], b["no_changes"], b["running"], b["queued"]) == (sent, ok, 1, 1, 1, 0)
        assert (a["sent"], a["succeeded"], a["failed"], a["running"], a["queued"]) == (3, 1, 1, 0, 1)
        assert b["latest"]["title"] == "在跑的单" and a["latest"]["id"] == ids["queued"]
        assert [t["id"] for t in b["recent"]][0] == ids["running"] and len(b["recent"]) == 7   # not cut by the window
        assert all(t["dispatcher"]["member_id"] == b["dispatcher"]["member_id"] for t in b["recent"])
    r = board(c, people["lead"][0], "2h")
    assert r.status_code == 400 and err(r) == "BAD_WINDOW"


def test_recent_and_finished_limits(filled):
    s, c, people, ids = filled
    cols = [r["name"] for r in s.db.all("PRAGMA table_info(tasks)") if r["name"] not in ("id", "idempotency_key")]
    for i in range(60):
        s.db.run(f"INSERT INTO tasks(id,{','.join(cols)}) SELECT ?,{','.join(cols)} FROM tasks WHERE id=?", f"t_copy{i}", ids["amy_ok"])
    d = board(c, people["lead"][0]).json()
    assert len(d["finished"]) == 50 and len(by_name(d)["amy"]["recent"]) == 20 and by_name(d)["amy"]["sent"] == 63


@pytest.mark.parametrize("auth", [0, 1])   # the web session and the personal key
def test_member_sees_own_orders_in_full_and_others_briefly(filled, auth):
    s, c, people, ids = filled
    r = board(c, people["amy"][auth], "7d")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["view"] == "member" and d["counts"]["merge_pending"] == 5
    rows = d["active"] + d["finished"] + [t for m in d["members"] for t in m["recent"]]
    others, own = [t for t in rows if not t["mine"]], [t for t in rows if t["mine"]]
    assert {t["dispatcher"]["name"] for t in others} == {"bob"} and {t["dispatcher"]["name"] for t in own} == {"amy"}
    # How far the hand-in of files is shows for everybody, never which file it is.
    assert all(set(t) <= LIMITED | {"finishing", "agent_done_at"} for t in others)
    assert all((t.get("finishing") or {}).get("file") is None for t in others)
    assert next(t for t in own if t["id"] == ids["queued"])["queue_reason_text"]
    assert next(t for t in own if t["id"] == ids["amy_bad"])["reason"] == "执行器运行失败"
    assert d["merge"]["can_resolve"] is False
    assert [i["task_id"] for i in d["merge"]["items"]] == [ids["amy_ok"]] and d["merge"]["count"] == 1


def test_outsider_is_refused(filled):
    s, c, people, ids = filled
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "elsewhere"}).is_success
    for auth in people["bob"]:
        r = board(c, auth, project="elsewhere")
        assert r.status_code == 403 and err(r) == "PROJECT_FORBIDDEN", r.text
    assert board(c, {}).status_code == 401
    r = board(c, ADMIN, project="nowhere")
    assert r.status_code == 404 and err(r) == "UNKNOWN_PROJECT"
    d = board(c, ADMIN, project="elsewhere").json()
    assert (d["active"], d["members"], d["finished"], d["merge"]["items"]) == ([], [], [], [])


def test_no_email_or_key_in_any_view(filled):
    s, c, people, ids = filled
    s.db.run("UPDATE merge_requests SET note='联系 a@example.invalid', repo='git@example.invalid:o/r.git'")
    for auth in (ADMIN, *(p[0] for p in people.values())):
        text = board(c, auth, "7d").text
        assert not EMAIL.search(text) and "ark_c_" not in text


def test_mcp_tool_matches_the_page(filled):
    s, c, people, ids = filled

    async def go():
        async with mcp_runtime(s) as m:
            got, bad = mcp_call(m, people["lead"][1], "get_project_board", project=PROJECT, window="3d")
            assert not bad and got["view"] == "full" and got["window"] == "3d"
            web = board(c, people["lead"][0], "3d").json()
            assert set(got) == set(web) and got["members"][0]["sent"] == web["members"][0]["sent"]
            got, bad = mcp_call(m, people["amy"][1], "get_project_board", project=PROJECT)
            assert not bad and got["view"] == "member" and not EMAIL.search(json.dumps(got))
            assert c.post("/v1/projects", headers=ADMIN, json={"name": "elsewhere"}).is_success
            got, bad = mcp_call(m, people["amy"][1], "get_project_board", project="elsewhere")
            assert bad and "PROJECT_FORBIDDEN" in got["content"][0]["text"]

    asyncio.run(go())
