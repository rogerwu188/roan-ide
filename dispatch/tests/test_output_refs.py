"""Local TestClient, temporary SQLite, two simulated hosts and loopback SigV4 S3."""
import hashlib

import httpx
import pytest
from test_backlog15_acceptance import A, ALICE, BOB, OTHER, PROJECT, pool  # noqa: F401
from fastapi.testclient import TestClient
from fake_s3 import FakeS3
from server.attachment_relay import exchange as REAL_EXCHANGE


@pytest.fixture
def site(tmp_path, monkeypatch, request):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "absent.db"))
    from server import app as s
    fake = FakeS3("test-access", "test-secret")
    store = s.attach.S3(fake.endpoint, "example-bucket", s.attach.Creds("test-access", "test-secret"))
    monkeypatch.setattr(s, "storage", lambda: store)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "tasks.db")))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "testkey")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "testworker")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "testproj")
    primary = None
    if getattr(request, "param", None) == "mirror":
        import json
        from types import SimpleNamespace
        mid = "1" * 32
        primary = SimpleNamespace(db=s.DB(str(tmp_path / "primary.db")), storage=lambda: store,
                                  storage_conf=s.storage_conf, attach_settings=s.attach_settings)
        monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "pool-lab")
        monkeypatch.setattr(s.mirror_storage, "identity", lambda: mid)
        monkeypatch.setattr(s, "storage", s.attachment_relay.Client)
        monkeypatch.setattr(s.attachment_relay, "exchange", lambda msg:
                            s.attachment_relay.dispatch(primary, ("lab", mid), json.loads(json.dumps(msg))))
    s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", s.SHARED_GRACE_KEY, s.now())
    c = TestClient(s.app)
    def post(path, **body):
        token = "testworker" if path.startswith("/w/") else "testkey"
        return c.post(path, headers={"Authorization": "Bearer " + token}, json=body)
    try:
        for host in ("first", "second"):
            r = post("/w/register", name="sim", host=host, adapters=["codex"], features=["attachments"])
            assert r.is_success, r.text
        r = post("/v1/tasks", prompt="review", adapter="codex")
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        wid = "first:sim"
        r = post("/w/lease?wait=0", worker_id=wid)
        assert r.json()["task"], r.text
        def upload(data, output=False):
            path = f"/w/tasks/{tid}/attachments" if output else "/v1/attachments"
            fields = dict(worker_id=wid) if output else {}
            r = post(path, name="review.txt", size=len(data), sha256=hashlib.sha256(data).hexdigest(), **fields)
            assert r.status_code == 201, r.text
            a = r.json()
            assert httpx.put(a["upload"]["url"], content=data).is_success
            assert post(path + "/" + a["id"] + "/complete", **fields).is_success
            return a
        a = upload(b"review", True)
        r = post(f"/w/tasks/{tid}/complete", worker_id=wid, status="succeeded", result={"outputs": [a["name"]]})
        assert r.is_success, r.text
        ref = dict(task_id=tid, attachment_id=a["id"])
        yield s, fake, post, ref, a, upload
    finally:
        c.close()
        s.db.conn.close()
        if primary:
            primary.db.conn.close()
        fake.close()


@pytest.mark.parametrize("site", ["main", "mirror"], indirect=True)
def test_cross_host(site, tmp_path):
    from worker.attachments import download_inputs
    s, fake, post, ref, a, upload = site
    draft = upload(b"manual")
    body = dict(prompt="fix", adapter="codex", output_refs=[ref, ref], attachments=[draft["id"]], idempotency_key="fix")
    r = post("/v1/tasks", **body)
    assert r.status_code == 201, r.text
    assert post("/v1/tasks", **body).status_code == 200
    assert post("/v1/tasks", **(body | {"output_refs": []})).status_code == 409
    task = post("/w/lease?wait=0", worker_id="second:sim").json()["task"]
    assert task["id"] == draft["task_id"]
    assert a["id"] not in str(task["attachments"])
    got = download_inputs(task["attachments"], tmp_path)
    assert [g["name"] for g in got] == ["review.txt", "review-1.txt"]
    assert [(tmp_path / g["path"]).read_bytes() for g in got] == [b"manual", b"review"]
    assert fake.objects[a["key"]][0] == b"review"


@pytest.mark.parametrize("site", ["main", "mirror"], indirect=True)
def test_mcp_continue_and_multipart(site, monkeypatch):
    import asyncio
    s, fake, post, ref, a, upload = site
    monkeypatch.setattr(s.attach, "PART_SIZE", 3)
    token = s.mcp_app.CURRENT_USER.set(s.bearer_user("testkey"))
    try:
        res = asyncio.run(s.mcp_server.call_tool("submit_task", dict(
            prompt="fix", continue_from=ref["task_id"], output_refs=[ref])))
        assert not res.is_error, res
    finally:
        s.mcp_app.CURRENT_USER.reset(token)
    t = s.db.one("SELECT * FROM tasks WHERE continued_from=?", ref["task_id"])
    inputs = s.task_attachments(t["id"])
    assert len(inputs) == 1 and fake.objects[inputs[0]["key"]][0] == b"review"
    assert not fake.uploads


