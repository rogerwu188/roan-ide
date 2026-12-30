"""An order whose executor has ended while the worker still pushes or uploads: what the server keeps and shows, the
real worker loop against it, and workers and servers that do not know the reports. Synthetic orders only."""
import asyncio
import json
import threading
from types import SimpleNamespace

from server import finishing as fin
from test_stall_watch import srv, start, worker  # noqa: F401

SHAPE = {"stage", "file", "n", "of", "done", "size", "pct", "since", "at"}


def up(done=71303168, size=282070053, **kw):
    return {"v": 1, "stage": "upload", "file": "index.html", "n": 2, "of": 2, "done": done, "size": size,
            "done_ago_s": 60, "stage_ago_s": 40, **kw}


def tell(env, tid, owner, payload):
    return env.c.post(f"/w/tasks/{tid}/events", headers=env.w,
                      json={**owner, "events": [{"kind": "finishing", "payload": payload}]})


def views(env, tid):
    """The same two fields as list, detail and event stream give them."""
    row = next(t for t in env.c.get("/v1/tasks", headers=env.alice).json()["tasks"] if t["id"] == tid)
    detail = env.c.get(f"/v1/tasks/{tid}", headers=env.alice).json()

    async def stream():
        async def gone():
            return False
        request = SimpleNamespace(is_disconnected=gone, state=SimpleNamespace(user={"via": "key"}))
        body = (await env.s.task_events(tid, request, 0, None)).body_iterator
        async for message in body:
            if message["event"] == "finishing":
                assert "id" not in message
                return json.loads(message["data"])
            if message["event"] == "end":
                return {}
    pushed = asyncio.run(asyncio.wait_for(stream(), 5)) if detail["agent_done_at"] else {}
    keys = ("finishing", "agent_done_at")
    if detail["agent_done_at"]:
        assert pushed, "SSE missed the current state"
    got = [{k: x[k] for k in keys} for x in (row, detail, *([pushed] if pushed else []))]
    assert all(g == got[0] for g in got), got
    return got[0] | {"status": detail["status"], "result": detail["result"], "streamed": bool(pushed), "row": row}


def test_same_fields_everywhere_and_the_answer_before_the_files(srv):
    tid, owner = start(srv)
    before = views(srv, tid)
    assert before["finishing"] is None and before["agent_done_at"] is None and before["result"] is None
    events = srv.s.db.one("SELECT COUNT(*) n FROM events WHERE task_id=?", tid)["n"]
    renewed = srv.s.get_task(tid)["last_output_at"]
    assert tell(srv, tid, owner, {"v": 1, "stage": "push", "done_ago_s": 3, "stage_ago_s": 2,
                                  "final_text": "答案"}).json() == {"ok": True, "accepted": 1}
    v = views(srv, tid)
    assert v["status"] == "running" and v["result"] == {"final_text": "答案"} and v["streamed"]
    assert set(v["finishing"]) == SHAPE and v["finishing"]["stage"] == "push" and v["finishing"]["pct"] is None
    assert "final_text" not in json.dumps(v["row"])
    ended = v["agent_done_at"]
    assert ended < v["finishing"]["since"] < v["finishing"]["at"]

    tell(srv, tid, owner, up())
    f = views(srv, tid)["finishing"]
    assert {k: f[k] for k in ("stage", "file", "n", "of", "done", "size", "pct")} == dict(
        stage="upload", file="index.html", n=2, of=2, done=71303168, size=282070053, pct=25)
    srv.advance(60)
    tell(srv, tid, owner, up())                         # the same numbers again: no progress
    assert views(srv, tid)["finishing"] == f
    tell(srv, tid, owner, up(done=282070053))
    g = views(srv, tid)["finishing"]
    assert g["pct"] == 100 and g["since"] == f["since"] and g["at"] > f["at"]

    assert srv.s.db.one("SELECT COUNT(*) n FROM events WHERE task_id=?", tid)["n"] == events      # never an event
    assert srv.s.db.one("SELECT COUNT(*) n FROM task_finishing")["n"] == 1
    assert srv.s.get_task(tid)["last_output_at"] == renewed

    done = srv.c.post(f"/w/tasks/{tid}/complete", headers=srv.w,
                      json={**owner, "status": "succeeded", "result": {"final_text": "答案", "exit_code": 0}})
    assert done.is_success
    v = views(srv, tid)
    assert v["status"] == "succeeded" and v["finishing"] is None and v["agent_done_at"] == ended
    assert v["result"]["exit_code"] == 0
    assert srv.s.db.one("SELECT final_text FROM task_finishing WHERE task_id=?", tid)["final_text"] is None


