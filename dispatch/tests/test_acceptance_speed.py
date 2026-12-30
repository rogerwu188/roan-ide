from server import app as s
from test_lease_admission import client, lease, register, submit, WORKER  # noqa: F401


def test_time_to_first_message_is_not_activity_or_last_output(client):
    wid = register(client)
    tid = submit(client)
    task = lease(client, wid)
    url = f"/w/tasks/{tid}/"
    def events(*items):
        client.post(url+"events", headers=WORKER, json={"worker_id":wid,"events":items}).raise_for_status()
    def measure():
        return client.get("/v1/tasks/"+tid).json()["lease_timing"]
    events({"kind":"started","payload":{}},
           {"kind":"prep_timing","payload":{"launched":True,"total_ms":4500,"steps_ms":{"启动执行器":400,"检出":4100}}},
           {"kind":"stdout","payload":{"type":"item.completed","item":{"type":"command_execution","command":"ls"}}})
    row = measure()
    assert row["accepted_at"] == task["leased_at"] and row["prepare_s"] == 4.1 and row["launch_s"] == .4
    assert row["launched_at"] and row["first_reply_s"] is None
    events({"kind":"stdout","payload":{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}})
    first = measure()
    assert first["first_reply_s"] >= 0
    events({"kind":"stdout","payload":{"text":"later"}})
    client.post(url+"complete", headers=WORKER, json={"worker_id":wid,"status":"succeeded"}).raise_for_status()
    assert measure()["replied_at"] == first["replied_at"]
    assert measure()["finish_s"] >= 0 and measure()["total_s"] >= measure()["accept_s"]


def test_history_scoped_day_and_week_nearest_rank(client, monkeypatch):
    from datetime import datetime, timedelta, timezone
    noon = datetime(2026,12,24,12,tzinfo=timezone.utc)
    monkeypatch.setattr(s, "now", lambda offset=0: (noon + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    s.op_project_create(s.ProjectIn(name="other"))
    for i, wait in enumerate([.3, 3, 4, 9, 23, 60]):
        start = -3600 if i < 4 else -86400 * (6 if i == 4 else 7)
        tid = submit(client)
        s.db.run("UPDATE tasks SET status='succeeded',created_at=?, started_at=?,leased_at=? WHERE id=?",
                 s.now(start), s.now(start+wait), s.now(start+wait+1), tid)
    s.db.run("UPDATE tasks SET started_at=? WHERE id=?", s.now(-2), submit(client, project="other"))
    submit(client)
    speed = client.get("/v1/stats?project=default").json()["lease_speed"]
    today, week = speed["today"], speed["week"]
    assert (today["count"], today["median_s"], today["p90_s"], today["max_s"], today["over_3s"]) == (4,3.5,9,9,2)
    assert (week["count"], week["median_s"], week["max_s"], week["over_3s"]) == (5,4,23,3)
    assert [r["seconds"] for r in week["slow"]] == [23,9,4]
    assert all(r["reason"] for r in week["slow"])
    assert s.lease_speed.report(s, [])["today"]["median_s"] is None


def test_old_wait_and_reply_are_recovered_without_exposing_receipt_text(client):
    from json import dumps
    tid = submit(client)
    s.db.run("UPDATE tasks SET created_at=?,status='succeeded',started_at=?,finished_at=? WHERE id=?",
             s.now(-20), s.now(-12), s.now(-1), tid)
    s.receipts.insert(s.db, "synthetic", s.now(-16), tid, "slow", "waiting",
                      {"reason": "heavy_limit", "wait_reason_text": "private details"})
    s.receipts.insert(s.db, "synthetic", s.now(-11), tid, "slow", "waiting", {"reason": "preparing"})
    for at, kind, data in [(-11, "prep_timing", {"launched":True,"total_ms":1000,"steps_ms":{"启动执行器":200}}),
                           (-10,"stdout",{"type":"tool_use"}), (-8,"stdout",{"text":"hello"})]:
        s.db.run("INSERT INTO events(task_id,ts,kind,payload) VALUES(?,?,?,?)", tid, s.now(at), kind, dumps(data))
    speed = client.get("/v1/stats").json()["lease_speed"]["week"]
    assert speed["over_3s"] == 1 and speed["slow"][0]["reason"] == "高负载任务名额已满"
    line = client.get("/v1/tasks/"+tid).json()["lease_timing"]
    assert 7.9 < line["accept_s"] < 8.1 and 2.9 < line["first_reply_s"] < 3.1