def test_refusal_and_rollback(site, monkeypatch):
    s, fake, post, ref, a, upload = site
    body = dict(prompt="fix", continue_from=ref["task_id"])
    def reject(code, item=ref):
        r = post("/v1/tasks", output_refs=[item], **body)
        assert r.json()["error_code"] == code, r.text
        assert a["key"] not in r.text and fake.endpoint not in r.text and "private" not in r.text
        assert s.db.one("SELECT count(*) n FROM tasks")["n"] == 1
        assert s.get_task(ref["task_id"])["session_key"] is None
        assert len(fake.objects) == 1
    reject("BAD_OUTPUT_REFS", ref | {"url": "https://private.invalid"})
    reject("OUTPUT_REF_MISSING", ref | {"attachment_id": "a_" + "0"*16})
    fake.fail_next = 1
    reject("OUTPUT_REF_STORAGE")
    fake.objects[a["key"]] = (b"tamper", "text/plain")
    reject("OUTPUT_REF_CHECKSUM")
    s.db.run("UPDATE attachments SET key='private'")
    reject("OUTPUT_REF_STORAGE")
    s.db.run("UPDATE attachments SET expires_at=?", s.now(-1))
    reject("OUTPUT_REF_EXPIRED")


def test_scope(site):
    s, fake, post, ref, a, upload = site
    calls = len(fake.log)
    for field, value in [("project", "another"), ("client_key_id", "another")]:
        s.db.run(f"UPDATE tasks SET {field}=?", value)
        r = post("/v1/tasks", prompt="fix", output_refs=[ref])
        assert r.json()["error_code"] == "OUTPUT_REF_UNAVAILABLE", r.text
        s.db.run(f"UPDATE tasks SET {field}=NULL")
    assert len(fake.log) == calls


@pytest.mark.parametrize("problem", ["missing", "expired", "checksum", "storage"])
def test_preflight(site, problem):
    s, fake, post, ref, a, upload = site
    r = post("/v1/tasks", prompt="fix", output_refs=[ref])
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    key = s.task_attachments(tid)[0]["key"]
    if problem == "missing":
        del fake.objects[key]
    elif problem == "expired":
        s.db.run("UPDATE attachments SET expires_at=? WHERE task_id=?", s.now(-1), tid)
    elif problem == "checksum":
        fake.objects[key] = (b"tamper", "text/plain")
    else:
        fake.fail_next = 1
    assert post("/w/lease?wait=0", worker_id="second:sim").json()["task"] is None
    t = s.get_task(tid)
    assert t["error_code"] == "OUTPUT_REF_" + problem.upper()
    assert not t["worker_id"] and not t["attempt"] and not t["leased_at"]


def test_concurrent_replay(site, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    s, fake, post, ref, a, upload = site
    barrier = Barrier(2)
    original = s.refs.copy

    def overlap(*args):
        barrier.wait(timeout=5)
        return original(*args)

    monkeypatch.setattr(s.refs, "copy", overlap)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: post("/v1/tasks", prompt="fix", output_refs=[ref],
                                                 idempotency_key="same"), range(2)))
    assert sorted(r.status_code for r in responses) == [200, 201]
    assert responses[0].json()["id"] == responses[1].json()["id"]
    assert len(fake.objects) == 2
    assert len(s.db.all("SELECT * FROM attachments")) == 2


def test_member_grants(pool, monkeypatch):
    from server import app as s
    fake = FakeS3("test-access", "test-secret")
    store = s.attach.S3(fake.endpoint, "example-bucket", s.attach.Creds("test-access", "test-secret"))
    monkeypatch.setattr(s, "storage", lambda: store)
    try:
        pool.register(A)
        tid = pool.submit()
        pool.take(A, tid)
        path = f"/w/tasks/{tid}/attachments"
        a = pool.request(path, worker_id=A, name="review.md", size=1, sha256=hashlib.sha256(b"x").hexdigest())
        assert httpx.put(a["upload"]["url"], content=b"x").is_success
        pool.request(path + "/" + a["id"] + "/complete", worker_id=A)
        pool.finish(tid)
        refs = [dict(task_id=tid, attachment_id=a["id"])]
        for actor, project in ((BOB, PROJECT), (ALICE, OTHER)):
            r = pool.client.post("/v1/tasks", headers=pool.identities[actor][1],
                                 json=dict(prompt="fix", project=project, output_refs=refs))
            assert r.status_code in (403, 404), r.text
        child = pool.submit(output_refs=refs)
        s.db.run("UPDATE client_keys SET revoked_at=? WHERE id=?", s.now(), pool.identities[ALICE][0])
        assert pool.poll(A) is None
        assert s.get_task(child)["error_code"] == "OUTPUT_REF_UNAVAILABLE"
    finally:
        fake.close()