def test_overview_cells_show_only_visible_orders(srv):
    tid, owner = start(srv)
    tell(srv, tid, owner, up(final_text="private answer"))

    def cell(allowed):
        machines, _ = srv.s.slot_machines(allowed)
        return next(c["task"] for m in machines for g in m["groups"] for c in g["cells"] if c["state"] == "busy")

    visible = cell(None)
    assert visible["finishing"]["pct"] == 25 and visible["agent_done_at"]
    assert "private answer" not in json.dumps(visible)
    hidden = cell([])
    assert hidden["other"] and "finishing" not in hidden and tid not in json.dumps(hidden)


def test_short_task_finishing_before_first_update_and_legacy_completion(srv):
    for extra in ({}, {"agent_done_ago_s": 2}):
        tid, owner = start(srv)
        srv.advance(3)
        done = srv.c.post(f"/w/tasks/{tid}/complete", headers=srv.w,
                          json={**owner, **extra, "status": "succeeded", "result": {"final_text": "ok"}})
        assert done.is_success
        v = views(srv, tid)
        assert v["status"] == "succeeded" and v["finishing"] is None and bool(v["agent_done_at"]) == bool(extra)


def test_wrong_reports_are_dropped_whole(srv):
    tid, owner = start(srv)
    for bad in ["text", {}, up(done=-1), up(n=0), up(n=3), up(size="9"), up(file=None), up(stage="other"), up(done=True),
                up(final_text=5), {k: v for k, v in up().items() if k != "done_ago_s"}]:
        assert tell(srv, tid, owner, bad).is_success
        assert not srv.s.db.one("SELECT 1 FROM task_finishing WHERE task_id=?", tid)
    v = views(srv, tid)
    assert v["finishing"] is None and v["agent_done_at"] is None


def test_only_this_round(srv):
    tid, owner = start(srv)
    assert tell(srv, tid, {**owner, "leased_at": "2020-01-01T00:00:00.000000Z"}, up()).status_code == 409
    assert tell(srv, tid, {"worker_id": owner["worker_id"]}, up()).is_success      # no proof of the round
    assert views(srv, tid)["agent_done_at"] is None
    tell(srv, tid, owner, up(final_text="old"))
    srv.s.db.run("UPDATE tasks SET attempt=attempt+1 WHERE id=?", tid)             # another round has it now
    v = views(srv, tid)
    assert v["finishing"] is None and v["agent_done_at"] is None and v["result"] is None
    srv.s.reap_stalls()
    assert srv.s.db.one("SELECT final_text FROM task_finishing")["final_text"] is None


