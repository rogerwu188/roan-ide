"""Real task execution loop with synthetic adapters and a loopback store."""
import asyncio
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from test_cont_quota_acceptance import rt, submit, task, WORKER
from test_work_snapshot import claim, store, ws, FEATURE, expire
from worker import main, work_snapshot, outbox

FAULTS = {"QUOTA": dict(quota_limited=True), "PROVIDER": dict(final_text="API Error: 529 Overloaded"),
          "MODEL_LIMIT": dict(model_limited={"model": "opus"})}


@pytest.fixture
def run(rt, tmp_path, monkeypatch):
    s, c, key = rt
    monkeypatch.setattr(main.probes, "candidates", lambda *_: [])

    def execute(wid, job, reason=None):
        seen = []

        class Agent:
            def __init__(self, emit):
                self.native_ids = set()
                self.emit = emit

            async def submit(self, prompt, cwd, **kw):
                root = Path(cwd)
                assert w.beat.leases[job["id"]]["attempt"] == job["attempt"]
                path = root / "draft.txt"
                seen.append((prompt, path.read_text() if path.exists() else None))
                path.write_text(wid)
                await self.emit("stdout", dict(type="assistant", message={"content": [
                    dict(type="text", text="已完成游戏框架"),
                    dict(type="tool_use", name="Bash", input={"command": "node verify.js"}),
                    dict(type="tool_use", name="Bash", input={"command": "cat .env"})]}))
                await self.emit("stdout", dict(type="item.completed", item={"type": "command_execution",
                    "command": "python check.py", "aggregated_output": "command output never copied"}))

            async def result(self):
                if reason in FAULTS:
                    return dict(ok=False, exit_code=1, **FAULTS[reason])
                return dict(ok=True, exit_code=0, final_text="finished")

        for name in ("claude_code", "codex"):
            monkeypatch.setitem(main.ADAPTERS, name, Agent)
        w = main.Worker.__new__(main.Worker)
        w.__dict__.update(work_root=tmp_path / wid, worker_id=wid, live_adapters={}, stopping=False,
                          busy_dirs=set(), retrying={}, adapters=["claude_code", "codex"], procs=Mock(),
                          url="http://testserver", claude_fallback=None)

        w.beat = main.Beat(w)

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app), headers=WORKER) as w.http:
                await w.run_task(job)
        asyncio.run(go())
        assert len(seen) == 1 and not w.beat.leases
        return seen[0]
    return execute


@pytest.mark.parametrize("reason", FAULTS)
def test_stop_then_resume(rt, store, run, reason):
    s, c, key = rt
    tid = submit(c, key, prompt="make a game")
    original = claim(c, "one:w")
    assert run("one:w", original, reason)[1] is None
    stopped = task(c, key, tid)
    assert stopped["status"] == "queued" and stopped["stops"][-1]["reason"] == reason
    assert stopped["stops"][-1]["resumed"] is False and stopped["stops"][-1]["snapshot_at"]
    assert len(store.objects) == 1
    second = claim(c, "two:w")
    prompt, text = run("two:w", second)
    assert text == "one:w"
    assert prompt.startswith("【换机续做】") and "已完成游戏框架" in prompt and "make a game" in prompt
    assert "node verify.js" in prompt and "python check.py" in prompt
    assert "cat .env" not in prompt and "command output" not in prompt
    final = task(c, key, tid)
    assert final["status"] == "succeeded"
    assert final["stops"][-1]["resumed"] and final["stops"][-1]["snapshot_at"]
    assert not store.objects


def test_midway_block_transfers_uncommitted_files(rt, store, run, monkeypatch):
    _, c, key = rt
    monkeypatch.setitem(FAULTS, "BLOCK", dict(content_blocked={"activity": True}))
    tid = submit(c, key, prompt="edit a file")
    first = claim(c, "one:w")
    run("one:w", first, "BLOCK")
    stopped = task(c, key, tid)
    assert stopped["status"] == "queued" and stopped["stops"][-1]["snapshot_at"]
    second = claim(c, "two:w")
    assert first["adapter"] != second["adapter"]
    assert "内容政策拦截" in task(c, key, tid)["machine_change_note"]
    assert run("two:w", second)[1] == "one:w"
    assert task(c, key, tid)["status"] == "succeeded" and not store.objects


def test_corrupt_fallback(rt, store, run):
    s, c, key = rt
    tid = submit(c, key, prompt="make a game")
    run("one:w", claim(c, "one:w"), "QUOTA")
    name = next(iter(store.objects))
    data, mime = store.objects[name]
    store.objects[name] = (b"!"*len(data), mime)
    prompt, text = run("two:w", claim(c, "two:w"))
    assert text is None and not prompt.startswith("【换机续做】")
    assert task(c, key, tid)["stops"][-1]["resumed"] is False
    assert "进度包校验失败" in task(c, key, tid)["machine_change_note"]
    assert [r["type"] for r in s.receipts.history(s.db, tid)
            if "校验失败" in r.get("snapshot_note", "")] == ["started", "finished"]
    assert not store.objects


