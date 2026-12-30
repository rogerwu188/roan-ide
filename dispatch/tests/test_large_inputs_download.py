"""Large input files on the worker: renewal while they arrive, resume, retry, disk check, one copy per machine.
Loopback only (tests/slow_store.py). Files are zero bytes, so they cost no memory."""
import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from slow_store import SlowStore, Zeros, zeros_sha  # noqa: E402
from worker import attachments as att, input_cache  # noqa: E402

MB = 1 << 20


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(att, "RETRY_DELAYS", (0,))
    monkeypatch.setattr(input_cache, "LARGE_BYTES", 2 * MB)
    monkeypatch.setattr(att, "RESERVE", 0)
    s = SlowStore()
    yield s
    s.close()


def put(store, size=4 * MB, key="k", name="box060.bin", aid="a_1"):
    store.objects[key] = Zeros(size)
    return dict(id=aid, name=name, size=size, sha256=zeros_sha(size), url=store.url(key))


def fetch(files, workdir, root=None, refresh=None):
    f = att.Fetch(files, root, refresh)
    workdir.mkdir(parents=True, exist_ok=True)
    att.track(f)
    try:
        return att.download_inputs(files, workdir), f
    finally:
        att.track(None)


def test_goes_on_where_the_connection_broke(store, tmp_path):
    file = put(store, 20 * MB)
    store.cuts = [6 * MB, 5 * MB]
    got, f = fetch([file], tmp_path)
    assert [at for _, at in store.gets] == [0, 6 * MB, 11 * MB]
    assert store.sent == file["size"]                 # not one byte twice
    assert f.done == f.total == file["size"] and f.progress() == "20 / 20 MB"
    assert (tmp_path / got[0]["path"]).stat().st_size == file["size"]


def test_storage_without_range_starts_over_and_stays_correct(store, tmp_path):
    file = put(store, 8 * MB)
    store.ranges, store.cuts = False, [6 * MB]
    _, f = fetch([file], tmp_path)
    assert f.done == file["size"] and len(store.gets) == 2


