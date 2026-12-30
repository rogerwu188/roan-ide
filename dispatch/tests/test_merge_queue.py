"""待合并 records for the project lead. Synthetic SQLite, synthetic worker protocol, no network."""
import asyncio
import json

from test_cont_quota_acceptance import ADMIN, BASE, PROJECT, REPO, WORKER, lease, rt, task  # noqa: F401
from test_case_79_personal_key_projects import mcp_call, mcp_runtime

A, B, C, D = (x * 40 for x in "abcd")
W = "one:w"
CODING = dict(repo=REPO, base_ref=BASE, push=True, task_type="coding", project=PROJECT)


def person(c, s, email, role="member"):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=[PROJECT]))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(email), s.project(), email, s.now(3600))
    web = {"Cookie": s.SESSION_COOKIE + "=" + email, "X-AR-Session": "1"}
    k = c.post("/v1/me/key", headers=web, json={"project": PROJECT})
    assert k.is_success, k.text
    return web, {"Authorization": "Bearer " + k.json()["key"]}


def setup(rt):
    s, c, _ = rt
    people = {n: person(c, s, f"{n}@example.invalid", "admin" if n == "boss" else "member")
              for n in ("lead", "bob", "boss")}
    # the project's lead (written when a member creates it; set directly here)
    s.project_roles.set_lead(s.db, PROJECT, "lead@example.invalid", "test", s.now())
    return s, c, people


def submit(c, auth, **kw):
    r = c.post("/v1/tasks", headers=auth, json={"prompt": "change", **CODING, **kw})
    assert r.is_success, r.text
    return r.json()["id"]


def finish(c, tid, base, head, status="succeeded", **extra):
    result = dict(base_commit=base, commit_sha=head, push=dict(branch="ar/" + tid, pushed=True, commit_sha=head),
                  test_evidence={"version": 1, "passed": 7, "failed": 0, "blocked": 0})
    result.update(extra)
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=W, status=status, result=result, native_session_id="synthetic"))
    assert r.is_success, r.text


def run(c, auth, base=A, head=B, **kw):
    tid = submit(c, auth, **kw)
    assert lease(c, W)["id"] == tid
    finish(c, tid, base, head)
    return tid


def err(r):
    body = r.json()
    return body.get("error_code") or (body.get("detail") or {}).get("error_code")


def queue(c, auth, state="pending"):
    return c.get(f"/v1/projects/{PROJECT}/merge-requests?state={state}", headers=auth)


def test_generation_conditions(rt):
    s, c, people = setup(rt)
    bob = people["bob"][1]
    lead = people["lead"][1]
    good = run(c, bob, title="改登录页")
    # no changes (delivery check fails), failed, not pushed (no push requirement): none of them is recorded
    no_change = submit(c, bob)
    assert lease(c, W)["id"] == no_change
    finish(c, no_change, A, B, code_changed=False)
    failed = submit(c, bob)
    assert lease(c, W)["id"] == failed
    finish(c, failed, A, B, status="failed")
    unpushed = submit(c, bob, require_changes=False)
    assert lease(c, W)["id"] == unpushed
    finish(c, unpushed, A, B, push=None)
    cancelled = submit(c, bob)
    assert c.post(f"/v1/tasks/{cancelled}/cancel", headers=ADMIN).is_success
    assert task(c, bob, no_change)["status"] == "failed" and task(c, bob, unpushed)["status"] == "succeeded"

    r = queue(c, lead)
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert [i["task_id"] for i in items] == [good] and r.json()["count"] == 1
    item = items[0]
    assert (item["title"], item["submitter"], item["by_lead"], item["repo"], item["base_ref"], item["base_commit"],
            item["branch"], item["commit_sha"], item["state"], item["new_commits"]) == (
        "改登录页", item["submitter"], False, REPO, BASE, A, "ar/" + good, B, "pending", False)
    assert item["submitter"] and item["finished_at"] and item["tests"]["state"] == "passed"
    assert "@" not in r.text and "ark_" not in r.text   # no email, no key
    # the lead's own order is recorded too, marked by_lead
    mine = run(c, lead, head=C)
    rows = {i["task_id"]: i for i in queue(c, lead).json()["items"]}
    assert rows[mine]["by_lead"] is True and list(rows) == [good, mine]   # oldest finish first