def test_periodic_then_two_moves(rt, store, run, tmp_path, monkeypatch):
    s, c, key = rt
    s.set_machine("one", {"num": 3})
    s.set_machine("two", {"num": 2})
    tid = submit(c, key, prompt="make a game")
    run("one:w", claim(c, "one:w"), "QUOTA")
    assert work_snapshot.INTERVAL == 300
    job = claim(c, "two:w")
    first = job[FEATURE]["id"]
    monkeypatch.setattr(work_snapshot, "INTERVAL", 0.03)
    monkeypatch.setattr(work_snapshot.startup, "pressure", lambda _: False)

    async def offline():
        root = tmp_path / "interrupted"
        root.mkdir()
        owner = dict(worker_id="two:w", leased_at=job["leased_at"], attempt=job["attempt"])
        w = main.Worker.__new__(main.Worker)
        w.work_root, w.url = tmp_path, "http://testserver"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app), headers=WORKER) as w.http:
            transfer = work_snapshot.Transfer(w, job, owner, root, set, print)
            assert await transfer.resume()
            transfer.start()
            try:
                await asyncio.sleep(0.1)
                assert transfer.sid == first
                (root / "draft.txt").write_text("stage two")
                for _ in range(100):
                    if transfer.sid != first:
                        break
                    await asyncio.sleep(0.03)
                assert transfer.sid != first and len(store.objects) == 1
                await asyncio.sleep(0.1)
            finally:
                await transfer.close()
    asyncio.run(offline())
    assert len([row for row in store.log if row[0] == "PUT"]) == 2
    expire(s, tid)
    s.check_expired(tid)
    assert task(c, key, tid)["stops"][-1]["reason"] == "LEASE_EXPIRED"
    third = claim(c, "one:x")
    assert run("one:x", third)[1] == "stage two"
    final = task(c, key, tid)
    assert final["status"] == "succeeded" and len(final["stops"]) == 2
    assert all(r["resumed"] and r["snapshot_at"] for r in final["stops"])
    assert final["machine_changes"] == 2
    assert final["machine_change_note"] == f"已切换机器 2 次：{3:d}# 额度已用完 → {2:d}# 离线 → {3:d}#，进度已恢复"
    assert not store.objects


def test_report_loss_does_not_lose_receipt(rt, store, run, monkeypatch):
    s, c, key = rt
    tid = submit(c, key, prompt="draft")
    run("one:w", claim(c, "one:w"), "QUOTA")
    original = work_snapshot.Transfer.call

    async def call(self, action, **kw):
        if action == "report":
            raise httpx.ReadTimeout("synthetic")
        return await original(self, action, **kw)

    monkeypatch.setattr(work_snapshot.Transfer, "call", call)
    assert run("two:w", claim(c, "two:w"))[1] == "one:w"
    assert task(c, key, tid)["stops"][-1]["resumed"] is True


def test_disconnect_recovery_keeps_snapshot_and_result(rt, store, run, tmp_path, monkeypatch):
    s, c, key = rt
    monkeypatch.setattr(main.probes, "candidates", lambda *_: [])
    tid = submit(c, key, prompt="make a game")
    run("one:w", claim(c, "one:w"), "QUOTA")
    assert len(store.objects) == 1
    job = claim(c, "two:w")
    seen = []

    class Agent:
        def __init__(self, emit):
            self.native_ids, self.emit = set(), emit

        async def submit(self, prompt, cwd, **kw):
            root = Path(cwd)
            seen.append((prompt, (root / "draft.txt").read_text() if (root / "draft.txt").exists() else None))
            (root / "draft.txt").write_text("two:w")

        async def result(self):
            return dict(ok=True, exit_code=0, final_text="finished after reconnect")

    for name in ("claude_code", "codex"):
        monkeypatch.setitem(main.ADAPTERS, name, Agent)
    w = main.Worker.__new__(main.Worker)
    w.__dict__.update(work_root=tmp_path / "two:w", worker_id="two:w", live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=["claude_code", "codex"], procs=Mock(),
                      url="http://localhost", claude_fallback=None, state_dir=tmp_path / "state")

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app), headers=WORKER,
                                     base_url="http://localhost") as http:
            w.http = http
            real = w.post

            async def drop(path, body, **kw):
                if path.endswith("/complete") and "/attachments/" not in path:
                    raise asyncio.CancelledError
                return await real(path, body, **kw)

            w.post = drop
            with pytest.raises(asyncio.CancelledError):
                await w.run_task(job)
            assert outbox.pending(w)  # the result was written before the link dropped
            assert len(store.objects) == 1  # the restored snapshot is still held
            w.post = real
            await outbox.replay(w)
            assert not outbox.pending(w)

    asyncio.run(go())
    assert seen[0][0].startswith("【换机续做】") and seen[0][1] == "one:w"
    final = task(c, key, tid)
    assert final["status"] == "succeeded" and final["result"]["final_text"] == "finished after reconnect"
    assert final["stops"][-1]["resumed"] is True and not store.objects