def test_retries_are_limited_and_wait_longer_each_time(store, tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(att, "RETRY_DELAYS", (1, 2, 4, 8, 15, 30))
    monkeypatch.setattr(att, "_pause", lambda name, s: waits.append(s))
    store.fail = [503] * 50
    with pytest.raises(att.AttachmentError) as e:
        fetch([put(store)], tmp_path)
    assert e.value.code == "ATTACHMENT_DOWNLOAD" and waits == [1, 2, 4, 8, 15, 30]
    assert not list((tmp_path / "attachments").iterdir())


def test_many_breaks_are_fine_while_data_keeps_coming(store, tmp_path, monkeypatch):
    monkeypatch.setattr(att, "RETRY_PROGRESS", MB)
    file = put(store, 21 * MB)
    store.cuts = [2 * MB] * 10                         # more than RETRIES, each with real progress
    fetch([file], tmp_path)
    assert [at for _, at in store.gets] == list(range(0, file["size"], 2 * MB))
    assert store.sent == file["size"]


def test_expired_link_is_renewed_and_continued(store, tmp_path):
    file, asked = put(store, 8 * MB), []
    store.cuts = [6 * MB]

    def refresh(aid):
        asked.append((aid, store.sent))
        return store.url("k")

    class Expiring(list):                              # the link expires after the first connection broke
        def __bool__(self):
            return len(store.gets) == 1 and not asked

        def pop(self, _):
            return 403

    store.fail = Expiring()
    fetch([file], tmp_path, refresh=refresh)
    assert asked == [("a_1", 6 * MB)]
    assert [at for _, at in store.gets] == [0, 6 * MB] and store.sent == file["size"]


def test_missing_file_is_not_retried(store, tmp_path):
    file = put(store)
    store.objects.clear()
    with pytest.raises(att.AttachmentError) as e:
        fetch([file], tmp_path)
    assert "404" in str(e.value) and not e.value.transient


def test_wrong_content_is_refused(store, tmp_path):
    file = put(store) | {"sha256": "0" * 64}
    with pytest.raises(att.AttachmentError) as e:
        fetch([file], tmp_path / "t", root=tmp_path)
    assert e.value.code == "ATTACHMENT_SHA256"
    assert not [p for p in (tmp_path / input_cache.DIR).iterdir() if not p.name.startswith(".lock")]


def test_disk_too_small_is_said_before_the_download(store, tmp_path, monkeypatch):
    monkeypatch.setattr(att, "_free", lambda d: 15 * MB)
    with pytest.raises(att.AttachmentError) as e:
        fetch([put(store, 20 * MB)], tmp_path / "t", root=tmp_path)
    assert e.value.code == "ATTACHMENT_DISK_FULL"
    assert "20 MB" in str(e.value) and "15 MB" in str(e.value)
    assert store.gets == []


def test_room_for_one_copy_only_goes_without_the_shared_one(store, tmp_path, monkeypatch):
    monkeypatch.setattr(att, "_free", lambda d: 30 * MB)
    _, f = fetch([put(store, 20 * MB)], tmp_path / "t", root=tmp_path)
    assert f.done == f.total and not (tmp_path / input_cache.DIR / zeros_sha(20 * MB)).exists()


def test_second_task_uses_the_local_copy_and_cannot_change_it(store, tmp_path):
    file = put(store)
    got, _ = fetch([file], tmp_path / "one", root=tmp_path)
    mine = tmp_path / "one" / got[0]["path"]
    kept = tmp_path / input_cache.DIR / file["sha256"]
    assert mine.stat().st_ino != kept.stat().st_ino and kept.stat().st_nlink == 1
    with mine.open("r+b") as f:
        f.write(b"changed by the task")
    got, f = fetch([file], tmp_path / "two", root=tmp_path)
    assert len(store.gets) == 1 and f.reused == file["size"]
    assert hashlib.sha256((tmp_path / "two" / got[0]["path"]).read_bytes()).hexdigest() == file["sha256"]


def test_damaged_shared_copy_is_downloaded_anew(store, tmp_path):
    file = put(store)
    fetch([file], tmp_path / "one", root=tmp_path)
    kept = tmp_path / input_cache.DIR / file["sha256"]
    kept.chmod(0o600)
    with kept.open("r+b") as f:
        f.write(b"damaged")
    got, f = fetch([file], tmp_path / "two", root=tmp_path)
    assert len(store.gets) == 2 and f.done == f.total
    assert hashlib.sha256((tmp_path / "two" / got[0]["path"]).read_bytes()).hexdigest() == file["sha256"]


def test_two_tasks_at_once_download_once(store, tmp_path):
    file, errors = put(store), []
    store.rate = file["size"]  # still one second, so the two requests overlap

    def one(name):
        try:
            fetch([file], tmp_path / name, root=tmp_path)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=one, args=(n,)) for n in "ab"]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert not errors and len(store.gets) == 1


def test_a_later_task_continues_an_unfinished_download(store, tmp_path, monkeypatch):
    monkeypatch.setattr(att, "RETRIES", 0)
    file = put(store, 8 * MB)
    store.cuts = [6 * MB]
    with pytest.raises(att.AttachmentError):
        fetch([file], tmp_path / "one", root=tmp_path)
    got, _ = fetch([file], tmp_path / "two", root=tmp_path)
    assert [at for _, at in store.gets] == [0, 6 * MB]
    assert hashlib.sha256((tmp_path / "two" / got[0]["path"]).read_bytes()).hexdigest() == file["sha256"]


def test_small_files_stay_out_of_the_shared_directory(store, tmp_path):
    fetch([put(store, MB)], tmp_path / "t", root=tmp_path)
    assert not (tmp_path / input_cache.DIR).exists()


