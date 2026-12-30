"""Orders that refer to large outputs: answered first, copied and checked after (server/input_prep.py)."""
import threading
import time

import pytest

from test_output_refs import cut, site  # noqa: F401

DATA = b"review"


@pytest.fixture
def prep(site, monkeypatch):
    """Every referenced file counts as large and is copied in 3-byte parts; pauses are recorded, not waited for."""
    s, *_ = site
    from server import input_prep as p
    monkeypatch.setattr(p, "LARGE_BYTES", 1)
    monkeypatch.setattr(s.attach, "PART_SIZE", 3)
    p.waits = []
    monkeypatch.setattr(p, "pause", p.waits.append)
    yield p
    wait(lambda: not s.db.input_jobs.active)


def wait(done, seconds=20):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


class Gate:
    """Holds the background copy until opened."""

    def __init__(self, p, monkeypatch):
        self.entered, self.opened, self.copies = threading.Event(), threading.Event(), 0
        original = p.copy

        def copy(*args):
            self.copies += 1
            self.entered.set()
            assert self.opened.wait(20)
            return original(*args)

        monkeypatch.setattr(p, "copy", copy)


def take(post, worker="second:sim"):
    return post("/w/lease?wait=0", worker_id=worker).json()["task"]


def view(s, tid):
    from fastapi.testclient import TestClient
    r = TestClient(s.app).get(f"/v1/tasks/{tid}", headers={"Authorization": "Bearer testkey"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("site", ["main", "mirror"], indirect=True)
def test_answered_before_the_copy_and_taken_right_after(site, prep, monkeypatch):
    s, fake, post, ref, a, _ = site
    gate = Gate(prep, monkeypatch)
    body = dict(prompt="fix", adapter="codex", output_refs=[ref], idempotency_key="one")
    r = post("/v1/tasks", **body)
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    assert gate.entered.wait(10) and len(fake.objects) == 1
    again = post("/v1/tasks", **body)                       # the caller saw a 524 and asks again
    assert again.status_code == 200 and again.json()["id"] == tid
    assert take(post) is None and s.get_task(tid)["status"] == "queued"
    v = view(s, tid)
    assert v["queue_reason"] == "attachments_preparing" and v["queue_reason_text"].startswith("附件准备中 0 / ")
    assert v["input_prep"]["state"] == "preparing" and v["input_prep"]["total_bytes"] == len(DATA)
    gate.opened.set()
    wait(lambda: prep.prepared(s, tid))
    task = take(post)
    assert task["id"] == tid and [f["size"] for f in task["attachments"]] == [len(DATA)]
    assert gate.copies == 1 and not fake.uploads
    assert fake.objects[s.task_attachments(tid)[0]["key"]][0] == DATA
    assert s.db.one("SELECT count(*) n FROM tasks")["n"] == 2


def test_waiting_poll_gets_it_at_once(site, prep, monkeypatch):
    s, _, post, ref, *_ = site
    gate = Gate(prep, monkeypatch)
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    got = []
    t = threading.Thread(target=lambda: got.append(post("/w/lease?wait=15", worker_id="second:sim").json()["task"]))
    t.start()
    time.sleep(0.5)
    assert not got
    gate.opened.set()
    t.join(10)
    assert got and got[0]["id"] == tid


def test_other_orders_go_out_meanwhile(site, prep, monkeypatch):
    _, _, post, ref, *_ = site
    gate = Gate(prep, monkeypatch)
    post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref])
    small = post("/v1/tasks", prompt="no files", adapter="codex").json()["id"]
    assert take(post)["id"] == small
    gate.opened.set()


def test_small_references_keep_the_direct_way(site, monkeypatch):
    s, _, post, ref, *_ = site
    from server import input_prep as p
    monkeypatch.setattr(p, "start", lambda *a: pytest.fail("in the background"))
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    assert not s.db.one("SELECT 1 FROM input_prep") and take(post)["id"] == tid


def test_brief_storage_trouble_is_retried(site, prep):
    s, fake, post, ref, *_ = site
    fake.fail_next = 2
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    wait(lambda: prep.prepared(s, tid))
    assert prep.waits and take(post)["id"] == tid


def test_failure_says_why_and_the_same_order_can_be_retried(site, prep):
    s, fake, post, ref, a, _ = site
    good = fake.objects[a["key"]]
    fake.objects[a["key"]] = (b"tamper", "text/plain")
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref], idempotency_key="k").json()["id"]
    wait(lambda: s.get_task(tid)["status"] == "failed")
    v = view(s, tid)
    assert v["error_code"] == "OUTPUT_REF_CHECKSUM" and v["error_msg"].startswith("附件准备失败：文件校验失败")
    assert v["input_prep"]["can_retry"] and not fake.uploads and len(fake.objects) == 1
    wait(lambda: not s.db.input_jobs.active)
    fake.objects[a["key"]] = good
    r = post(f"/v1/tasks/{tid}/retry-attachments")
    assert r.status_code == 200 and r.json()["id"] == tid, r.text
    wait(lambda: prep.prepared(s, tid))
    assert take(post)["id"] == tid
    assert post(f"/v1/tasks/{tid}/retry-attachments").status_code == 409


