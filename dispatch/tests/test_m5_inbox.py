"""inbox tickets in the tasks table (kind=inbox, target=<session>), never leased by a worker.

  .venv/bin/python tests/test_m5_inbox.py

(A) in-process on a throwaway DB: migration of an old DB (rows -> kind=run, target=NULL), submit
    validation, ack/done transitions and errors, receipt stored, inbox list/summary/filter, the DB
    triggers, and every worker path (lease, offline, revoke, reaper, events/renew/complete) leaves inbox
    tickets alone.
(B) a real server process on 127.0.0.1 (throwaway DB, dummy key): 4 workers leasing concurrently in
    threads while inbox tickets keep arriving -> they only ever get run tasks; `ar.py inbox/ack/done`;
    MCP submit_task with kind/target. The real env file is not read in (B); no key is printed.
"""
import asyncio
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-m5-"))
os.environ["AGENT_RUNTIME_DB"] = str(TMP / "test.db")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


# ------------------------------------------------------------------ (A) in-process
def test_migration() -> None:
    path = TMP / "old.db"
    old = sqlite3.connect(path)
    old.executescript(appmod.SCHEMA)  # the tasks table as it was before adapter_auto / kind / target
    cols = {r[1] for r in old.execute("PRAGMA table_info(tasks)")}
    assert not {"kind", "target", "adapter_auto"} & cols, cols
    for tid, st in (("t_old1", "queued"), ("t_old2", "succeeded"), ("t_old3", "running")):
        old.execute("INSERT INTO tasks(id, title, prompt, status, created_at) VALUES(?,?,?,?,?)",
                    (tid, tid, "p", st, appmod.now()))
    old.commit()
    old.close()
    db = appmod.DB(str(path))
    rows = db.all("SELECT id, kind, target, status FROM tasks ORDER BY id")
    assert [(r["kind"], r["target"]) for r in rows] == [("run", None)] * 3, rows
    assert [r["status"] for r in rows] == ["queued", "succeeded", "running"]
    trig = {r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"tasks_inbox_never_leased", "tasks_kind_fixed"} <= trig, trig
    appmod.DB(str(path))  # opening again (next start) is a no-op
    print("migration: old DB (no kind/target columns) -> 3 old rows kind=run target=NULL, statuses kept; "
          "triggers created; second open no-op")