def test_prune_removes_old_and_leaves_the_one_in_use(store, tmp_path):
    # Locks are shared by hash prefix. The two files must be independently lockable.
    a, b = put(store, 3 * MB, "a"), put(store, 5 * MB, "b")
    assert a["sha256"][:2] != b["sha256"][:2]
    fetch([a, b | {"name": "b.bin"}], tmp_path / "t", root=tmp_path)
    d = tmp_path / input_cache.DIR
    for f in (a, b):
        os.utime(d / f["sha256"], (1, 1))
    with input_cache.lock(d, a["sha256"], lambda: None):
        assert input_cache.prune(tmp_path, tight=0) == 1
    assert (d / a["sha256"]).exists() and not (d / b["sha256"]).exists()


# ---- a real server and a real worker, with a lease much shorter than the download

def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith("AGENT_RUNTIME_")]:
        monkeypatch.delenv(k)
    (tmp_path / "work").mkdir()            # a missing work root falls back to the shared default one
    store, p = SlowStore(), port()
    base, creds = f"http://127.0.0.1:{p}", tmp_path / "s3.env"
    creds.write_text("- AccessKey: a\n- SecretKey: b\n")
    keys = dict(AGENT_RUNTIME_API_KEY="k" * 32, AGENT_RUNTIME_WORKER_TOKEN="w" * 32)
    env = {**os.environ, **keys, "HOME": str(tmp_path), "AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none"),
           "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_DB": str(tmp_path / "d.db"),
           "AGENT_RUNTIME_LEASE_SECONDS": "4", "AGENT_RUNTIME_S3_ENDPOINT": store.endpoint,
           "AGENT_RUNTIME_S3_CREDS": str(creds), "AGENT_RUNTIME_PROJECT": "testproj"}
    log = (tmp_path / "server.log").open("w")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--port", str(p)], cwd=ROOT, env=env,
                              stdout=log, stderr=subprocess.STDOUT)
    for k, v in dict(HOME=str(tmp_path), AGENT_RUNTIME_ENV_FILE=str(tmp_path / "none"), AGENT_RUNTIME_SERVER_URL=base,
                     AGENT_RUNTIME_WORK_ROOT=str(tmp_path / "work"), AGENT_RUNTIME_WORKER_TOKEN="w" * 32).items():
        monkeypatch.setenv(k, v)
    api = httpx.Client(base_url=base, headers={"Authorization": "Bearer " + "k" * 32}, timeout=60, trust_env=False)
    wk = httpx.Client(base_url=base, headers={"Authorization": "Bearer " + "w" * 32}, timeout=60, trust_env=False)
    try:
        for _ in range(300):
            try:
                if api.get("/healthz").is_success:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        yield store, api, wk
    finally:
        store.rate = 0
        server.terminate()
        try:
            server.wait(20)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        log.close()
        store.close()


def upload(api, size, name="box060.bin"):
    a = api.post("/v1/attachments", json=dict(name=name, size=size, sha256=zeros_sha(size))).raise_for_status().json()
    parts, part = [], 32 * MB
    for n in range(1, a["upload"]["parts"] + 1):
        url = api.post(f"/v1/attachments/{a['id']}/parts", json=dict(numbers=[n])).json()["urls"][str(n)]
        r = httpx.put(url, content=bytes(min(part, size - (n - 1) * part)), trust_env=False, timeout=60)
        parts.append(dict(n=n, etag=r.headers["etag"]))
    api.post(f"/v1/attachments/{a['id']}/complete", json=dict(parts=parts)).raise_for_status()
    return a["id"]


