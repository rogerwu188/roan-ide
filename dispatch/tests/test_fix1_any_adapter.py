"""an earlier change part 1: a task without adapter means any (in-process, throwaway DB).

  .venv/bin/python tests/test_fix1_any_adapter.py
Tokens never printed.
"""
import os
import sys
import tempfile
from pathlib import Path

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
os.environ["AGENT_RUNTIME_DB"] = str(Path(tempfile.mkdtemp(prefix="ar-fix1-")) / "test.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402
from sources_util import previous_order  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def add_worker(c, name: str, adapters: list) -> tuple[str, str]:
    code = c.post("/v1/enroll", headers=KEY).json()["code"]
    tok = c.post("/w/enroll", json={"code": code, "name": name, "host": "h"}).json()["worker_token"]
    r = c.post("/w/register", headers=bearer(tok),
               json={"name": name, "host": "h", "adapters": adapters, "max_concurrency": 5})
    assert r.status_code == 200, r.text
    return r.json()["worker_id"], tok


def lease(c, w) -> dict | None:
    r = c.post("/w/lease?wait=0", headers=bearer(w[1]), json={"worker_id": w[0]})
    assert r.status_code == 200, r.text
    return r.json()["task"]


def submit(c, **body) -> dict:
    r = c.post("/v1/tasks", headers=KEY, json={"prompt": "p"} | body)
    assert r.status_code in (200, 201), r.text
    return r.json()


def task(c, tid: str) -> dict:
    return c.get(f"/v1/tasks/{tid}", headers=KEY).json()


def listed(c, tid: str) -> dict:
    return next(t for t in c.get("/v1/tasks", headers=KEY).json()["tasks"] if t["id"] == tid)


def complete(c, w, tid: str, native: str | None = None) -> None:
    r = c.post(f"/w/tasks/{tid}/complete", headers=bearer(w[1]),
               json={"worker_id": w[0], "status": "succeeded", "result": {"final_text": "ok"},
                     "native_session_id": native})
    assert r.status_code == 200, r.text


def main() -> None:
    with TestClient(appmod.app) as c:
        # no worker online at all: any-task and claude_code task queue without error, both 无可用执行器
        t_any0 = submit(c)
        assert t_any0["status"] == "queued" and t_any0["adapter"] is None
        assert listed(c, t_any0["id"])["no_executor"] is True
        print("no worker: task without adapter stored adapter=NULL, queued, no_executor=true (no error)")

        codex = add_worker(c, "codexonly", ["codex"])
        assert listed(c, t_any0["id"])["no_executor"] is False
        got = lease(c, codex)
        assert got and got["id"] == t_any0["id"] and got["adapter"] == "codex", got
        assert task(c, t_any0["id"])["adapter"] == "codex"
        complete(c, codex, t_any0["id"])
        print("codex-only worker leases the any-task: lease adapter=codex, tasks.adapter written back = codex")

        named = submit(c, adapter="claude_code")
        got = lease(c, codex)
        assert (got["id"], got["adapter"]) == (named["id"], "codex")
        complete(c, codex, named["id"])
        with previous_order(appmod):
            previous = submit(c, adapter="claude_code")
            assert lease(c, codex) is None and listed(c, previous["id"])["no_executor"]
            assert c.post(f"/v1/tasks/{previous['id']}/cancel", headers=KEY).is_success
        t_cc = submit(c, adapter="claude_code", source="admin")
        assert lease(c, codex) is None
        assert task(c, t_cc["id"])["status"] == "queued"
        assert listed(c, t_cc["id"])["no_executor"] is True
        print("adapter=claude_code task: codex-only worker gets nothing; stays queued, no_executor=true")

        empty = add_worker(c, "noadapters", [])
        t_any1 = submit(c)
        assert lease(c, empty) is None, "a worker with no adapter must not take an any-task"
        both = add_worker(c, "both", ["codex", "claude_code"])
        assert listed(c, t_cc["id"])["no_executor"] is False
        got = lease(c, both)  # oldest first: the claude_code task
        assert got["id"] == t_cc["id"] and got["adapter"] == "claude_code"
        got = lease(c, both)
        assert got["id"] == t_any1["id"] and got["adapter"] == "claude_code", got  # claude_code preferred
        print("worker with no adapters takes nothing; worker with codex+claude_code: any-task -> claude_code")

        # requeue (revoke) of an any-task: the chosen adapter is cleared, any worker may take it again
        r = c.post(f"/v1/workers/{both[0]}/revoke", headers=KEY)
        assert r.status_code == 200
        t = task(c, t_any1["id"])
        assert t["status"] == "queued" and t["adapter"] is None, t
        t = task(c, t_cc["id"])
        assert t["status"] == "queued" and t["adapter"] == "claude_code", t  # explicit adapter is kept
        got = lease(c, codex)
        assert got["id"] == t_any1["id"] and got["adapter"] == "codex"
        complete(c, codex, t_any1["id"])
        print("requeue: any-task forgets its adapter (codex worker takes it next); explicit claude_code kept")

        # session: step 1 (any) runs on worker A with claude_code; step 2 sticks to A and claude_code
        a = add_worker(c, "a", ["claude_code", "codex"])
        s1 = submit(c, session_key="sess-1")
        got = lease(c, a)
        if got["id"] == t_cc["id"]:  # the old claude_code task may come first: finish it
            complete(c, a, t_cc["id"])
            got = lease(c, a)
        assert got["id"] == s1["id"] and got["adapter"] == "claude_code"
        complete(c, a, s1["id"], native="native-xyz")
        s2 = c.post(f"/v1/tasks/{s1['id']}/messages", headers=KEY, json={"prompt": "step 2"}).json()
        s3 = submit(c, session_key="sess-1")  # same session, submitted directly without adapter
        assert lease(c, codex) is None, "session steps must not move to another worker"
        got = lease(c, a)
        assert got["id"] == s2["id"] and got["adapter"] == "claude_code" and got["native_session_id"] == "native-xyz"
        complete(c, a, s2["id"], native="native-xyz")
        got = lease(c, a)
        assert got["id"] == s3["id"] and got["adapter"] == "claude_code"
        complete(c, a, s3["id"], native="native-xyz")
        print("session: step 1 any -> claude_code on h:a; steps 2 (messages) and 3 (session_key) keep h:a + claude_code + native id")

        # session that ran on codex: a later any-step needs codex on that worker
        s4 = submit(c, session_key="sess-2", adapter="codex")
        got = lease(c, codex)
        assert got["id"] == s4["id"]
        complete(c, codex, s4["id"], native="native-codex")
        s5 = submit(c, session_key="sess-2")
        assert lease(c, a) is None
        got = lease(c, codex)
        assert got["id"] == s5["id"] and got["adapter"] == "codex"
        complete(c, codex, s5["id"])
        print("session on codex: next any-step only on the codex worker, adapter codex")

        page = c.get("/admin").text
        assert "无可用执行器" in page and "no_executor" in page
        print("/admin: 无可用执行器 tag present")
    print("example-change any-adapter test: ok")


if __name__ == "__main__":
    main()
