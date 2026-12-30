"""a soft preference for who runs a task: prefer = subscription | claude_code | codex.

  .venv/bin/python tests/test_case_21_prefer.py

A preference, never a wait: with a fitting executor idle the task goes there; with none it goes to whoever can
run it. Not given = the frozen dispatch policy for the task type. REST, MCP submit_task(prefer=...), ar.py --prefer; /admin
has the choice in the composer and shows it in the detail.
"""
import json
import subprocess
import sys
from pathlib import Path
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from server import app as appmod  # noqa: E402

from test_case_1_sessions import KEY, std_server  # noqa: E402, F401


def ec(j: dict) -> str:
    return (j.get("detail") if isinstance(j.get("detail"), dict) else j).get("error_code")


def test_prefer(std_server):
    with TestClient(appmod.app) as c:
        def add(name, host, adapters):
            r = c.post("/v1/enroll", headers=KEY, json={})
            tok = c.post("/w/enroll", json={"code": r.json()["code"], "name": name, "host": host}).json()["worker_token"]
            r = c.post("/w/register", headers={"Authorization": "Bearer " + tok},
                       json={"name": name, "host": host, "adapters": adapters, "max_concurrency": 1})
            return r.json()["worker_id"], tok

        def account(host, adapter, kind):
            appmod.db.run("INSERT OR IGNORE INTO adapter_usage(host, adapter) VALUES(?,?)", host, adapter)
            appmod.db.run("UPDATE adapter_usage SET account_auto=? WHERE host=? AND adapter=?", kind, host, adapter)

        def lease(w):
            return c.post("/w/lease?wait=0", headers={"Authorization": "Bearer " + w[1]},
                          json={"worker_id": w[0]}).json()["task"]

        def done(w, t):
            assert c.post(f"/w/tasks/{t['id']}/complete", headers={"Authorization": "Bearer " + w[1]},
                          json={"worker_id": w[0], "status": "succeeded", "result": {"ok": True}}).status_code == 200

        def submit(status=201, **kw):
            r = c.post("/v1/tasks", headers=KEY, json={"prompt": "x"} | kw)
            assert r.status_code == status, (r.status_code, r.text[:300])
            return r.json()

        def idle(*ws):
            appmod.polling.clear()
            for w in ws:
                appmod.polling[w[0]] = 1

        def run(w, want_adapter, tid=None):
            got = lease(w)
            assert got and got["adapter"] == want_adapter and (tid is None or got["id"] == tid), (got and (got["id"], got["adapter"]), want_adapter)
            done(w, got)

        # four machines, like the fleet: Claude through a relay; Codex on a ChatGPT login; both on subscriptions;
        # both, Claude on a relay and Codex on a subscription
        cl_relay = add("a", "m-claude-relay", ["claude_code"]); account("m-claude-relay", "claude_code", "relay")
        cx_sub = add("b", "m-codex-sub", ["codex"]); account("m-codex-sub", "codex", "subscription")
        cx_relay = add("c", "m-codex-relay", ["codex"]); account("m-codex-relay", "codex", "relay")
        mixed = add("d", "m-mixed", ["claude_code", "codex"])
        account("m-mixed", "claude_code", "relay"); account("m-mixed", "codex", "subscription")

        # -- the field
        t = submit(prefer="claude_code")
        assert t["prefer"] == "claude_code"
        assert submit(prefer="Claude")["prefer"] == "claude_code" and submit(prefer="codex")["prefer"] == "codex"
        assert submit(prefer="subscription")["prefer"] == "subscription" and submit()["prefer"] is None
        assert submit(prefer="")["prefer"] is None
        assert ec(submit(status=400, prefer="fastest")) == "BAD_PREFER"
        assert ec(submit(status=400, prefer="codex", kind="inbox", target="S1")) == "BAD_INBOX_TASK"
        lst = c.get("/v1/tasks?limit=20", headers=KEY).json()["tasks"]
        assert any(x["id"] == t["id"] and x["prefer"] == "claude_code" for x in lst), "the list rows carry it"
        for x in lst:
            c.post(f"/v1/tasks/{x['id']}/cancel", headers=KEY)
        print("field: prefer = subscription | claude_code | codex (claude accepted), stored when given, in the task and the "
              "list rows; anything else -> 400 BAD_PREFER; not on a ticket")

        # A site can still choose Claude before GPT regardless of the kind of account.
        saved = c.put("/v1/dispatch-policy", headers=KEY, json={"rows": appmod.dispatch.previous_snapshot()["global"]})
        assert saved.is_success
        # -- prefer = claude_code
        # a Claude executor is idle: the Codex worker leaves the task to it, although its own account is a subscription
        idle(cl_relay)
        t = submit(prefer="claude_code")
        assert lease(cx_sub) is None, "Codex took a Claude-first task while a Claude executor was idle"
        run(cl_relay, "claude_code", t["id"])
        # no Claude executor idle: Codex takes it at once (it does not wait)
        idle()
        t = submit(prefer="claude_code")
        run(cx_sub, "codex", t["id"])
        # on a machine with both, Claude is used although Codex there is the subscription one
        t = submit(prefer="claude_code")
        run(mixed, "claude_code", t["id"])
        # a Claude worker does not give a Claude-first task away to an idle Codex subscription
        idle(cx_sub)
        t = submit(prefer="claude_code")
        run(cl_relay, "claude_code", t["id"])
        print("claude_code first: an idle Claude executor gets it (Codex leaves it, a machine with both uses Claude, a "
              "Claude worker keeps it); none idle -> Codex runs it at once")

        # -- prefer = codex
        idle(cx_relay)
        t = submit(prefer="codex")
        assert lease(cl_relay) is None
        run(cx_relay, "codex", t["id"])
        idle()
        t = submit(prefer="codex")
        run(cl_relay, "claude_code", t["id"])
        # among Codex executors the subscription one still goes first
        idle(cx_sub)
        t = submit(prefer="codex")
        assert lease(cx_relay) is None, "a relay Codex took it while a subscription Codex was idle"
        run(cx_sub, "codex", t["id"])
        print("codex first: the same the other way round; between two Codex executors the subscription one first")

        # Explicit subscription-first crosses executors even under this custom order.
        idle(cx_sub)
        t = submit(task_type="coding", prefer="subscription")
        assert lease(cl_relay) is None and lease(cx_relay) is None
        run(cx_sub, "codex", t["id"])
        t = submit(task_type="coding")
        assert lease(cx_relay) is None
        run(cl_relay, "claude_code", t["id"])
        idle()
        for kw, choice in (({"prefer": "subscription"}, "codex"), ({}, "claude_code")):
            t = submit(task_type="coding", **kw)
            run(cl_relay, "claude_code", t["id"])
            t = submit(task_type="coding", **kw)
            run(mixed, choice, t["id"])
        print("explicit subscription first and a custom coding policy each keep their ordering")

        # -- a hard adapter, a pin and a session are not overridden by a preference
        idle(cl_relay)
        t = submit(prefer="claude_code", adapter="codex")
        assert lease(cl_relay) is None
        run(cx_sub, "codex", t["id"])
        t = submit(prefer="claude_code", pin_worker=cx_relay[0])
        idle(cl_relay)
        run(cx_relay, "codex", t["id"])
        print("adapter (hard) and pin_worker win over a preference")

        # -- MCP, ar.py, the page
        h = KEY | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        tools = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]
        st = next(x for x in tools if x["name"] == "submit_task")
        assert "prefer" in st["inputSchema"]["properties"] and "subscription" in st["description"]
        r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                            "params": {"name": "submit_task", "arguments": {"prompt": "m", "prefer": "codex"}}}).json()["result"]
        v = r.get("structuredContent") or json.loads(r["content"][0]["text"])
        assert not r.get("isError") and v["prefer"] == "codex", r
        helptext = subprocess.run([sys.executable, str(ROOT / "ar.py"), "submit", "--help"], capture_output=True, text=True).stdout
        assert "--prefer" in helptext and "subscription" in helptext
        page = chinese((ROOT / "server" / "static" / "admin.html").read_text())
        assert 'id="tbPrefer"' not in page
        assert 'PREFER[t.prefer]' in page and '分配偏好' in page
        print("MCP and CLI accept preferences, and task details show the selected preference.")
    print("example-change prefer test: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