def test_continuation_updates_same_record(rt):
    s, c, people = setup(rt)
    bob, lead = people["bob"][1], people["lead"][1]
    root = run(c, bob)
    r = c.post(f"/v1/merge-requests/{root}/resolve", headers=lead, json={"state": "merged", "merged_commit": D})
    assert r.is_success and r.json()["item"]["state"] == "merged", r.text
    child = submit(c, bob, continue_from=root)
    assert lease(c, W)["id"] == child
    finish(c, child, B, C)
    assert task(c, bob, child)["status"] == "succeeded"
    rows = queue(c, lead, "all").json()["items"]
    assert len(rows) == 1
    assert (rows[0]["task_id"], rows[0]["commit_sha"], rows[0]["state"], rows[0]["new_commits"],
            rows[0]["merged_commit"]) == (child, C, "pending", True, None)
    assert task(c, bob, root)["merge"]["superseded_by"] == child
    # the same commit reported again changes nothing
    s.merge_queue.on_finished(child, s.now())
    assert len(queue(c, lead, "all").json()["items"]) == 1


def test_permissions_and_resolution(rt):
    s, c, people = setup(rt)
    (bob_web, bob), (lead_web, lead), (_, boss) = people["bob"], people["lead"], people["boss"]
    tid = run(c, bob, notify="bob-inbox")
    for who in (lead, boss, ADMIN, lead_web):
        assert queue(c, who).status_code == 200
    r = queue(c, bob)
    assert r.status_code == 403 and err(r) == "MERGE_LEAD_REQUIRED"
    r = c.post(f"/v1/merge-requests/{tid}/resolve", headers=bob, json={"state": "merged"})
    assert r.status_code == 403 and err(r) == "MERGE_LEAD_REQUIRED"
    # a member sees the merge state of their own orders only (管理台)
    own = c.get(f"/v1/projects/{PROJECT}/merge-requests?mine=true", headers=bob_web).json()
    assert [i["task_id"] for i in own["items"]] == [tid]
    assert c.get(f"/v1/projects/{PROJECT}/merge-requests?mine=true", headers=lead_web).json()["items"] == []

    # returned needs a reason; the dispatcher gets a receipt (list_events) and an inbox ticket (notify)
    r = c.post(f"/v1/merge-requests/{tid}/resolve", headers=lead, json={"state": "returned"})
    assert r.status_code == 400 and err(r) == "NOTE_REQUIRED"
    body = {"state": "returned", "note": "缺少单元测试"}
    r = c.post(f"/v1/merge-requests/{tid}/resolve", headers=lead, json=body)
    assert r.is_success and r.json()["changed"] is True, r.text
    again = c.post(f"/v1/merge-requests/{tid}/resolve", headers=lead, json=body)
    assert again.is_success and again.json()["changed"] is False
    events = c.get("/v1/events", headers=bob).json()["events"]
    back = [e for e in events if e["type"] == "merge_returned"]
    assert len(back) == 1 and back[0]["reason"] == "缺少单元测试" and back[0]["task_id"] == tid
    tickets = s.db.all("SELECT title FROM tasks WHERE kind='inbox' AND target='bob-inbox' AND title LIKE '%退回%'")
    assert len(tickets) == 1 and "缺少单元测试" in tickets[0]["title"]
    # visible on the order: status, result and the task list
    merge = task(c, bob, tid)["merge"]
    assert (merge["state"], merge["reason"], merge["state_text"]) == ("returned", "缺少单元测试", "已退回（缺少单元测试）")
    assert c.get(f"/v1/tasks/{tid}/result", headers=bob).json()["merge"]["state"] == "returned"
    listed = {t["id"]: t for t in c.get("/v1/tasks", headers=bob).json()["tasks"]}
    assert listed[tid]["merge"]["state"] == "returned"
    # admin may also resolve; bad input is refused
    r = c.post(f"/v1/merge-requests/{tid}/resolve", headers=boss, json={"state": "merged", "merged_commit": "zz"})
    assert r.status_code == 400 and err(r) == "BAD_COMMIT"
    r = c.post(f"/v1/merge-requests/{tid}/resolve", headers=boss, json={"state": "done"})
    assert err(r) == "BAD_STATE"
    r = c.post(f"/v1/merge-requests/{tid}/resolve", headers=boss, json={"state": "void", "note": "不需要"})
    assert r.is_success and task(c, bob, tid)["merge"]["state_text"] == "已作废"
    r = c.post("/v1/merge-requests/t_missing/resolve", headers=boss, json={"state": "void"})
    assert r.status_code == 404 and err(r) == "MERGE_REQUEST_NOT_FOUND"


