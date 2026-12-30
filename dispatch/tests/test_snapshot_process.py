"""Crash between edits and completion. The stations share only the HTTP service."""
import asyncio
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import uvicorn

from test_cont_quota_acceptance import WORKER, rt, submit, task
from test_work_snapshot import expire, store, ws


async def station(url, wid, root):
    from worker import main, network, work_snapshot

    class Editor:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, **kwargs):
            draft = Path(cwd) / "src" / "draft.txt"
            state = Path(cwd) / "step"
            if wid == "one:w":
                draft.parent.mkdir()
                draft.write_text("draft")
                draft.write_text("revised")
                state.write_text("1")
                await asyncio.Event().wait()  # no completion, final save or graceful shutdown
            assert prompt.startswith("【换机续做】")
            assert draft.read_text() == "revised" and state.read_text() == "1"
            draft.write_text(draft.read_text() + " and finished")
            self.answer = draft.read_text()

        async def result(self):
            return dict(ok=True, exit_code=0, final_text=self.answer)

    main.ADAPTERS.update(claude_code=Editor, codex=Editor)
    main.probes.candidates = lambda *_: []
    work_snapshot.INTERVAL = 0.2
    work_snapshot.startup.pressure = lambda _: False
    worker = main.Worker.__new__(main.Worker)
    worker.__dict__.update(work_root=root, worker_id=wid, live_adapters={}, stopping=False,
                           busy_dirs=set(), retrying={}, adapters=["claude_code", "codex"], procs=Mock(),
                           url=url, claude_fallback=None, http=network.Channels(WORKER))
    try:
        status, job = await worker.poll_lease()
        assert status == 200 and job
        await worker.run_task(job)
    finally:
        await worker.http.aclose()


def until(check, seconds=30):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timed out waiting for local service or committed snapshot"
        time.sleep(.05)


def test_crash_then_handoff(rt, store, tmp_path):
    s, client, key = rt
    tid = submit(client, key, prompt="edit a draft")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(s.app, lifespan="off", access_log=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()

        def launch(name):
            root = tmp_path / name
            root.mkdir()
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), NO_PROXY="127.0.0.1")
            return subprocess.Popen([sys.executable, __file__, url, name + ":w", str(root)],
                                    env=env, cwd=root, stdout=subprocess.DEVNULL)

        child = None
        try:
            until(lambda: server.started)
            child = launch("one")
            until(lambda: child.poll() is not None or ws.current(s.db, tid))
            assert child.poll() is None and len(store.objects) == 1
            assert s.get_task(tid)["worker_id"] == "one:w"
            child.kill()
            assert child.wait(timeout=10) < 0
            expire(s, tid)  # advance the test lease past the disconnect grace period
            s.check_expired(tid)
            assert s.get_task(tid)["status"] == "queued"
            child = launch("two")
            assert child.wait(timeout=45) == 0
            final = task(client, key, tid)
            assert final["status"] == "succeeded" and final["worker_id"] == "two:w"
            assert final["stops"][-1]["resumed"] and final["stops"][-1]["reason"] == "LEASE_EXPIRED"
            assert final["result"]["final_text"] == "revised and finished"
            assert not store.objects and not ws.current(s.db, tid)
        finally:
            if child and child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


if __name__ == "__main__":
    asyncio.run(station(sys.argv[1], sys.argv[2], Path(sys.argv[3])))