def test_no_stuck_warning_once_the_executor_has_ended(srv):
    tid, owner = start(srv)
    job = {"idle_timeout_s": 600}
    srv.s.db.run("UPDATE tasks SET idle_timeout_s=? WHERE id=?", job["idle_timeout_s"], tid)
    srv.c.post(f"/w/tasks/{tid}/events", headers=srv.w,
               json={**owner, "events": [{"kind": "stderr", "payload": {"text": "x"}}]})

    def stuck():
        srv.c.post(f"/w/tasks/{tid}/events", headers=srv.w, json={**owner, "events": [
            {"kind": "stall_signals", "payload": {"v": 2, "self_queries": 9}}]})
    srv.advance(1900)
    stuck()
    srv.s.reap_stalls()
    detail = srv.c.get(f"/v1/tasks/{tid}", headers=srv.alice).json()
    assert detail["stall"]["suspected"] and "无进展" in detail["stall"]["limit_warning"]   # the rule itself is as before
    tell(srv, tid, owner, up())
    stuck()
    row = views(srv, tid)["row"]
    assert row["stall_suspected"] is False              # before the next sweep too
    srv.s.reap_stalls()
    detail = srv.c.get(f"/v1/tasks/{tid}", headers=srv.alice).json()
    assert not detail["stall"]["suspected"] and detail["stall"]["limit_warning"] == ""
    assert srv.s.db.one("SELECT state FROM stall_watch")["state"] == "cleared"


# ---------------------------------------------------------------- the real worker loop

def run(w, tid, **task):
    return w.run_task(dict(id=tid, adapter="claude_code", prompt="p", timeout_s=0, attachments=[], **task))


def test_worker_answer_is_readable_while_files_go_up(srv, worker, monkeypatch):
    from worker import attachments as att
    from worker import finishing
    monkeypatch.setattr(finishing, "REPORT_S", 0.1)
    monkeypatch.setattr(finishing, "LOOK_S", 0.02)
    w, _ = worker
    r = srv.c.post("/v1/tasks", headers=srv.alice, json={"prompt": "job", "adapter": "claude_code"})
    tid = r.json()["id"]
    job = srv.c.post("/w/lease?wait=0", headers=srv.w, json={"worker_id": srv.wid}).json()["task"]
    assert job["finishing"] == 1
    owner = {k: job[k] for k in ("attempt", "leased_at")}
    for k, v in (("FAKE_TID", tid), ("FAKE_N", "0"), ("FAKE_SLEEP", "0")):
        monkeypatch.setenv(k, v)
    let_go, seen = threading.Event(), []
    monkeypatch.setattr(att, "_put", lambda url, data, mime: (next(iter(data)), let_go.wait(20), "e")[-1])

    async def post(path, body):
        if path.endswith("/attachments"):
            return SimpleNamespace(status_code=201, json=lambda: {"id": "a1", "name": body["name"], "upload": {"url": "x"}})
        if path.endswith("/a1/complete"):
            return SimpleNamespace(status_code=200, json=dict)
        return srv.c.post(path, headers=srv.w, json=body)
    w.worker_id, w.post = srv.wid, post

    async def main():
        task = asyncio.create_task(run(w, tid, finishing=1, executor_lease=job.get("executor_lease"), **owner))
        try:
            for _ in range(200):
                await asyncio.sleep(0.05)
                d = srv.c.get(f"/v1/tasks/{tid}", headers=srv.alice).json()
                if (d["finishing"] or {}).get("stage") == "upload":
                    seen.append(d)
                    break
        finally:
            let_go.set()
        await asyncio.wait_for(task, 20)
    asyncio.run(main())
    d = seen[0]
    assert d["status"] == "running" and d["result"]["final_text"] == "done" and d["agent_done_at"]
    assert d["finishing"]["file"] == "report.md" and (d["finishing"]["n"], d["finishing"]["of"]) == (1, 1)
    d = srv.c.get(f"/v1/tasks/{tid}", headers=srv.alice).json()
    assert d["status"] == "succeeded" and d["finishing"] is None and d["agent_done_at"]
    kinds = {e["kind"] for e in srv.s.db.all("SELECT kind FROM events WHERE task_id=?", tid)}
    assert "finishing" not in kinds


def test_worker_says_nothing_to_an_older_server(worker, monkeypatch):
    from test_stall_watch import run_worker
    w, posts = worker
    done, events = run_worker(w, posts, monkeypatch, "t_61", 0, 0)
    assert done["status"] == "succeeded" and not [e for e in events if e["kind"] == fin.EVENT]