def test_lead_setting_and_events(rt):
    s, c, people = setup(rt)
    (_, bob), (lead_web, lead), (boss_web, boss) = people["bob"], people["lead"], people["boss"]
    info = c.get(f"/v1/projects/{PROJECT}/lead", headers=boss_web).json()
    assert info["lead"]["name"] == "lead" and info["can_edit"] is True and "@" not in str(info)
    bob_id = next(m["member_id"] for m in info["candidates"] if m["name"] == "bob")
    lead_info = c.get(f"/v1/projects/{PROJECT}/lead", headers=lead_web).json()
    assert lead_info["can_resolve"] is True and lead_info["my_role"] == "owner"
    assert lead_info["can_edit"] is True   # the lead may hand the role on
    r = c.put(f"/v1/projects/{PROJECT}/lead", headers=people["bob"][0], json={"member_id": bob_id})
    assert r.status_code == 403 and err(r) == "PROJECT_LEAD_REQUIRED"

    tid = run(c, bob, title="加导出按钮")
    events = c.get("/v1/events", headers=lead).json()["events"]
    hit = [e for e in events if e["type"] == "merge_pending"]
    assert len(hit) == 1 and (hit[0]["task_id"], hit[0]["title"], hit[0]["message"]) == (tid, "加导出按钮", "有新的合并请求")
    assert hit[0]["submitter"] and hit[0]["by_lead"] is False
    assert not [e for e in c.get("/v1/events", headers=bob).json()["events"] if e["type"] == "merge_pending"]

    # the admin names bob the lead: bob may now list, the creator may not
    r = c.put(f"/v1/projects/{PROJECT}/lead", headers=boss_web, json={"member_id": bob_id})
    assert r.is_success and r.json()["lead"]["name"] == "bob", r.text
    assert queue(c, bob).status_code == 200
    assert err(queue(c, lead)) == "MERGE_LEAD_REQUIRED"
    r = c.put(f"/v1/projects/{PROJECT}/lead", headers=boss_web, json={"member_id": "nobody"})
    assert r.status_code == 404 and err(r) == "UNKNOWN_MEMBER"

    # the dispatch rules tell every dispatcher that the lead merges
    rules = s.op_dispatch_rules({"role": "admin", "via": "key", "name": "admin"}, PROJECT)["rules"]
    assert "编程单做完后由项目负责人合并和发布" in rules and "continue_from" in rules


def test_merged_commit_must_not_predate_delivery(rt):
    s, c, people = setup(rt)
    lead = people["lead"][1]
    tid = run(c, people["bob"][1])
    url = f"/v1/merge-requests/{tid}/resolve"
    finished = "2026-12-23T02:13:00.000000Z"
    s.db.run("UPDATE merge_requests SET finished_at=? WHERE task_id=?", finished, tid)

    def release(seq, sha, at):
        s.db.run("INSERT INTO site_releases(seq,version,commit_sha,released_at) VALUES(?,?,?,?)",
                 seq, f"0.5.{seq}", sha, at)

    release(1, D, "2026-12-23T01:45:00+00:00")
    release(2, D, "2026-12-23T04:00:00Z")  # redeploying a commit doesn't change its contents
    for sha in (D, D.upper(), D[:7]):
        r = c.post(url, headers=lead, json={"state": "merged", "merged_commit": sha})
        assert r.status_code == 409 and err(r) == "MERGED_COMMIT_TOO_EARLY"
        assert all(x in r.json()["error_msg"] for x in ("0.5.1", "01:45", "02:13", "早于任务完成时间"))
    item, = queue(c, lead).json()["items"]
    assert item["state"] == "pending" and not item["merged_commit"] and not item["resolved_at"]

    release(3, D[:7] + "a" * 33, "2026-12-23T01:46:00Z")
    release(4, A, "2026-12-23T02:13:00+00:00")
    release(5, B, "2026-12-23T02:14:00Z")
    # Ambiguous abbreviation, unknown SHA, equal time, later release and no SHA are all allowed.
    for sha in (D[:7], C, A, B, None):
        r = c.post(url, headers=lead, json={"state": "merged", "merged_commit": sha})
        assert r.is_success and r.json()["item"]["merged_commit"] == sha, r.text