def part_a() -> None:
    test_migration()
    with TestClient(appmod.app) as c:
        def add(name, adapters=("claude_code", "codex")):
            code = c.post("/v1/enroll", headers=KEY).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": "h"}).json()["worker_token"]
            r = c.post("/w/register", headers=bearer(tok),
                       json={"name": name, "host": "h", "adapters": list(adapters), "max_concurrency": 10})
            return r.json()["worker_id"], tok

        def lease(w):
            return c.post("/w/lease?wait=0", headers=bearer(w[1]), json={"worker_id": w[0]}).json()["task"]

        def submit(**kw):
            return c.post("/v1/tasks", headers=KEY, json={"prompt": kw.pop("prompt", "x")} | kw)

        def get(tid):
            return c.get(f"/v1/tasks/{tid}", headers=KEY).json()

        # -- validation
        assert submit(kind="inbox").json()["error_code"] == "TARGET_REQUIRED"
        assert submit(kind="job", target="C21").json()["error_code"] == "BAD_KIND"
        assert submit(kind="inbox", target="C 21").json()["error_code"] == "BAD_TARGET"
        r = submit(kind="inbox", target="C21", adapter="codex", session_key="s")
        assert r.status_code == 400 and r.json()["error_code"] == "BAD_INBOX_TASK", r.text
        assert c.post("/v1/tasks", json={"prompt": "x", "kind": "inbox", "target": "C21"}).status_code == 401
        plain = submit(prompt="plain run").json()
        assert plain["kind"] == "run" and plain["target"] is None and plain["adapter_auto"] == 1
        print("submit: inbox needs target (400 TARGET_REQUIRED); bad kind / bad target / inbox with "
              "adapter or session_key -> 400; no key 401; no kind = run, target NULL")

        # -- inbox tickets + run tasks; a worker only ever leases the run ones
        a = submit(prompt="example-change 单 A，测试", kind="inbox", target="C21", created_by="OPERATOR2").json()
        b = submit(prompt="example-change 单 B，测试", kind="inbox", target="C21").json()
        i1 = submit(prompt="给 I1 的", kind="inbox", target="I1", priority=0).json()  # top priority, still never leased
        assert a["kind"] == "inbox" and a["target"] == "C21" and a["status"] == "queued" and a["adapter"] is None
        w1, w2 = add("w1"), add("w2", ("codex",))
        got = [lease(w1), lease(w2), lease(w1)]
        ids = [t["id"] for t in got if t]
        assert ids == [plain["id"]], ids
        for t in (a, b, i1):
            v = get(t["id"])
            assert v["status"] == "queued" and v["worker_id"] is None, v
        lst = c.get("/v1/tasks?status=queued", headers=KEY).json()["tasks"]
        assert all(not t["no_executor"] for t in lst if t["kind"] == "inbox")
        print("lease: two workers (one codex-only) get only the run task; inbox tickets stay queued with "
              "no worker, even the priority-0 one; inbox rows never flagged 无可用执行器")

        # -- worker endpoints on an inbox id: 409, nothing changes
        for path in ("events", "renew", "complete"):
            body = {"worker_id": w1[0], "events": [], "status": "succeeded"}
            r = c.post(f"/w/tasks/{a['id']}/{path}", headers=bearer(w1[1]), json=body)
            assert r.status_code == 409, (path, r.status_code, r.text)
        assert get(a["id"])["status"] == "queued"
        print("worker /w/tasks/{inbox id}/events|renew|complete -> 409, ticket unchanged")

        # -- ack / done
        r = c.post(f"/v1/tasks/{a['id']}/ack", headers=KEY).json()
        assert r["status"] == "running" and r["changed"] is True and r["started_at"] and r["worker_id"] is None
        r = c.post(f"/v1/tasks/{a['id']}/ack", headers=KEY).json()
        assert r["status"] == "running" and r["changed"] is False
        receipt = "[完成:C21 example-change-A] 测试单，已读，不用做。\n第二行原样保留。"
        r = c.post(f"/v1/tasks/{a['id']}/done", headers=KEY, json={"receipt": receipt}).json()
        assert r["status"] == "succeeded" and r["result"] == {"receipt": receipt} and r["changed"] is True
        r = c.post(f"/v1/tasks/{a['id']}/done", headers=KEY, json={"receipt": receipt}).json()
        assert r["changed"] is False
        r = c.post(f"/v1/tasks/{a['id']}/done", headers=KEY, json={"receipt": "另一份"})
        assert r.status_code == 409 and r.json()["error_code"] == "ALREADY_DONE"
        r = c.post(f"/v1/tasks/{a['id']}/ack", headers=KEY)
        assert r.status_code == 409 and r.json()["error_code"] == "INVALID_TRANSITION"
        print("ack: queued -> running (changed), again -> running (unchanged); done -> succeeded, same receipt "
              "again unchanged, other receipt 409 ALREADY_DONE; ack after done 409 INVALID_TRANSITION")

        r = c.post(f"/v1/tasks/{b['id']}/done", headers=KEY, json={"receipt": "直接完成"}).json()
        assert r["status"] == "succeeded" and r["started_at"] and r["finished_at"]
        ev = [e for e in appmod.db.all("SELECT kind, payload FROM events WHERE task_id=?", b["id"])]
        assert any(e["kind"] == "succeeded" and json.loads(e["payload"])["from"] == "queued" for e in ev)
        print("done straight from queued: allowed (received + finished at once), event records from=queued")

        for bad, code, ec in ((c.post(f"/v1/tasks/{plain['id']}/ack", headers=KEY), 409, "NOT_INBOX"),
                              (c.post(f"/v1/tasks/{plain['id']}/done", headers=KEY, json={"receipt": "x"}), 409,
                               "NOT_INBOX"),
                              (c.post(f"/v1/tasks/{i1['id']}/done", headers=KEY, json={"receipt": "  "}), 400,
                               "EMPTY_RECEIPT"),
                              (c.post("/v1/tasks/t_nope/ack", headers=KEY), 404, "NOT_FOUND")):
            assert bad.status_code == code and bad.json()["error_code"] == ec, (bad.status_code, bad.text)
        assert c.post(f"/v1/tasks/{i1['id']}/ack").status_code == 401
        assert c.post(f"/v1/tasks/{i1['id']}/done", json={"receipt": "x"}).status_code == 401
        cx = submit(prompt="to cancel", kind="inbox", target="I1").json()
        c.post(f"/v1/tasks/{cx['id']}/cancel", headers=KEY)
        for path, body in (("ack", None), ("done", {"receipt": "x"})):
            r = c.post(f"/v1/tasks/{cx['id']}/{path}", headers=KEY, json=body)
            assert r.status_code == 409 and r.json()["error_code"] == "INVALID_TRANSITION", r.text
        print("errors: ack/done on a run task 409 NOT_INBOX; empty receipt 400; unknown id 404; no key 401; "
              "ack/done on a cancelled ticket 409 INVALID_TRANSITION")

        # -- receipt in the DB, list / summary / filter
        row = appmod.db.one("SELECT status, result, kind, target FROM tasks WHERE id=?", a["id"])
        assert json.loads(row["result"]) == {"receipt": receipt} and row["status"] == "succeeded"
        assert c.get(f"/v1/tasks/{a['id']}/result", headers=KEY).json()["result"]["receipt"] == receipt
        ib = c.get("/v1/inbox/C21", headers=KEY).json()
        assert ib["tasks"] == [], ib  # both C21 tickets done
        ib = c.get("/v1/inbox/I1", headers=KEY).json()
        assert [t["id"] for t in ib["tasks"]] == [i1["id"]] and ib["tasks"][0]["prompt"] == "给 I1 的"
        summ = {x["target"]: x for x in c.get("/v1/inbox", headers=KEY).json()["targets"]}
        expected = {"target": "C21", "queued": 0, "running": 0, "succeeded": 2, "cancelled": 0}
        assert {k: summ["C21"][k] for k in expected} == expected
        assert summ["I1"]["queued"] == 1 and summ["I1"]["cancelled"] == 1
        f = c.get("/v1/tasks?target=C21", headers=KEY).json()["tasks"]
        assert {t["id"] for t in f} == {a["id"], b["id"]} and all(t["kind"] == "inbox" for t in f)
        assert c.get("/v1/tasks?kind=run", headers=KEY).json()["tasks"][0]["kind"] == "run"
        print("receipt stored as result {receipt: ...} (DB row + /result); /v1/inbox/<name> = open tickets with "
              "full text; /v1/inbox counts per session; /v1/tasks?target= and ?kind= filter")

        # -- triggers: the DB itself refuses to lease an inbox row or change a kind
        for sql in ("UPDATE tasks SET worker_id='h:w1' WHERE id=?", "UPDATE tasks SET status='leased' WHERE id=?",
                    "UPDATE tasks SET kind='run' WHERE id=?"):
            try:
                appmod.db.run(sql, i1["id"])
                raise AssertionError("trigger did not fire: " + sql)
            except sqlite3.IntegrityError as e:
                assert "INBOX_NOT_LEASABLE" in str(e) or "TASK_KIND_FIXED" in str(e), e
        try:
            appmod.db.run("UPDATE tasks SET kind='inbox' WHERE id=?", plain["id"])
            raise AssertionError("kind change allowed")
        except sqlite3.IntegrityError:
            pass
        print("DB triggers: setting worker_id or status=leased on an inbox row, or changing kind -> refused")

        # -- requeue paths: offline, revoke, reaper, unlease all leave inbox tickets alone
        ack_me = submit(prompt="acked one", kind="inbox", target="C21").json()
        c.post(f"/v1/tasks/{ack_me['id']}/ack", headers=KEY)
        appmod.db.run("UPDATE tasks SET lease_expires_at='2000-01-01T00:00:00.000000Z' WHERE kind='inbox'")
        before = {r["id"]: (r["status"], r["worker_id"], r["attempt"]) for r in
                  appmod.db.all("SELECT * FROM tasks WHERE kind='inbox'")}
        r2 = submit(prompt="run 2").json()
        assert lease(w1)["id"] == r2["id"]
        appmod.reap_expired_leases()
        requeued = c.post("/w/offline", headers=bearer(w1[1]), json={"worker_id": w1[0]}).json()["tasks_requeued"]
        assert sorted(requeued) == sorted([plain["id"], r2["id"]]), requeued  # run tasks only
        c.post("/w/heartbeat", headers=bearer(w1[1]), json={"worker_id": w1[0]})
        assert {lease(w1)["id"], lease(w1)["id"]} == {plain["id"], r2["id"]} and lease(w1) is None
        c.post(f"/v1/workers/{w1[0]}/revoke", headers=KEY)
        appmod.unlease(i1["id"], w2[0])
        appmod.reap_expired_leases()
        after = {r["id"]: (r["status"], r["worker_id"], r["attempt"]) for r in
                 appmod.db.all("SELECT * FROM tasks WHERE kind='inbox'")}
        assert before == after, (before, after)
        assert get(r2["id"])["status"] == "queued" and get(plain["id"])["status"] == "queued"  # revoke requeued them
        print("requeue paths (reaper with past lease_expires_at, /w/offline, revoke, unlease): run task "
              "requeued as before, every inbox ticket unchanged (status, worker, attempt)")