@pytest.fixture
def worker(live, monkeypatch):
    from worker import main as W
    monkeypatch.setattr(W, "RENEW_SECONDS", 1)
    monkeypatch.setattr(W, "PREP_PROGRESS_S", 1)
    monkeypatch.setattr(att, "RESERVE", 0)
    seen = []

    class StandIn:
        def __init__(self, emit):
            self.native_ids, self.proc = set(), None

        async def submit(self, prompt, cwd, resume=None):
            seen.extend((p.name, p.stat().st_size) for p in (Path(cwd) / "attachments").iterdir())

        async def result(self):
            return dict(ok=True, final_text="done", exit_code=0)

        async def cancel(self):
            pass

    monkeypatch.setitem(W.ADAPTERS, "standin", StandIn)
    _, api, wk = live
    wk.post("/w/register", json=dict(name="e2e", host="h", adapters=["standin"],
                                     features=["attachments", "prep"])).raise_for_status()

    def run(tid, during=None):
        views, stop = [], threading.Event()

        def watch():
            with httpx.Client(base_url=api.base_url, headers=api.headers, timeout=30, trust_env=False) as c:
                while not stop.wait(0.3):
                    v = c.get(f"/v1/tasks/{tid}").json()
                    views.append((v["status"], v.get("stage"), v["attempt"]))
                    if during:
                        during(c, v)

        async def go():
            w = W.Worker()
            w.worker_id, w.adapters = "h:e2e", ["standin"]
            end = time.monotonic() + 60
            task = None
            while not task and time.monotonic() < end:
                _, task = await w.poll_lease()
            assert task and task["id"] == tid
            await asyncio.wait_for(w.run_task(task), 90)
            await w.http.aclose()

        t = threading.Thread(target=watch)
        t.start()
        try:
            asyncio.run(go())
        finally:
            stop.set()
            t.join()
        return views, api.get(f"/v1/tasks/{tid}").json()

    return run, seen


def test_lease_is_renewed_during_a_slow_download(live, worker, monkeypatch):
    from worker import prep
    monkeypatch.setattr(prep, "PREP_TIMEOUT_S", 6)         # shorter than the download: it must not count
    store, api, _ = live
    run, seen = worker
    size = 90 * MB
    aid = upload(api, size)
    tid = api.post("/v1/tasks", json=dict(prompt="use", adapter="standin", attachments=[aid])).json()["id"]
    store.rate, store.cuts = 7 * MB, [30 * MB]              # about 13 s, three lease periods, broken once
    views, t = run(tid)
    assert t["status"] == "succeeded" and not t.get("stops"), (t["error_code"], t["error_msg"])
    assert {a for *_, a in views} <= {0, 1} and seen == [("box060.bin", size)]
    stages = {s for _, s, _ in views if s and "附件 " in s}
    assert len(stages) >= 4 and all("/ 90 MB" in s for s in stages), stages
    assert t["stage"] is None
    assert [at for _, at in store.gets] == [0, 30 * MB]
    events = api.get(f"/v1/tasks/{tid}/events/recent?limit=100").json()["events"]
    kinds = [e["kind"] for e in events]
    assert "requeued" not in kinds and kinds.count("leased") == 1, json.dumps(kinds)


def test_cancel_during_the_download_ends_it(live, worker):
    store, api, _ = live
    run, seen = worker
    aid = upload(api, 90 * MB)
    tid = api.post("/v1/tasks", json=dict(prompt="use", adapter="standin", attachments=[aid])).json()["id"]
    store.rate = 2 * MB                                    # 45 s if nobody stopped it
    asked = []

    def during(c, v):
        if v.get("stage") and not asked:
            asked.append(c.post(f"/v1/tasks/{tid}/cancel").status_code)

    since = time.monotonic()
    _, t = run(tid, during)
    assert asked == [200] and t["status"] in ("cancelled", "canceled") and time.monotonic() - since < 30
    assert not seen


def test_new_links_only_for_the_lease_holder(live):
    store, api, wk = live
    aid = upload(api, 70 * MB)
    for host in ("one", "two"):
        wk.post("/w/register", json=dict(name="x", host=host, adapters=["codex"], features=["attachments"]))
    tid = api.post("/v1/tasks", json=dict(prompt="use", adapter="codex", attachments=[aid])).json()["id"]
    task = wk.post("/w/lease?wait=0", json=dict(worker_id="one:x")).json()["task"]
    me = dict(worker_id="one:x", attempt=task["attempt"], leased_at=task["leased_at"], ids=[aid, "a_" + "0" * 16])
    path = f"/w/tasks/{tid}/input-urls"
    assert list(wk.post(path, json=me).json()["urls"]) == [aid]
    assert wk.post(path, json=me | {"worker_id": "two:x"}).status_code in (403, 409)
    assert wk.post(path, json=me | {"leased_at": "2020-01-01T00:00:00.000Z"}).status_code == 409