def test_retry_and_expiry(site):
    s, fake, post, ref, a, upload = site
    tid = post("/v1/tasks", prompt="fix", output_refs=[ref]).json()["id"]
    task = post("/w/lease?wait=0", worker_id="second:sim").json()["task"]
    assert task["id"] == tid
    s.unlease(tid, "second:sim")
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-1), a["id"])
    assert not post("/w/lease?wait=0", worker_id="first:sim").json()["task"]
    assert s.get_task(tid)["error_code"] == "OUTPUT_REF_EXPIRED"


def test_limits_and_wrong_role(site):
    s, fake, post, ref, a, upload = site
    s.db.run("UPDATE attachments SET size=?", s.attach_settings()["max_bytes"] + 1)
    assert post("/v1/tasks", prompt="fix", output_refs=[ref]).status_code == 413
    s.db.run("UPDATE attachments SET role='input'")
    assert post("/v1/tasks", prompt="fix", output_refs=[ref]).json()["error_code"] == "OUTPUT_REF_MISSING"
    assert post("/v1/tasks", prompt="fix", output_refs=[ref]*21).status_code == 422


def test_explicit_only_and_independent_cleanup(site):
    s, fake, post, ref, a, upload = site
    original = s.db.one("SELECT * FROM attachments WHERE id=?", a["id"])
    other = post("/v1/tasks", prompt="fix review.txt", continue_from=ref["task_id"])
    assert other.status_code == 201 and not s.task_attachments(other.json()["id"])
    tid = post("/v1/tasks", prompt="fix", output_refs=[ref]).json()["id"]
    dest = s.db.one("SELECT * FROM attachments WHERE task_id=?", tid)
    assert dest["expires_at"] <= original["expires_at"]
    s.drop_attachment(dest)
    assert s.db.one("SELECT * FROM attachments WHERE id=?", a["id"]) == original
    assert list(fake.objects) == [a["key"]]


@pytest.fixture
def cut(site, monkeypatch, tmp_path):
    """cut(True): the main site has moved to the other server, so its socket is not here. cut(False): it is back."""
    s, *_ = site
    relay, together = s.attachment_relay, s.attachment_relay.exchange
    monkeypatch.setattr(relay, "SOCKET", str(tmp_path / "nobody.sock"))
    apart = []
    monkeypatch.setattr(relay, "exchange", lambda msg: REAL_EXCHANGE(msg) if apart else together(msg))

    def switch(on):
        apart[:] = [1] if on else []
        if not on:
            s.db.ref_checks.away_until = 0      # the pause between two looks is over
    return switch


@pytest.mark.parametrize("site", ["mirror"], indirect=True)
def test_order_waits_while_the_main_site_is_on_the_other_server(site, cut, monkeypatch):
    s, fake, post, ref, a, upload = site
    waiting = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    cut(True)
    behind = [post("/v1/tasks", prompt=p, adapter="codex").json()["id"] for p in ("one", "two")]
    looks, verify = [], s.refs.verify
    monkeypatch.setattr(s.refs, "verify", lambda *args: (looks.append(1), verify(*args)))
    r = post("/w/lease?wait=0", worker_id="second:sim")     # the first in line waits, the next one goes out
    assert r.status_code == 200 and r.json()["task"]["id"] == behind[0]
    s.db.run("UPDATE tasks SET status='succeeded' WHERE id=?", behind[0])
    assert post("/w/lease?wait=0", worker_id="second:sim").json()["task"]["id"] == behind[1]
    s.db.run("UPDATE tasks SET status='succeeded' WHERE id=?", behind[1])
    assert post("/w/lease?wait=0", worker_id="second:sim").json()["task"] is None
    assert len(looks) == 1                                  # not once more for every poll
    s.db.ref_checks.away_until = 0
    assert post("/w/lease?wait=0", worker_id="second:sim").json()["task"] is None and len(looks) == 2
    t = s.get_task(waiting)
    assert t["status"] == "queued" and not t["attempt"] and not t["error_code"]
    cut(False)
    task = post("/w/lease?wait=0", worker_id="second:sim").json()["task"]
    assert task["id"] == waiting and httpx.get(task["attachments"][0]["url"]).content == b"review"


@pytest.mark.parametrize("site", ["mirror"], indirect=True)
def test_links_lost_after_the_check_wait_too_and_a_bad_file_still_fails(site, cut, monkeypatch):
    s, fake, post, ref, a, upload = site
    tid = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref]).json()["id"]
    verify = s.refs.verify
    monkeypatch.setattr(s.refs, "verify", lambda *args: (verify(*args), cut(True)))
    assert post("/w/lease?wait=0", worker_id="second:sim").json()["task"] is None
    assert s.get_task(tid)["status"] == "queued"
    monkeypatch.setattr(s.refs, "verify", verify)
    cut(False)
    key = s.db.one("SELECT key FROM attachments WHERE task_id=?", tid)["key"]
    fake.objects[key] = (b"tamper", "text/plain")
    assert post("/w/lease?wait=0", worker_id="second:sim").json()["task"] is None
    assert s.get_task(tid)["error_code"] == "OUTPUT_REF_CHECKSUM"
