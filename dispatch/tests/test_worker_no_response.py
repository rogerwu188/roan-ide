"""工位程序无响应，任务仍在运行：主进程没心跳、但同机执行器还在为在跑的单上报；卡片与管理员提醒（30 分钟不重复）。"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from page_source import chinese


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "bootstrap.db"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-test")
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")))
    monkeypatch.setattr(s, "package_info", lambda: {})
    monkeypatch.setattr(s, "polling", {})
    monkeypatch.setattr(s, "LEASE_SECONDS", 90)
    origin = s.datetime(2026, 12, 24, 16, 0, 0, tzinfo=s.timezone.utc)
    tick = SimpleNamespace(t=0)
    monkeypatch.setattr(s, "now", lambda offset=0: (origin + s.timedelta(seconds=tick.t + offset)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"))
    s.db.run(f"""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                VALUES('w1','w1','{2:d}#','["codex"]','["prep"]','online',8,?)""", s.now())
    yield s, tick
    s.db.conn.close()


def active(s, wid="w1", host=f"{2:d}#", *, output=-10, renewed=-10):
    tid = s.create_task(s.TaskIn(prompt="job", max_attempts=2))[0]["id"]
    s.db.run("""UPDATE tasks SET worker_id=?, worker_host=?, status='running', leased_at=?, lease_expires_at=?,
                last_output_at=?, last_lease_renew_at=? WHERE id=?""",
             wid, host, s.now(-100), s.now(90), s.now(output), s.now(renewed), tid)
    return tid


def test_no_response_card_and_alert(runtime):
    s, tick = runtime
    tid = active(s)
    # The main process stopped heartbeating 2 minutes ago, the executor still reports 10 seconds ago.
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id='w1'", s.now(-120))
    w = s.worker_view(s.require_worker("w1"))
    assert w["status"] == "offline" and w["no_response"] is True
    s.reap_worker_no_response()
    alert, = s.db.all("SELECT * FROM tasks WHERE created_by='worker-monitor'")
    assert (alert["kind"], alert["target"]) == ("inbox", "Operations")
    assert f"{2:d}#" in alert["title"] and "工位程序无响应" in alert["title"]
    assert tid not in alert["prompt"]
    # Within 30 minutes: no second reminder.
    tick.t = 600
    s.db.run("UPDATE tasks SET last_output_at=? WHERE id=?", s.now(), tid)
    s.reap_worker_no_response()
    assert len(s.db.all("SELECT * FROM tasks WHERE created_by='worker-monitor'")) == 1
    # After 30 minutes: one more.
    tick.t = 1801
    s.db.run("UPDATE tasks SET last_output_at=? WHERE id=?", s.now(), tid)
    s.reap_worker_no_response()
    assert len(s.db.all("SELECT * FROM tasks WHERE created_by='worker-monitor'")) == 2
    # The static admin page names the state (not merely 离线).
    page = chinese((Path(s.__file__).parent / "static/admin.html").read_text(encoding="utf-8"))
    assert "工位程序无响应，任务仍在运行" in page


def test_online_or_quiet_worker_is_not_no_response(runtime):
    s, tick = runtime
    tid = active(s)
    assert s.worker_view(s.require_worker("w1"))["no_response"] is False
    s.reap_worker_no_response()
    assert not s.db.all("SELECT * FROM tasks WHERE created_by='worker-monitor'")
    # Heartbeat gone but the order stopped reporting too: the machine is simply offline, no reminder.
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id='w1'", s.now(-120))
    s.db.run("UPDATE tasks SET last_output_at=?, last_lease_renew_at=? WHERE id=?", s.now(-120), s.now(-120), tid)
    assert s.worker_view(s.require_worker("w1"))["no_response"] is False
    s.reap_worker_no_response()
    assert not s.db.all("SELECT * FROM tasks WHERE created_by='worker-monitor'")
