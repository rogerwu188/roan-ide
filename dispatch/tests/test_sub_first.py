"""SUB-FIRST: compare subscription priority between worker polls and across executors under both orders.

  .venv/bin/python tests/test_sub_first.py
"""
import os
import sys
import tempfile
from pathlib import Path

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
ROOT = Path(__file__).resolve().parent.parent
os.environ["AGENT_RUNTIME_DB"] = str(Path(tempfile.mkdtemp(prefix="ar-sub-")) / "t.db")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402
from sources_util import previous_order  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}


def main() -> None:
    with TestClient(appmod.app) as c:
        def add(name, host, adapters):
            r = c.post("/v1/enroll", headers=KEY, json={})
            tok = c.post("/w/enroll", json={"code": r.json()["code"], "name": name, "host": host}).json()["worker_token"]
            r = c.post("/w/register", headers={"Authorization": "Bearer " + tok},
                       json={"name": name, "host": host, "adapters": adapters, "max_concurrency": 2})
            return r.json()["worker_id"], tok

        def account(host, adapter, kind):
            appmod.db.run("INSERT OR IGNORE INTO adapter_usage(host, adapter) VALUES(?,?)", host, adapter)
            appmod.db.run("UPDATE adapter_usage SET account_auto=? WHERE host=? AND adapter=?", kind, host, adapter)

        def lease(w):
            return c.post("/w/lease?wait=0", headers={"Authorization": "Bearer " + w[1]},
                          json={"worker_id": w[0]}).json()["task"]

        def submit(**kw):
            return c.post("/v1/tasks", headers=KEY, json={"prompt": "x"} | kw).json()["id"]

        def check(w, tid, adapter):
            got = lease(w)
            assert got and (got["id"], got["adapter"]) == (tid, adapter), got
            r = c.post(f"/w/tasks/{tid}/complete", headers={"Authorization": "Bearer " + w[1]},
                       json={"worker_id": w[0], "status": "succeeded"})
            assert r.is_success, r.text

        paid = add("paid", "m0", ["codex"])
        sub = add("sub", "m3", ["codex"])
        both = add("both", "m5", ["claude_code", "codex"])
        account("m0", "codex", "relay")
        account("m3", "codex", "subscription")
        account("m5", "claude_code", "api")
        account("m5", "codex", "subscription")

        def exercise(first):
            appmod.polling[sub[0]] = 1
            tid = submit(adapter="codex")
            assert lease(paid) is None
            check(sub, tid, "codex")
            check(paid, submit(worker_id=paid[0]), "codex")
            appmod.polling.pop(sub[0])
            tid = submit()
            if first:
                assert lease(paid) is None
                check(sub, tid, "codex")
            else:
                check(paid, tid, "codex")
            check(both, submit(prefer="subscription", task_type="coding"), "codex")
            check(both, submit(task_type="coding"), "codex" if first else "claude_code")

        exercise(True)
        with previous_order(appmod):
            exercise(False)
    print("SUB-FIRST test: ok")


if __name__ == "__main__":
    main()
