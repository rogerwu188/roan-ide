"""M4D: shared token grace period, revoked workers stay listed, remove (in-process, throwaway DB).

  .venv/bin/python tests/test_m4d_grace.py
The grace period is set to 3 seconds here (AGENT_RUNTIME_SHARED_TOKEN_GRACE_H). Tokens never printed.
"""
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
os.environ["AGENT_RUNTIME_DB"] = str(Path(tempfile.mkdtemp(prefix="ar-m4d-")) / "test.db")
os.environ["AGENT_RUNTIME_SHARED_TOKEN_GRACE_H"] = str(3 / 3600)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
SHARED = config.get("AGENT_RUNTIME_WORKER_TOKEN")


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def enroll(c, host: str, name: str) -> str:
    code = c.post("/v1/enroll", headers=KEY).json()["code"]
    return c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]


def register(c, tok: str, host: str, name: str) -> int:
    return c.post("/w/register", headers=bearer(tok),
                  json={"name": name, "host": host, "adapters": ["claude_code"], "max_concurrency": 1}).status_code


def hb(c, tok: str, wid: str) -> int:
    return c.post("/w/heartbeat", headers=bearer(tok), json={"worker_id": wid}).status_code


def workers(c) -> dict:
    return c.get("/v1/workers", headers=KEY).json()


def main() -> None:
    with TestClient(appmod.app) as c:
        s = workers(c)["shared_token"]
        start = s["grace_start"]
        assert not s["expired"] and s["configured"] and abs(s["grace_hours"] * 3600 - 3) < 0.01
        assert register(c, SHARED, "legacy", "w") == 200 and hb(c, SHARED, "legacy:w") == 200
        ta = enroll(c, "hostA", "a")
        assert register(c, ta, "hostA", "a") == 200
        s = workers(c)["shared_token"]
        assert s["workers"] == ["legacy:w"], s
        print(f"grace 3s from {start}: expires {s['expires_at']}; shared token works (200); "
              f"still on it: {s['workers']}")

        time.sleep(0.5)
        appmod.init_db()  # what a server restart does (reopen the DB, record the grace start if absent)
        assert workers(c)["shared_token"]["grace_start"] == start
        print("restart (init_db again): grace start unchanged (stored in meta)")
        time.sleep(max(0.0, 3.3))
        s = workers(c)["shared_token"]
        assert s["expired"] and s["workers"] == ["legacy:w"]
        assert register(c, SHARED, "legacy", "w") == 401 and hb(c, SHARED, "legacy:w") == 401
        assert register(c, SHARED, "brandnew", "x") == 401
        assert hb(c, ta, "hostA:a") == 200
        print("after 3s: shared token /w/register + /w/heartbeat -> 401 (old and new ids); "
              "own token still 200; /v1/workers shared_token.expired=true")

        # revoke keeps the row (revoked, never online), requeues its task, blocks its token
        task = c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "idempotency_key": "m4d-1"}).json()["id"]
        r = c.post("/w/lease?wait=0", headers=bearer(ta), json={"worker_id": "hostA:a"}).json()
        assert r["task"]["id"] == task
        r = c.post("/v1/workers/hostA:a/revoke", headers=KEY).json()
        assert r["tasks_requeued"] == 1, r
        t = c.get(f"/v1/tasks/{task}", headers=KEY).json()
        assert t["status"] == "queued" and t["worker_id"] is None
        ev = [e["kind"] for e in appmod.db.all("SELECT kind FROM events WHERE task_id=?", task)]
        assert ev[-1] == "requeued"
        w = {x["id"]: x for x in workers(c)["workers"]}["hostA:a"]
        assert w["status"] == "revoked" and w["token"] == "revoked"
        assert hb(c, ta, "hostA:a") == 401
        assert c.post("/w/lease?wait=0", headers=bearer(ta), json={"worker_id": "hostA:a"}).status_code == 401
        print("revoke hostA:a while it held a task: task back to queued (requeued event), row stays with "
              "status=revoked, its heartbeat/lease -> 401")

        # remove: only revoked rows; tokens stay revoked
        assert c.post("/v1/workers/legacy:w/remove", headers=KEY).status_code == 409
        assert c.post("/v1/workers/hostA:a/remove").status_code == 401
        assert c.post("/v1/workers/hostA:a/remove", headers=KEY).status_code == 200
        assert "hostA:a" not in {x["id"] for x in workers(c)["workers"]}
        assert c.post("/v1/workers/hostA:a/remove", headers=KEY).status_code == 404
        assert appmod.db.one("SELECT COUNT(*) n FROM worker_tokens WHERE worker_id='hostA:a' "
                             "AND revoked_at IS NOT NULL")["n"] == 1
        print("remove: non-revoked -> 409, no key -> 401, revoked -> 200 and gone, again -> 404; "
              "token row kept as revoked")

        html = c.get("/admin").text
        # no yellow banner; while a machine still uses the shared token the stats line says so
        for s_ in ("共用 token 仍在用", " 作废", "已吊销", "确认移除"):
            assert s_ in html, s_
        assert "sharedBanner" not in html
        print("/admin: shared token noted in the stats line only while a machine uses it, 已吊销 status, "
              "移除/确认移除 present")
    print("M4D grace/revoke test: ok")


if __name__ == "__main__":
    main()
