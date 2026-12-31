"""the sessions on an enrolled machine use the machine's own worker token: nothing more is issued per
session. A per-worker token on /v1 and /mcp can read local mail, ack, done and send tickets to
sessions (sent as 会话名@机器), follow its own orders and cancel the tickets it sent; it cannot submit
run tasks, use an admin interface or switch drain. A revoked device is 401 at once; the shared legacy token is
nobody. ar.py with no key of its own picks the worker token up from the machine's env file.

  .venv/bin/python tests/test_case_9_worker_sessions.py

Part A in-process (FastAPI TestClient, throwaway DB); part B: a real server and ar.py in a temporary HOME.
"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from page_source import chinese

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

from test_case_1_sessions import KEY as ADMIN, std_server  # noqa: E402, F401


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def code(r):
    return r.status_code, (r.json().get("error_code") if r.headers.get("content-type", "").startswith("application/json") else None)


def enroll(post, host: str, name: str = "w1", num=None) -> tuple[str, str]:
    """-> (worker token, worker id), the way the install script gets them"""
    c = post("/v1/enroll", headers=ADMIN, json={"num": num} if num is not None else {})
    assert c.status_code == 201, c.text
    r = post("/w/enroll", json={"code": c.json()["code"], "name": name, "host": host})
    assert r.status_code in (200, 201), r.text
    return r.json()["worker_token"], f"{host}:{name}"


def test_worker_permissions(std_server, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "shared-legacy-token-for-test")
    with TestClient(appmod.app) as c:
        assert c.put("/v1/settings/worker-access", headers=ADMIN, json={"mode": "enforce"}).status_code == 200
        tok, wid = enroll(c.post, "mac-one", num=1)
        tok2, wid2 = enroll(c.post, "mac-two", num=2)
        W, W2 = bearer(tok), bearer(tok2)
        assert appmod.db.one("SELECT 1 FROM worker_tokens WHERE token_hash=?", tok) is None      # only its hash is kept
        assert appmod.db.one("SELECT 1 FROM worker_tokens WHERE token_hash=?", appmod.token_hash(tok))

        me = c.get("/v1/me", headers=W).json()
        assert me["via"] == "worker" and me["role"] == "member" and me["name"] == f"{1:d}#机 W1", me
        assert me["worker_id"] == wid and me["host"] == "mac-one"
        print("worker token on /v1: a member named after the worker:", me["name"])

        # ---- tickets between sessions
        r = c.post("/v1/tasks", headers=W, json={"prompt": "给 C21 的单子", "kind": "inbox", "target": "C21", "as": "I1"})
        assert r.status_code == 201, r.text
        t = r.json()
        assert t["submitter"] == f"I1@{1:d}#机" and t["client"] == "cli" and t["client_label"] == "命令行", t
        r = c.post("/v1/tasks", headers=W, json={"prompt": "没写是谁", "kind": "inbox", "target": "C21",
                                                  "source": "admin", "client": "desktop", "client_app": "x"})
        t0 = r.json()
        assert t0["submitter"] == f"{1:d}#机 W1" and t0["client"] == "cli" and not t0.get("client_app"), t0   # default; 下单端 fixed
        r = c.post("/v1/tasks", headers=W, json={"prompt": "x", "kind": "inbox", "target": "C21", "submitter": "I2"})
        assert r.json()["submitter"] == f"I2@{1:d}#机"                      # submitter works like as
        for bad in ("管理员", "a b", "x@y", "<b>"):
            assert code(c.post("/v1/tasks", headers=W, json={"prompt": "x", "kind": "inbox", "target": "C21", "as": bad})) \
                == (400, "BAD_NAME"), bad
        # local inbox: read (a heartbeat), ack, done
        box = c.get("/v1/inbox/C21", headers=W2)
        assert box.status_code == 200 and [x["id"] for x in box.json()["tasks"]][0] == t["id"]
        assert box.json()["tasks"][0]["submitter"] == f"I1@{1:d}#机"
        sess = {s["target"]: s for s in c.get("/v1/inbox", headers=ADMIN).json()["targets"]}
        assert sess["C21"]["last_poll_at"] and sess["C21"]["state"] == "online", sess["C21"]
        a = c.post(f"/v1/tasks/{t['id']}/ack", headers=W2)
        assert a.status_code == 200 and a.json()["status"] == "running"
        d = c.post(f"/v1/tasks/{t['id']}/done", headers=W2, json={"receipt": "做完了"})
        assert d.status_code == 200 and d.json()["status"] == "succeeded"
        assert c.get(f"/v1/tasks/{t['id']}/result", headers=W).status_code == 200
        print("tickets: sent as 会话名@机器 (default: the worker's label), 下单端 命令行; local inbox read / ack / done; "
              "reading an inbox is that session's heartbeat")

        # ---- reading
        assert c.get(f"/v1/tasks/{t['id']}", headers=W).status_code == 200
        for path in ("/v1/tasks", "/v1/workers", "/v1/inbox", "/v1/facets", "/v1/stats", "/v1/drain", "/v1/inbox/C21"):
            assert c.get(path, headers=W).status_code == 403, path

        # ---- not allowed: run tasks, admin interfaces, drain
        assert code(c.post("/v1/tasks", headers=W, json={"prompt": "跑一下"})) == (403, "WORKER_TOKEN_NO_RUN")
        assert code(c.post("/v1/tasks", headers=W, json={"prompt": "跑一下", "kind": "run"})) == (403, "WORKER_TOKEN_NO_RUN")
        admin_calls = [("POST", "/v1/enroll", {}), ("GET", "/v1/clients", None), ("POST", "/v1/clients", {"name": "x"}),
                       ("GET", "/v1/members", None), ("POST", "/v1/connect", {"name": "x", "client_type": "ar"}),
                       ("PUT", "/v1/drain", {"on": True}), ("POST", f"/v1/workers/{wid2}/revoke", None),
                       ("POST", f"/v1/workers/{wid}/remove", None), ("PATCH", "/v1/machines/mac-one", {"num": 9}),
                       ("PUT", "/v1/settings/attachments", {"retention_days": 1})]
        for method, path, body in admin_calls:
            assert code(c.request(method, path, headers=W, json=body)) == (403, "ADMIN_ONLY"), (method, path)
        assert c.get("/v1/drain", headers=ADMIN).json()["drain"] is False
        print(f"not allowed: run tasks (403 WORKER_TOKEN_NO_RUN), {len(admin_calls)} admin interfaces incl. drain (403 ADMIN_ONLY)")

        # ---- cancel / message: only what was sent with this worker's token
        mine = c.post("/v1/tasks", headers=W, json={"prompt": "我发的", "kind": "inbox", "target": "C3", "as": "I1"}).json()
        theirs = c.post("/v1/tasks", headers=W2, json={"prompt": "别的机器发的", "kind": "inbox", "target": "C3", "as": "I1"}).json()
        assert theirs["submitter"] == f"I1@{2:d}#机"
        adm = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "管理员下的执行单", "session_key": "s-1",
                                                       "created_by": "worker:" + wid, "submitter": f"I1@{1:d}#机"}).json()
        assert code(c.post(f"/v1/tasks/{theirs['id']}/cancel", headers=W)) == (403, "NOT_YOUR_TASK")
        assert code(c.post(f"/v1/tasks/{mine['id']}/messages", headers=W, json={"prompt": "x"})) == (400, "NO_SESSION")
        assert code(c.post(f"/v1/tasks/{theirs['id']}/messages", headers=W, json={"prompt": "x"})) == (403, "NOT_YOUR_TASK")
        assert code(c.post(f"/v1/tasks/{adm['id']}/messages", headers=W, json={"prompt": "x"})) == (403, "NOT_YOUR_TASK")
        r = c.post(f"/v1/tasks/{mine['id']}/cancel", headers=W)
        assert r.status_code == 200 and r.json()["status"] == "cancelled"
        assert c.get(f"/v1/tasks/{theirs['id']}", headers=ADMIN).json()["status"] == "queued"
        print("cancel / message: only the tickets sent with this worker's token (else 403 NOT_YOUR_TASK); never a run step")

        # ---- /mcp takes the same token with the same rules
        def mcp(tok_, name, **args):
            r = c.post("/mcp", headers=bearer(tok_) | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream",
                                                       "Content-Type": "application/json"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
            if r.status_code != 200:
                return r.status_code, True, r.text
            res = r.json()["result"]
            return 200, bool(res.get("isError")), "".join(x.get("text", "") for x in res.get("content", []))
        st, err, text = mcp(tok, "check_inbox", target="C3")
        assert st == 200 and not err and theirs["id"] in text, (st, err, text)
        st, err, text = mcp(tok, "submit_task", prompt="跑一下")
        assert st == 200 and err and "WORKER_TOKEN_NO_RUN" in text, (st, err, text)
        st, err, text = mcp(tok, "submit_task", prompt="MCP 发的会话单", kind="inbox", target="C3", submitter="I1")
        assert st == 200 and not err and f"I1@{1:d}#机" in text, (st, err, text)
        assert mcp("shared-legacy-token-for-test", "check_inbox", target="C3")[0] == 401
        print("/mcp: the same token, the same rules")

        # ---- /w/* as before; the token of one worker is not another's
        reg = c.post("/w/register", headers=W, json={"name": "w1", "host": "mac-one", "adapters": ["codex"]})
        assert reg.status_code == 200, reg.text
        assert c.post("/w/register", headers=W, json={"name": "w1", "host": "mac-two", "adapters": ["codex"]}).status_code == 401

        # ---- the shared legacy token is nobody on /v1
        shared = bearer(config.get("AGENT_RUNTIME_WORKER_TOKEN"))
        for method, path, body in (("GET", "/v1/me", None), ("GET", "/v1/inbox/C21", None), ("GET", "/v1/tasks", None),
                                   ("POST", "/v1/tasks", {"prompt": "x", "kind": "inbox", "target": "C21"})):
            assert code(c.request(method, path, headers=shared, json=body)) == (401, "UNAUTHORIZED"), path
        assert code(c.get("/v1/me", headers=bearer("wkt_not-a-real-token"))) == (401, "UNAUTHORIZED")
        print("shared legacy worker token: 401 on /v1; an unknown token: 401")

        # ---- revoking the device: everything on that machine stops at once
        assert c.post(f"/v1/workers/{wid}/revoke", headers=ADMIN).status_code == 200
        for method, path, body in (("GET", "/v1/me", None), ("GET", "/v1/inbox/C21", None),
                                   ("POST", f"/v1/tasks/{t0['id']}/ack", None),
                                   ("POST", "/v1/tasks", {"prompt": "x", "kind": "inbox", "target": "C21"})):
            assert code(c.request(method, path, headers=W, json=body)) == (401, "UNAUTHORIZED"), path
        assert c.get("/v1/me", headers=W2).status_code == 200                  # the other machine goes on
        assert c.get(f"/v1/tasks/{t0['id']}", headers=ADMIN).json()["status"] == "queued"
        print("revoked device: 401 at once for everything on it; other machines untouched")


def test_worker_cli(tmp_path):
    """ar.py on an enrolled machine with no key of its own: the worker's env file is enough."""
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    base = f"http://127.0.0.1:{port}"
    clean = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.app:app", "--host", "127.0.0.1", "--port", str(port)],
                           cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=clean | {"AGENT_RUNTIME_DB": str(tmp_path / "b.db"), "AGENT_RUNTIME_API_KEY": ADMIN["Authorization"][7:],
                                        "AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none.env"), "AGENT_RUNTIME_WORKER_ACCESS_MODE": "enforce"})
    try:
        for _ in range(60):
            try:
                httpx.get(base + "/healthz", timeout=1); break
            except Exception:
                time.sleep(0.25)
        tok, wid = enroll(lambda path, **kw: httpx.post(base + path, **kw), "mac-nine", num=9)
        home = tmp_path / "home"
        (home / ".config/agent-runtime").mkdir(parents=True)
        # what the worker install leaves on the machine: its token and the server URL, no API key
        (home / ".config/agent-runtime/env").write_text(
            f"AGENT_RUNTIME_SERVER_URL={base}\nAGENT_RUNTIME_WORKER_TOKEN={tok}\nAGENT_RUNTIME_WORKER_NAME=w1\n")
        env = clean | {"HOME": str(home), "NO_PROXY": "127.0.0.1,localhost"}

        def ar(*args, ok=True, **extra):
            p = subprocess.run([sys.executable, str(ROOT / "ar.py"), *args], env=env | extra, capture_output=True, text=True)
            assert ok is None or (p.returncode == 0) == ok, (args, p.returncode, p.stdout, p.stderr)
            assert tok not in p.stdout + p.stderr
            return p.stdout + p.stderr

        assert "无新任务" in ar("inbox", "C21")
        admin = httpx.Client(base_url=base, headers=ADMIN)
        row = {x["target"]: x for x in admin.get("/v1/inbox").json()["targets"]}["C21"]
        assert row["last_poll_at"] and row["state"] == "online", row                    # ar.py inbox is the heartbeat
        ar("submit", "请 C22 看一下", "--kind", "inbox", "--target", "C22", "--as", "C21")
        ar("submit", "没写是谁", "--kind", "inbox", "--target", "C22")
        got = admin.get("/v1/inbox/C22").json()["tasks"]
        assert [x["submitter"] for x in got] == ["C21@9#机", "9#机 W1"], got
        tid = got[0]["id"]
        assert tid in ar("inbox", "C22")
        ar("ack", tid)
        assert admin.get(f"/v1/tasks/{tid}").json()["status"] == "running"
        ar("done", tid, "回执：看过了")
        assert admin.get(f"/v1/tasks/{tid}").json()["status"] == "succeeded"
        assert "succeeded" in ar("get", tid) and "succeeded" in ar("wait", tid, "--timeout", "5")
        out = ar("submit", "跑一个执行单", ok=None)   # ar.py submit prints the refusal (its exit code is not part of this)
        assert "403" in out and "WORKER_TOKEN_NO_RUN" in out, out
        assert len(admin.get("/v1/tasks", params={"limit": 50}).json()["tasks"]) == 2
        # release-monitor.sh explicitly disables both key sources, leaving the worker token.
        ar("submit", "release smoke", "--kind", "inbox", "--target", "Operations", "--title", "发布 测试 成功",
           "--as", "release-monitor", "--key", "release-" + "a" * 40 + "-成功",
           AGENT_RUNTIME_API_KEY="", AGENT_RUNTIME_CLIENT_KEY="")
        ticket, = admin.get("/v1/inbox/Operations").json()["tasks"]
        assert ticket["submitter"] == "release-monitor@9#机"
        assert admin.get("/v1/tasks/" + ticket["id"]).json()["client_label"] == "命令行"
        ar("ack", ticket["id"])
        ar("done", ticket["id"], "ok")
        assert "ADMIN_ONLY" in ar("drain", "on", ok=False)
        # a key of its own still comes first
        assert "UNAUTHORIZED" in ar("inbox", "C21", ok=False, AGENT_RUNTIME_CLIENT_KEY="ark_c_wrong")
        admin.post(f"/v1/workers/{wid}/revoke")
        assert "UNAUTHORIZED" in ar("inbox", "C21", ok=False)
        print("ar.py with no key: uses the machine's worker token for inbox (heartbeat) / submit --kind inbox / ack / "
              "done / get / wait; run task and drain refused; 401 once the device is revoked; token never printed")
    finally:
        srv.terminate()
        srv.wait(timeout=10)


def test_page_and_doc() -> None:
    html = chinese((ROOT / "server" / "static" / "admin.html").read_text())
    doc = (ROOT / "docs" / "PROTOCOL.md").read_text()
    assert "已接入终端的收件人可直接使用终端凭证。" in html, "admin hint"
    for s in ("WORKER_TOKEN_NO_RUN", "已入网的机器", "未入网的机器", "ar.py inbox <会话名>", "`via: worker`", "会话名@机器"):
        assert s in doc, s
    print("/admin 添加接入方 hint and PROTOCOL.md: enrolled machines need no key for their sessions")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
