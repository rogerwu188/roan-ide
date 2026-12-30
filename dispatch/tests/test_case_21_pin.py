f"""example-change: a run task can be sent to one machine, by worker id or by machine number, from MCP, REST and ar.py.

  .venv/bin/python tests/test_case_21_pin.py

- pin_worker accepts a worker id, "{3:d}#", "{3:d}#机", "3", "{3:d}#机 W2"; unknown -> 400 UNKNOWN_WORKER naming what exists;
  not on a ticket.
- a pinned task is leased only by that worker; while that worker is full it stays queued (other idle workers
  do not get it) and is leased as soon as the worker has room; an offline pinned machine: it waits.
- an unpinned task still goes to whoever is free.
- MCP submit_task(pin_worker=...), ar.py submit --pin-worker.
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from server import app as appmod  # noqa: E402

from test_case_1_sessions import KEY, std_server  # noqa: E402, F401


def ec(j: dict) -> str:
    return (j.get("detail") if isinstance(j.get("detail"), dict) else j).get("error_code")


def mcp(c, name: str, args: dict):
    h = KEY | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": name, "arguments": args}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    text = "".join(x.get("text", "") for x in res.get("content", []))
    return bool(res.get("isError")), (text if res.get("isError") else (res.get("structuredContent") or json.loads(text)))


def test_pin(std_server):
    with TestClient(appmod.app) as c:
        def add(num, host: str, name: str = "w1", maxc: int = 1):
            code = c.post("/v1/enroll", headers=KEY, json={"num": num} if num is not None else {}).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
            H = {"Authorization": "Bearer " + tok}
            wid = c.post("/w/register", headers=H, json={"name": name, "host": host, "adapters": ["claude_code", "codex"],
                                                         "max_concurrency": maxc}).json()["worker_id"]
            return wid, H

        def lease(w):
            return c.post("/w/lease?wait=0", headers=w[1], json={"worker_id": w[0]}).json().get("task")

        def done(w, tid):
            assert c.post(f"/w/tasks/{tid}/complete", headers=w[1],
                          json={"worker_id": w[0], "status": "succeeded", "result": {"ok": True}}).status_code == 200

        def submit(status=201, **body):
            r = c.post("/v1/tasks", headers=KEY, json={"prompt": "p"} | body)
            assert r.status_code == status, (r.status_code, r.text)
            return r.json()

        w2, w3, w3b, w5 = add(2, "box-2"), add(3, "box-3"), add(None, "box-3", "w2"), add(5, "box-5")
        labels = {w["id"]: w["worker_label"] for w in c.get("/v1/workers", headers=KEY).json()["workers"]}
        assert labels[w3[0]] == f"{3:d}#机 W1" and labels[w3b[0]] == f"{3:d}#机 W2" and labels[w2[0]] == f"{2:d}#机 W1", labels

        # -- how a machine is named
        for said, want in ((w3[0], w3), (f"{3:d}#", w3), (f"{3:d}#机", w3), ("3", w3), (f" {3:d}# ", w3), ("示例工位", w3), (f"{3:d}#机 W1", w3),
                           (f"{3:d}#机 W2", w3b), (f"{3:d}# w2", w3b), ("3#W2", w3b), (f"{2:d}#", w2), (w3b[0], w3b)):
            t = submit(pin_worker=said)
            assert t["pin_worker"] == want[0] and t["pin_label"] == labels[want[0]], (said, t["pin_worker"])
            c.post(f"/v1/tasks/{t['id']}/cancel", headers=KEY)
        t = submit(worker_id=w2[0])                                   # the field /admin has always sent
        assert t["pin_worker"] == w2[0]
        c.post(f"/v1/tasks/{t['id']}/cancel", headers=KEY)
        t = submit(worker_id=w2[0], pin_worker=f"{3:d}#")                  # both: pin_worker wins
        assert t["pin_worker"] == w3[0]
        c.post(f"/v1/tasks/{t['id']}/cancel", headers=KEY)
        for bad in ("9#", f"{3:d}#机 W7", "no-such-worker", "#", "三号"):
            j = submit(status=400, pin_worker=bad)
            assert ec(j) == "UNKNOWN_WORKER", (bad, j)
        msg = (j.get("detail") or j)["error_msg"]
        assert f"{3:d}#机 W1" in msg and "list_workers" in msg, msg
        assert ec(submit(status=400, kind="inbox", target="S1", pin_worker=f"{3:d}#")) == "BAD_INBOX_TASK"
        assert submit(pin_worker="")["pin_worker"] is None and submit(pin_worker=None)["pin_worker"] is None
        for w in (w2, w3, w3b, w5):                                   # those two unpinned ones: taken and finished
            t = lease(w)
            if t:
                done(w, t["id"])
        print(f"naming: a worker id, {3:d}# / {3:d}#机 / 3 / 示例工位 -> the machine's first worker, {3:d}#机 W2 -> that worker; "
              "unknown -> 400 UNKNOWN_WORKER naming the known ones; not on a ticket; worker_id still works")

        # -- only that machine runs it; busy -> it waits for it
        first = submit(pin_worker=f"{3:d}#", title="first")
        second = submit(pin_worker=f"{3:d}#", title="second")
        for other in (w2, w3b, w5):
            assert lease(other) is None, "another worker (even the same machine's other worker) took a pinned task"
        a = lease(w3)
        assert a and a["id"] == first["id"]
        assert lease(w3) is None, "one at a time on this worker"
        for other in (w2, w3b, w5):
            assert lease(other) is None, "the pinned machine is busy: the task waits, it does not move"
        v = c.get(f"/v1/tasks/{second['id']}", headers=KEY).json()
        assert v["status"] == "queued" and v["pin_worker"] == w3[0] and v["worker_id"] is None, v["status"]
        free = submit(title="free")                                   # an unpinned task meanwhile: anyone free
        got = lease(w5)
        assert got and got["id"] == free["id"]
        done(w5, free["id"])
        done(w3, first["id"])
        b = lease(w3)
        assert b and b["id"] == second["id"], "as soon as the pinned worker has room it gets its queued task"
        done(w3, second["id"])
        # the pinned machine is offline: the task waits for it
        waiting = submit(pin_worker="5#")
        appmod.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", appmod.now(-7200), w5[0])
        for other in (w2, w3, w3b):
            assert lease(other) is None
        assert c.get(f"/v1/tasks/{waiting['id']}", headers=KEY).json()["status"] == "queued"
        c.post("/w/heartbeat", headers=w5[1], json={"worker_id": w5[0]})
        got = lease(w5)
        assert got and got["id"] == waiting["id"]
        done(w5, waiting["id"])
        print("leasing: only the pinned worker takes it; while it is full or offline the task stays queued and no "
              "other machine gets it; an unpinned task goes to whoever is free")

        # -- MCP and ar.py
        tools = c.post("/mcp", headers=KEY | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]
        st = next(t for t in tools if t["name"] == "submit_task")
        assert "pin_worker" in st["inputSchema"]["properties"] and f"{3:d}#" in st["description"], list(st["inputSchema"]["properties"])
        err, v = mcp(c, "submit_task", {"prompt": "via mcp", "pin_worker": f"{3:d}#机 W2"})
        assert not err and v["pin_worker"] == w3b[0] and v["pin_label"] == f"{3:d}#机 W2", v
        err, v2 = mcp(c, "submit_task", {"prompt": "via mcp", "pin_worker": "42#"})
        assert err and "UNKNOWN_WORKER" in str(v2), v2
        err, v3 = mcp(c, "submit_task", {"prompt": "via mcp, anyone"})
        assert not err and v3["pin_worker"] is None
        assert lease(w3b)["id"] == v["id"]
        helptext = subprocess.run([sys.executable, str(ROOT / "ar.py"), "submit", "--help"], capture_output=True, text=True).stdout
        assert "--pin-worker" in helptext, helptext[-400:]
        src = (ROOT / "ar.py").read_text()
        assert '"pin_worker": a.pin_worker' in src
        print("MCP submit_task(pin_worker=...) pins by number or id (unknown -> error), omitted -> anyone; ar.py submit --pin-worker")
    print("example-change pin test: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
