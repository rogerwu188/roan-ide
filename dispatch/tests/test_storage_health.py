"""The attachment storage goes away and comes back: what the console, the administrators, a mirror site, an upload and
a waiting order are told. Local fakes only."""
import hashlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server import app as s
from server import attach, attachment_relay as relay, storage_health as sh
from worker import attachments as att

KEY = {"Authorization": "Bearer health-admin"}


class Storage:
    """mode: a status, or "hang" (accepts, never answers), "cut" (closes without an answer)"""

    def __init__(self):
        outer = self
        self.mode, self.seen, self.free = 403, [], threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append((self.path, dict(self.headers)))
                if outer.mode in ("hang", "cut"):
                    if outer.mode == "hang":
                        outer.free.wait(20)
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                self.send_response(outer.mode)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.free.set()
        self.http.shutdown()
        self.http.server_close()


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def time(self):
        return self.t

    monotonic = time


@pytest.fixture
def lab(tmp_path, monkeypatch, server_db_bytes):
    (tmp_path / "a.db").write_bytes(server_db_bytes)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    fake = Storage()
    creds = tmp_path / "s3.env"
    creds.write_text("AccessKey: AKHEALTH\nSecretKey: sEcReT-health\n")
    for k, v in {"AGENT_RUNTIME_DB": str(tmp_path / "a.db"), "AGENT_RUNTIME_S3_ENDPOINT": fake.url,
                 "AGENT_RUNTIME_S3_CREDS": str(creds), "AGENT_RUNTIME_PROJECT": "testproj",
                 "AGENT_RUNTIME_API_KEY": "health-admin", "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(s, "_storage", None)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "a.db")))
    for i in ("admin1", "admin2"):
        s.db.run("INSERT INTO members(project,instance_id,email,role,created_at) VALUES(?,?,?,'admin',?)",
                 s.project(), i, i + "@example.invalid", s.now())
    clock = Clock()
    monkeypatch.setattr(sh, "time", clock)
    fake.clock, fake.path = clock, tmp_path / "a.db"
    yield fake
    fake.close()
    s.db.conn.close()


def look(lab, seconds=30):
    lab.clock.t += seconds
    sh.observe(s)
    return sh.down(s)


def told():
    return [r["title"] for r in s.db.all("SELECT title FROM tasks WHERE created_by=? ORDER BY rowid", sh.SENDER)]


def new(name="a.txt", data=b"abc"):
    return TestClient(s.app).post("/v1/attachments", headers=KEY, json=dict(
        name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest()))


@pytest.mark.parametrize("mode", [503, "cut"])
def test_outage_is_shown_after_three_minutes_and_told_once(lab, mode):
    assert not look(lab) and not told()
    lab.mode = mode
    assert [look(lab) for _ in range(6)] == [False] * 6 and not told()      # not yet 3 minutes
    assert look(lab) and told() == ["附件存储连接异常"] * 2                  # one for each administrator
    s.db.conn.close()                                                       # the server restarts in the middle
    s.db = s.DB(str(lab.path))
    assert sh.down(s) and all(look(lab) for _ in range(20)) and len(told()) == 2
    c = TestClient(s.app)
    first = c.get("/v1/projects", headers=KEY)
    assert first.json()["storage_down"] is True
    lab.mode = 200
    assert look(lab)                                                        # one good answer is not yet a recovery
    assert not look(lab) and told()[2:] == ["附件存储已恢复"] * 2
    assert not any(look(lab) for _ in range(5)) and len(told()) == 4
    again = c.get("/v1/projects", headers=KEY | {"If-None-Match": first.headers["etag"]})
    assert again.status_code == 200 and "storage_down" not in again.json()
    # a plain request, and nothing about the storage in what people read
    assert {p for p, _ in lab.seen} == {"/"} and not any("authorization" in map(str.lower, h) for _, h in lab.seen)
    texts = json.dumps([dict(r) for r in s.db.all("SELECT title,prompt FROM tasks")], ensure_ascii=False)
    assert "127.0.0.1" not in texts and "AKHEALTH" not in texts and "sEcReT" not in texts


def test_no_answer_counts_as_gone(lab, monkeypatch):
    monkeypatch.setattr(sh, "PATIENCE", 0.3)
    lab.mode = "hang"
    look(lab)
    assert sh.of(s).bad


def test_short_break_says_nothing(lab):
    for _ in range(3):
        lab.mode = 503
        assert not any(look(lab) for _ in range(5))
        lab.mode = 200
        assert not look(lab) and not look(lab)
    assert not told()


def test_upload_is_refused_at_once_with_the_reason(lab):
    assert new().status_code == 201
    lab.mode = 503
    look(lab)
    r = new()
    assert r.status_code == 503
    assert {k: r.json().get(k) for k in ("error_code", "error_msg")} == {"error_code": "STORAGE_UNREACHABLE", "error_msg": "附件存储连接异常，请稍后重试"}
    n = len(lab.seen)
    assert new().status_code == 503 and len(lab.seen) == n      # asked again only after 10 seconds
    lab.mode = 200
    lab.clock.t += 11
    assert new().status_code == 201


@pytest.mark.parametrize("status,code", [(None, "STORAGE_UNREACHABLE"), (503, "STORAGE_UNREACHABLE"), (403, "STORAGE_REJECTED")])
def test_storage_call_names_the_reason(lab, status, code):
    def call():
        e = attach.StorageError("STORAGE_REJECTED" if status else "STORAGE_UNREACHABLE", "storage PUT failed")
        e.status = status
        raise e

    with pytest.raises(s.HTTPException) as e:
        s.s3call(call)
    assert e.value.status_code == 502 and e.value.detail["error_code"] == code
    assert (e.value.detail["error_msg"] == sh.TEXT) == (code == "STORAGE_UNREACHABLE")


def test_mirror_on_the_same_storage_follows_the_main_site(lab, monkeypatch, server_db_bytes):
    for _ in range(8):
        lab.mode = 503
        look(lab)
    reply = relay.dispatch(s, ("labdemo", "1" * 32), {"op": "health"})
    assert reply == {"down": True, "failing": True}
    # the mirror: its storage is the main site's
    main, seen = s.db, len(lab.seen)
    mirror = lab.path.with_name("mirror.db")
    mirror.write_bytes(server_db_bytes)
    monkeypatch.setattr(s, "db", s.DB(str(mirror)))
    s.db.run("INSERT INTO members(project,instance_id,email,role,created_at) VALUES(?,'boss','b@example.invalid','admin',?)",
             s.project(), s.now())
    monkeypatch.setattr(s, "storage", relay.Client)
    monkeypatch.setattr(relay, "exchange", lambda msg: reply)
    assert look(lab) and not told() and len(lab.seen) == seen
    with pytest.raises(s.HTTPException) as e:
        sh.refuse(s)
    assert e.value.detail["error_msg"] == sh.TEXT
    reply = {"down": False, "failing": False}
    assert not look(lab) and not told()

    def old(msg):
        raise attach.StorageError("STORAGE_NOT_READY")
    monkeypatch.setattr(relay, "exchange", old)                  # a main site that does not know the question
    assert not look(lab)
    s.db.conn.close()
    s.db = main


def test_mirror_with_its_own_storage_is_not_affected(lab, monkeypatch):
    own = Storage()
    try:
        monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "pool-other")
        client = attach.S3(own.url, "b", attach.Creds("a", "b"))
        monkeypatch.setattr(s, "storage", lambda: client)
        lab.mode = 503
        assert not any(look(lab) for _ in range(10)) and own.seen and not lab.seen
        own.mode = 503
        assert [look(lab) for _ in range(8)][-1] and not told()
    finally:
        own.close()