def test_without_snapshot_and_same_host(rt):
    s, c, key = rt
    tid = submit(c, key, prompt="draft")
    claim(c, "one:w")
    expire(s, tid)
    s.check_expired(tid)
    stopped = task(c, key, tid)["stops"][-1]
    assert stopped["snapshot_at"] is None and stopped["resumed"] is False
    view = dict(kind="run", stops=[stopped], worker_id="one:x")
    ws.annotate(view)
    assert "machine_change_note" not in view
    second = claim(c, "two:w")
    assert second[FEATURE] == {}
    assert "进度未恢复" in task(c, key, tid)["machine_change_note"]


def test_renew_during_transfer_and_record_oversize(rt, store, tmp_path, monkeypatch):
    import threading

    s, c, key = rt
    tid = submit(c, key, prompt="large project")
    job = claim(c, "one:w")
    root = tmp_path / "large"
    root.mkdir()
    (root / "draft.txt").write_text("keep")
    (root / "build").mkdir()
    (root / "build/app.js").write_text("can regenerate")
    with (root / "movie").open("wb") as f:
        f.truncate(work_snapshot.MAX_BYTES + 1)

    async def check():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        released = threading.Event()
        put = work_snapshot.upload

        def slow_upload(*args):
            loop.call_soon_threadsafe(entered.set)
            assert released.wait(timeout=5)
            put(*args)

        monkeypatch.setattr(work_snapshot, "upload", slow_upload)
        owner = dict(worker_id="one:w", leased_at=job["leased_at"], attempt=job["attempt"])
        w = main.Worker.__new__(main.Worker)
        w.work_root, w.url, w.worker_id = tmp_path, "http://testserver", "one:w"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app), headers=WORKER) as w.http:
            transfer = work_snapshot.Transfer(w, job, owner, root, set, print)
            saving = asyncio.create_task(transfer.save())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert await w.renew_once(tid, owner) == 200
                assert not saving.done()
            finally:
                released.set()
                await saving
            assert transfer.sid
            assert s.get_task(tid)["last_heartbeat_at"]
            await transfer.save()
            assert len([r for r in store.log if r[0] == "PUT"]) == 1
    asyncio.run(check())
    expire(s, tid)
    s.check_expired(tid)
    assert task(c, key, tid)["stops"][-1]["snapshot_dropped"] == ["build/app.js", "movie"]


def test_busy_station_and_slow_upload_do_not_hold_completion(tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace

    root = tmp_path / "draft"
    root.mkdir()
    (root / "a").write_text("work in progress")
    job = dict(id="t", progress_proof="p" * 64, executor_lease=1, **{FEATURE: {}})
    monkeypatch.setattr(work_snapshot, "INTERVAL", .01)

    async def go():
        event_thread = threading.get_ident()
        busy, entered, cancelled = [], asyncio.Event(), asyncio.Event()

        def pressure(worker):
            assert threading.get_ident() != event_thread
            busy.append(True)
            return len(busy) <= 4

        async def blocked(*args):
            assert len(busy) == 5
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def prepare(action, **kwargs):
            assert action == "prepare"
            return {"url": "unused"}

        monkeypatch.setattr(work_snapshot.startup, "pressure", pressure)
        w = SimpleNamespace(work_root=tmp_path, http=SimpleNamespace(upload=blocked))
        transfer = work_snapshot.Transfer(w, job, {}, root, set, print)
        transfer.call = prepare
        transfer.start()
        try:
            await asyncio.wait_for(entered.wait(), 3)
        finally:
            await asyncio.wait_for(transfer.close(), 1)
        assert cancelled.is_set() and transfer.sid is None

    asyncio.run(go())


def test_failed_handoff_holds_local_work_through_isolated_cleanup(rt, store, run, tmp_path, monkeypatch):
    from test_cleanup_isolated import child_env, fake_worker, reply
    from worker import cleaner, clean_policy

    _, client, key = rt
    tid = submit(client, key, prompt="keep this draft")
    job = claim(client, "one:w")
    monkeypatch.setattr(work_snapshot, "upload", Mock(side_effect=OSError("offline")))
    run("one:w", job, "QUOTA")
    assert task(client, key, tid)["status"] == "queued"
    root = (tmp_path / "one:w").resolve()
    draft, = root.rglob("draft.txt")
    assert clean_policy.snapshot_pending(root, draft.parent)

    async def post(path, body=None, **kwargs):
        if path == "/w/tasks/cleanup":
            return reply({"eligible": body["ids"], "confirmed": {}, "held": {}})
        if path == "/w/tasks/status":
            return reply({"tasks": {}, "unknown": body["ids"]})
        return reply({})

    child_env(monkeypatch, tmp_path)
    w = fake_worker(root, post)
    asyncio.run(cleaner.run_round(w, quick=True))
    assert draft.read_text() == "one:w"
