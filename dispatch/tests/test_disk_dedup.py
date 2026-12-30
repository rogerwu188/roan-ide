"""one unhandled disk ticket per machine and recipient (2026-12-18: 26 of the last 50 tickets
were disk-monitor tickets, every one queued and in identical pairs)."""
import asyncio
import json

import pytest

from server import app as server


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-dd")
    db = server.DB(str(tmp_path / "dd.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','local','["codex"]','["prep"]','online',8,?)""", server.now())
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    db.ensure_inbox("default", "Operations")
    yield db.one("SELECT * FROM workers WHERE id='w'")
    db.conn.close()


def submit(**kw):
    return server.create_task(server.TaskIn(**({"prompt": "test"} | kw)))[0]


def beat(mb):
    return asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id="w", machine={"disk_free_mb": mb})))


def cleaned(mb, at=1):
    server.note_cleanup("local", dict(at=at, removed=0, freed_bytes=0, free_bytes=mb * 2**20),
                        {"disk_free_mb": mb})


def notices(status=None):
    rows = server.db.all("SELECT * FROM tasks WHERE created_by='disk-monitor' ORDER BY created_at, rowid")
    return [t for t in rows if status is None or t["status"] == status]


def realert():
    server.db.run("UPDATE machine_cleanup SET alerted_at=?", server.now(-1801))


def receipt(t):
    return json.loads(t["result"])["receipt"]


def test_pair_root_cause(runtime):
    # Coordinator submits most tasks: it used to get the same 磁盘空间不足 as Operations, word for word (same project, same text)
    for name in ("Coordinator", f"Coordinator@{1:d}#", "foo"):
        submit(submitter=name)
        assert server.try_lease(runtime)
    beat(12)
    assert [t["target"] for t in notices()] == ["foo"]
    cleaned(12)
    got = sorted(t["target"] for t in notices())
    assert got == ["Operations", "foo"]
    # called again (a second heartbeat of the same machine, the 30-minute re-alert): still one ticket each
    realert()
    server.disk_transition("local", 12)
    beat(12)
    assert sorted(t["target"] for t in notices()) == ["Operations", "foo"]
    tickets = server.disk_notice("local", 12, {("default", "Operations"), ("default", "foo")},
                                 goal={"free_bytes": 12 * 2**20})
    assert sorted(tickets) == sorted(t["id"] for t in notices())


def test_repeat_low_updates_body(runtime):
    beat(12)
    cleaned(12)
    first, = notices()
    assert "12 MiB" in first["prompt"]
    realert()
    beat(500)
    cleaned(500, at=2)
    again, = notices("queued")
    assert again["id"] == first["id"] and len(notices()) == 1
    assert "500 MiB" in again["prompt"] and "12 MiB" not in again["prompt"] and "UTC" in again["prompt"]


def test_recover_closes_open_alert(runtime):
    beat(12)
    cleaned(12)
    alert, = notices()
    beat(11264)
    closed, = notices()                         # no 已恢复 ticket: the open 告急 is closed
    assert closed["id"] == alert["id"] and closed["status"] == "succeeded" and receipt(closed) == "已恢复"
    # low again within 30 minutes (no 告急 went out) and back: nothing to say 已恢复 to
    beat(12)
    beat(11264)
    assert len(notices()) == 1
    # Acknowledged Operations alerts remain with their owner. Recovery creates no new Operations work.
    realert()
    beat(12)
    cleaned(12, at=2)
    alert = notices("queued")[0]
    server.op_ack(alert["id"])
    beat(11264)
    assert not notices("queued")
    assert server.get_task(alert["id"])["status"] == "running"
    realert()
    beat(12)
    assert not notices("queued")
    cleaned(12, at=3)
    still, = notices("queued")
    assert still["id"] != alert["id"] and still["title"].startswith("磁盘空间不足")


def test_backlog_merge(runtime):
    def ticket(title, target):
        return submit(kind="inbox", target=target, created_by="disk-monitor", title=title, prompt=title)["id"]
    server.db.ensure_inbox("default", "Coordinator")
    ids = {}
    for i in range(3):
        for target in ("Operations", "Coordinator"):
            ids.setdefault(("worker", target), []).append(ticket("磁盘空间不足 · worker · Example Project", target))
            ids.setdefault(("worker3", target), []).append(ticket("磁盘空间不足 · worker3 · Example Project", target))
        ids.setdefault(("mba", "Operations"), []).append(ticket("磁盘已恢复 · laptop.example.org · Example Project", "Operations"))
    done = ticket("磁盘空间不足 · worker · Example Project", "Operations")
    server.op_done(done, "看过了")
    other = submit(kind="inbox", target="Operations", title="磁盘空间不足 · worker · Example Project", prompt="by hand")["id"]
    assert server.merge_disk_backlog() == 10   # 5 (machine, recipient) groups of 3: the newest stays
    queued = {t["id"] for t in notices("queued")}
    assert queued == {rows[-1] for rows in ids.values()}
    for rows in ids.values():
        for tid in rows[:-1]:
            t = server.get_task(tid)
            assert t["status"] == "succeeded" and receipt(t) == "合并"
    assert receipt(server.get_task(done)) == "看过了"
    assert server.get_task(other)["status"] == "queued"
    assert server.merge_disk_backlog() == 0