def order(status="ready", **row):
    tid, aid = "t_" + "1" * 16, "a_" + "2" * 16
    s.db.run("""INSERT INTO tasks(id,title,prompt,priority,status,attempt,max_attempts,created_by,created_at,kind,project)
                VALUES(?,'x','x',5,'queued',0,1,'u',?,'run','default')""", tid, s.now())
    s.db.run("INSERT INTO meta(key,value) VALUES(?,?)", "wb-sel:" + tid, json.dumps([aid]))
    s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,created_at,ready_at,
                expires_at) VALUES(?,?,'input','a.txt',3,'text/plain',?,?,?,'u',?,?,?)""",
             aid, tid, "0" * 64, s.attachment_key(tid, aid, "a.txt"), status, s.now(), s.now(), row.get("until") or s.now(9999))
    return tid


@pytest.mark.parametrize("status,until,code", [("deleted", None, "ATTACHMENT_MISSING"),
                                               ("uploading", None, "ATTACHMENT_NOT_READY"),
                                               ("ready", "2020-01-01T00:00:00.000000Z", "ATTACHMENT_EXPIRED")])
def test_order_without_its_files_fails_with_the_reason(lab, status, until, code):
    tid = order(status, until=until)
    sh.release_held(s)
    lab.clock.t += 290
    sh.release_held(s)
    assert s.get_task(tid)["status"] == "queued"
    lab.clock.t += 20
    sh.release_held(s)
    t = s.get_task(tid)
    assert t["status"] == "failed" and t["error_code"] == code and "请重新上传附件" in t["error_msg"]


def test_order_whose_files_cannot_be_signed_fails_and_a_good_one_stays(lab, monkeypatch):
    tid = order()
    for _ in range(3):
        sh.release_held(s)
        lab.clock.t += 400
    assert s.get_task(tid)["status"] == "queued"                 # its files are there: it only waits for a machine

    def gone(msg):
        raise attach.StorageError("STORAGE_NOT_READY")
    monkeypatch.setattr(s, "storage", relay.Client)
    monkeypatch.setattr(relay, "exchange", gone)
    sh.release_held(s)
    assert s.get_task(tid)["status"] == "queued"
    lab.clock.t += 301
    sh.release_held(s)
    assert s.get_task(tid)["error_code"] == "STORAGE_UNREACHABLE"


def test_worker_gives_up_on_an_input_in_minutes(monkeypatch, tmp_path):
    now, tries = [0.0], []
    monkeypatch.setattr(att.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(att, "_pause", lambda name, seconds: now.__setitem__(0, now[0] + seconds))

    def timeout(*args, **kwargs):
        tries.append(1)
        now[0] += 60
        raise att.httpx.ConnectTimeout("no answer")
    monkeypatch.setattr(att.httpx, "stream", timeout)
    with pytest.raises(att.AttachmentError) as e:
        att._download(dict(url="http://127.0.0.1:9/x", size=3, sha256="0" * 64), "a.txt", Path(tmp_path / "p"), 60)
    assert e.value.code == "ATTACHMENT_DOWNLOAD" and str(e.value) == "a.txt: 附件存储连接异常，请稍后重试"
    assert now[0] <= 260 and len(tries) >= 3


def test_order_waits_for_a_main_site_on_the_other_server(lab, monkeypatch, tmp_path):
    tid = order()
    monkeypatch.setattr(s, "storage", relay.Client)
    monkeypatch.setattr(relay, "SOCKET", str(tmp_path / "nobody.sock"))
    for _ in range(20):                                          # apart for more than an hour
        sh.release_held(s)
        lab.clock.t += 301
    assert s.get_task(tid)["status"] == "queued"

    def broken(msg):                                             # back, but its storage is not
        if msg["op"] == "health":
            return {"down": True, "failing": True}
        raise attach.StorageError("STORAGE_NOT_READY")
    monkeypatch.setattr(relay, "exchange", broken)
    sh.release_held(s)
    lab.clock.t += 290
    sh.release_held(s)
    assert s.get_task(tid)["status"] == "queued"                 # five minutes from its return
    lab.clock.t += 20
    sh.release_held(s)
    assert s.get_task(tid)["error_code"] == "STORAGE_UNREACHABLE"