def test_storage_down_gives_up_after_the_limit(site, prep):
    s, fake, post, ref, *_ = site
    fake.fail_next = 10_000
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    wait(lambda: s.get_task(tid)["status"] == "failed")
    assert s.get_task(tid)["error_code"] == "OUTPUT_REF_STORAGE"
    assert prep.row(s, tid)["attempts"] == prep.ATTEMPTS
    assert [w for w in prep.waits if w in prep.DELAYS] == list(prep.DELAYS)
    fake.fail_next = 0


@pytest.mark.parametrize("site", ["mirror"], indirect=True)
def test_main_site_on_the_other_server_uses_up_no_attempt(site, prep, cut, monkeypatch):
    s, _, post, ref, *_ = site
    gate, rounds = Gate(prep, monkeypatch), []
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    assert gate.entered.wait(10)

    def pause(seconds):
        if seconds == prep.AWAY_S:
            rounds.append(view(s, tid))
            if len(rounds) == 2 * prep.ATTEMPTS:
                cut(False)

    monkeypatch.setattr(prep, "pause", pause)
    cut(True)
    gate.opened.set()
    wait(lambda: prep.prepared(s, tid))
    assert len(rounds) == 2 * prep.ATTEMPTS and prep.row(s, tid)["attempts"] == 0
    assert all(v["status"] == "queued" and "暂时连不上主站，恢复后自动继续" in v["queue_reason_text"] for v in rounds)
    assert take(post)["id"] == tid


def test_restart_goes_on(site, prep, monkeypatch):
    s, fake, post, ref, *_ = site
    start = prep.start
    monkeypatch.setattr(prep, "start", lambda *a: None)     # the server stopped right after answering
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    assert take(post) is None
    monkeypatch.setattr(prep, "start", start)
    prep.resume(s)
    wait(lambda: prep.prepared(s, tid))
    assert take(post)["id"] == tid


def test_cancelled_order_leaves_nothing(site, prep, monkeypatch):
    s, fake, post, ref, *_ = site
    gate = Gate(prep, monkeypatch)
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    assert gate.entered.wait(10)
    assert post(f"/v1/tasks/{tid}/cancel").is_success
    gate.opened.set()
    wait(lambda: not s.db.input_jobs.active)
    prep.resume(s)
    assert prep.row(s, tid) is None and len(fake.objects) == 1 and not fake.uploads


def test_limit_and_grants_still_refuse_at_once(site, prep):
    s, _, post, ref, *_ = site
    s.db.run("UPDATE tasks SET project='another'")
    assert post("/v1/tasks", prompt="fix", output_refs=[ref]).json()["error_code"] == "OUTPUT_REF_UNAVAILABLE"
    s.db.run("UPDATE tasks SET project=NULL")
    s.db.run("UPDATE attachments SET size=?", s.attach_settings()["max_bytes"] + 1)
    assert post("/v1/tasks", prompt="fix", output_refs=[ref]).status_code == 413
    assert s.db.one("SELECT count(*) n FROM tasks")["n"] == 1


def test_order_queued_before_the_upgrade_is_not_read_under_a_poll(site, prep, monkeypatch):
    s, _, post, ref, *_ = site
    monkeypatch.setattr(prep, "LARGE_BYTES", 1 << 40)
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    monkeypatch.setattr(prep, "LARGE_BYTES", 1)
    monkeypatch.setattr(s.refs, "verify", lambda *a: pytest.fail("read while a worker waits"))
    assert take(post) is None
    wait(lambda: prep.prepared(s, tid))
    assert take(post)["id"] == tid


def test_check_that_outlasts_its_poll_leases_to_the_next_one(site, monkeypatch):
    """The field case: the worker hung up after 40 s, and the lease went to nobody and expired."""
    s, _, post, ref, *_ = site
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    reads, verify = [], s.refs.verify

    def slow(store, rows):
        reads.append(1)
        time.sleep(0.6)
        verify(store, rows)

    monkeypatch.setattr(s.refs, "verify", slow)
    monkeypatch.setattr(s, "LEASE_REPLY_SECONDS", 0.5)
    assert take(post) is None
    t = s.get_task(tid)
    assert t["status"] == "queued" and not t["leased_at"] and not t["attempt"]
    assert take(post)["id"] == tid and len(reads) == 1      # the finished check is used, not repeated