def test_only_admin_can_reopen_with_a_recorded_reason(rt):
    s, c, people = setup(rt)
    bob, lead, boss = (people[n][1] for n in ("bob", "lead", "boss"))
    tid = run(c, bob)
    url = f"/v1/merge-requests/{tid}/resolve"
    assert c.post(url, headers=lead, json={"state": "merged", "merged_commit": D}).is_success
    body = {"state": "pending", "note": "误填了上个版本的提交号"}
    for who in (bob, lead):
        assert c.post(url, headers=who, json=body).status_code == 403
    for invalid, code in [({"note": " "}, "NOTE_REQUIRED"), ({"merged_commit": C}, "BAD_COMMIT"),
                          ({"published": True}, "RELEASE_NOT_REQUESTED")]:
        assert err(c.post(url, headers=ADMIN, json=body | invalid)) == code
    assert task(c, bob, tid)["merge"]["merged_commit"] == D

    async def correct():
        async with mcp_runtime(s) as m:
            out, bad = mcp_call(m, boss, "resolve_merge_request", task_id=tid, **body)
            assert not bad and out["changed"]
            assert out["item"]["note"] == body["note"]
            out, bad = mcp_call(m, boss, "resolve_merge_request", task_id=tid, **body)
            assert not bad and not out["changed"]

    asyncio.run(correct())
    item, = queue(c, lead).json()["items"]
    assert item["state"] == "pending" and item["note"] == body["note"] and not item["published"]
    assert item["merged_commit"] is item["resolved_at"] is item["resolved_by"] is None
    assert task(c, bob, tid)["merge"]["state"] == "pending"
    assert c.post(url, headers=lead, json={"state": "merged", "merged_commit": C}).is_success
    event, = s.db.all("SELECT payload FROM events WHERE task_id=? AND kind='merge_reopened'", tid)
    audit = json.loads(event["payload"])
    assert audit["by"] and (audit["note"], audit["from"], audit["merged_commit"]) == (body["note"], "merged", D)


def test_mcp_tools(rt):
    s, c, people = setup(rt)
    bob, lead = people["bob"][1], people["lead"][1]
    tid = run(c, bob)

    async def via_mcp():
        async with mcp_runtime(s) as m:
            out, err = mcp_call(m, lead, "list_merge_requests", project=PROJECT)
            assert not err and [i["task_id"] for i in out["items"]] == [tid]
            out, err = mcp_call(m, bob, "list_merge_requests", project=PROJECT)
            assert err and "MERGE_LEAD_REQUIRED" in out["content"][0]["text"]
            out, err = mcp_call(m, lead, "resolve_merge_request", task_id=tid, state="returned")
            assert err and "NOTE_REQUIRED" in out["content"][0]["text"]
            out, err = mcp_call(m, lead, "resolve_merge_request", task_id=tid, state="merged", merged_commit=D)
            assert not err and out["item"]["state"] == "merged" and out["item"]["merged_commit"] == D
            out, err = mcp_call(m, lead, "resolve_merge_request", task_id=tid, state="merged", merged_commit=D)
            assert not err and out["changed"] is False

    asyncio.run(via_mcp())
    assert task(c, bob, tid)["merge"]["state"] == "merged"


def test_old_tasks_not_backfilled(rt):
    s, c, people = setup(rt)
    bob, lead = people["bob"][1], people["lead"][1]
    tid = run(c, bob)
    s.db.run("DELETE FROM merge_requests")
    s.db.run("DELETE FROM merge_request_tasks")
    assert queue(c, lead).json()["items"] == [] and task(c, bob, tid)["merge"] is None