# ------------------------------------------------------------------ (B) real server process
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def part_b() -> None:
    import httpx
    port, key = free_port(), "k_" + secrets.token_urlsafe(24)
    url = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
    env |= {"AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_ENV_FILE": str(TMP / "missing.env"), "AGENT_RUNTIME_DB": str(TMP / "b.db"),
            "AGENT_RUNTIME_PORT": str(port), "AGENT_RUNTIME_API_KEY": key, "AGENT_RUNTIME_SERVER_URL": url}
    srv = subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "server"], env=env, cwd=TMP,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(100):
            try:
                if httpx.get(url + "/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        H = {"Authorization": "Bearer " + key}
        c = httpx.Client(base_url=url, headers=H, timeout=30)

        # -- concurrency: 4 workers x 3 threads leasing while inbox tickets keep arriving
        workers = []
        for i in range(4):
            code = c.post("/v1/enroll").json()["code"]
            tok = httpx.post(url + "/w/enroll", json={"code": code, "name": f"cw{i}", "host": "h"}).json()["worker_token"]
            wid = httpx.post(url + "/w/register", headers=bearer(tok), json={
                "name": f"cw{i}", "host": "h", "adapters": ["claude_code", "codex"], "max_concurrency": 50}).json()["worker_id"]
            workers.append((wid, tok))
        inbox_ids = [c.post("/v1/tasks", json={"prompt": f"inbox {i}", "kind": "inbox",
                                               "target": "C21" if i % 2 else "I1", "priority": 0}).json()["id"]
                     for i in range(20)]
        run_ids = [c.post("/v1/tasks", json={"prompt": f"run {i}", "priority": 9}).json()["id"] for i in range(16)]
        leased, stop = [], threading.Event()
        lock = threading.Lock()

        def poller(w):
            with httpx.Client(base_url=url, headers=bearer(w[1]), timeout=30) as wc:
                while not stop.is_set():
                    t = wc.post("/w/lease?wait=0", json={"worker_id": w[0]}).json()["task"]
                    if t:
                        with lock:
                            leased.append(t["id"])

        def feeder():
            for i in range(20):
                inbox_ids.append(c.post("/v1/tasks", json={"prompt": f"late inbox {i}", "kind": "inbox",
                                                            "target": "C21", "priority": 0}).json()["id"])

        threads = [threading.Thread(target=poller, args=(w,)) for w in workers for _ in range(3)]
        threads.append(threading.Thread(target=feeder))
        for t in threads:
            t.start()
        t0 = time.time()
        while time.time() - t0 < 20:
            with lock:
                if len(leased) >= len(run_ids):
                    break
            time.sleep(0.1)
        time.sleep(1)  # keep polling a little after the run tasks are gone
        stop.set()
        for t in threads:
            t.join(30)
        assert sorted(leased) == sorted(run_ids), (len(leased), len(run_ids))
        st = {t["id"]: (t["status"], t["worker_id"]) for t in
              c.get("/v1/tasks", params={"kind": "inbox", "limit": 500}).json()["tasks"]}
        assert len(st) == 40 and all(v == ("queued", None) for v in st.values()), st
        print(f"concurrency: 12 lease loops on 4 workers + 20 inbox tickets arriving meanwhile -> leased "
              f"exactly the {len(run_ids)} run tasks, each once; all 40 inbox tickets queued, no worker")

        # -- ar.py inbox / ack / done against this server
        def ar(*args, stdin=None):
            p = subprocess.run([sys.executable, str(ROOT / "ar.py"), *args], env=env, cwd=TMP, input=stdin,
                               capture_output=True, text=True, timeout=60)
            out = p.stdout + p.stderr
            assert key not in out, "API key printed"
            return p.returncode, out

        rc, out = ar("inbox", "Z9")
        assert rc == 0 and out.startswith("无新任务 20") and out.strip().endswith("Z"), out
        rc, out = ar("submit", "example-change 测试单 X，不用做", "--kind", "inbox", "--target", "Z9")
        assert rc == 0 and '"kind": "inbox"' in out and '"target": "Z9"' in out, out
        x = json.loads(out.split(" ", 1)[1])["id"]
        rc, out = ar("inbox", "Z9")
        assert rc == 0 and f"=== {x}  queued" in out and "example-change 测试单 X，不用做" in out, out
        assert ar("ack", x) == (0, f"{x} running\n")
        assert ar("ack", x) == (0, f"{x} running (already received, unchanged)\n")
        rc, out = ar("done", x, "-", stdin="回执：测试单 X 已读。\n")
        assert rc == 0 and out == f"{x} succeeded\n", out
        assert c.get(f"/v1/tasks/{x}").json()["result"]["receipt"] == "回执：测试单 X 已读。"
        rc, out = ar("done", run_ids[0], "x")
        assert rc == 1 and "NOT_INBOX" in out, out
        rc, out = ar("ack", x)
        assert rc == 1 and "INVALID_TRANSITION" in out, out
        rc, out = ar("inbox", "Z9")
        assert rc == 0 and out.startswith("无新任务"), out
        print("ar.py: inbox (none -> '无新任务 <UTC>', exit 0; then the ticket with id/status/time/full text), "
              "ack, ack again (unchanged), done with receipt from stdin; done on a run task and ack after "
              "done -> exit 1 with the error code; key never in the output")

        # -- MCP submit_task with kind / target
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        async def mcp_check():
            async with Client(streamable_http_client(url + "/mcp",
                                                     http_client=create_mcp_http_client(headers=H))) as mc:
                res = await mc.call_tool("submit_task", {"prompt": "MCP 派的测试单", "kind": "inbox",
                                                         "target": "C21"})
                sc = res.structured_content or json.loads(res.content[0].text)
                plain = await mc.call_tool("submit_task", {"prompt": "MCP run"})
                pc = plain.structured_content or json.loads(plain.content[0].text)
                bad = await mc.call_tool("submit_task", {"prompt": "x", "kind": "inbox"})
                return sc, pc, bool(getattr(bad, "is_error", None) or getattr(bad, "isError", None))
        sc, pc, bad_err = asyncio.run(mcp_check())
        assert sc["kind"] == "inbox" and sc["target"] == "C21" and sc["created_by"] == "mcp", sc
        assert pc["kind"] == "run" and pc["target"] is None
        assert bad_err
        print("MCP submit_task: kind=inbox target=C21 -> inbox ticket; without kind -> run; inbox without "
              "target -> tool error")
    finally:
        srv.terminate()
        srv.wait(10)


if __name__ == "__main__":
    part_a()
    part_b()
    print("example-change inbox test: ok")
