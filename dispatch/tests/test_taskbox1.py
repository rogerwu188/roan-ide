"""an earlier change + AR-USAGE-MODE (server side): task source / submitter / pinned worker, title from the first
line, old rows backfilled; 使用方式 (CLI unless /admin says otherwise), 账号类型 (typed > reported > relay host >
rate-limit windows), relay platform name + link, consumption (tasks + tokens), worker usage reports cleaned
(no key-like strings stored), /admin has no 未填 / —.

  .venv/bin/python tests/test_taskbox1.py

In-process only, on throwaway DBs: never talks to the running server or any real worker.
"""
import json
import os
import re
import sqlite3
import sys
import tempfile
import secrets
from unittest.mock import patch
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

CLAUDE_RL = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
    "five_hour": {"utilization": 0.30, "resetsAt": int(time.time()) + 3600}}}}
CODEX_RL = {"type": "token_count", "info": {"rate_limits": {
    "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_in_seconds": 1800}}}}
CLAUDE_RESULT = {"type": "result", "result": "ok", "usage": {
    "input_tokens": 4, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 50}}
CODEX_DONE = {"type": "turn.completed", "usage": {"input_tokens": 2000, "cached_input_tokens": 1500, "output_tokens": 7}}
KEYLIKE = re.compile(r"sk-[A-Za-z0-9]|[A-Za-z0-9_\-]{24,}")


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def test_helpers() -> None:
    assert appmod.tokens_from_event(CLAUDE_RESULT) == 1154
    assert appmod.tokens_from_event(CODEX_DONE) == 2007  # cached part is inside input_tokens already
    for p in ({"type": "assistant", "message": {"usage": {"input_tokens": 9}}}, CLAUDE_RL, "x", None):
        assert appmod.tokens_from_event(p) == 0
    assert appmod.default_title("\n\n  第一行 标题  \n第二行") == "第一行 标题"
    assert appmod.default_title("x" * 100) == "x" * 60
    assert appmod.clean_host("https://user:pw@API.relay.example.com:8443/v1/messages?k=1") == "api.relay.example.com:8443"
    assert appmod.clean_host("api.anthropic.com") == "api.anthropic.com"
    for bad in ("", "not a host", "http://", "https://exa mple.com", None, 5):
        assert appmod.clean_host(bad) is None, bad
    raw = appmod.clean_raw("Logged in using an API key - sk-proj-abcdef123456 for someone@example.com\n"
                           "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIi.sig and aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    assert "sk-" not in raw and "eyJ" not in raw and "someone@" not in raw and "s***@example.com" in raw, raw
    assert not KEYLIKE.search(raw) and len(raw) <= 80, raw
    assert appmod.platform_name("api.relay.example.com") == "TeamRelay" and appmod.platform_name("relay.example.com:443") == "TeamRelay"
    assert appmod.platform_name("relay.example.net") == "relay.example.net"
    print("helpers: tokens from claude result / codex turn.completed only; title = first non-empty line (60); "
          "host only (scheme, user, path dropped); detection text masked (sk-, JWT, long tokens, emails), <= 80 chars; "
          "relay.example.com -> TeamRelay, unknown host shown as is")


def test_usage_view() -> None:
    v = appmod.usage_view
    r = v({"adapter": "codex"})
    assert (r["exec_mode"], r["exec_label"], r["account_type"], r["account_from"]) == ("cli", "CLI", None, None)
    assert r["used"] == {"tasks": 0, "tokens": 0}
    r = v({"adapter": "x", "auto_pct": 70, "auto_at": appmod.now()})
    assert (r["account_type"], r["account_from"], r["account_label"]) == ("subscription", "quota", "订阅")
    r = v({"adapter": "x", "base_host": "api.anthropic.com"})
    assert (r["account_type"], r["account_from"], r["platform"]) == ("api", "host", None)
    r = v({"adapter": "x", "base_host": "api.relay.example.com"})
    assert (r["account_type"], r["platform"], r["platform_url"]) == ("relay", "TeamRelay", "https://api.relay.example.com")
    r = v({"adapter": "x", "base_host": "api.relay.example.com", "account_note": "Hops 团队号"})
    assert r["platform"] == "Hops 团队号"
    r = v({"adapter": "x", "account_auto": "api", "auto_pct": 50, "auto_at": appmod.now()})
    assert (r["account_type"], r["account_from"]) == ("api", "worker")
    r = v({"adapter": "x", "mode": "relay", "account_auto": "subscription"})
    assert (r["account_type"], r["account_from"], r["platform"]) == ("relay", "manual", "第三方中转")
    r = v({"adapter": "x", "exec_auto": "cli", "exec_mode": "desktop"})
    assert r["exec_label"] == "桌面版"
    print("usage view: 使用方式 CLI by default (/admin > worker); 账号类型 typed > reported > relay host "
          "(official host = 官方 API) > rate-limit windows (= 订阅) > unknown; relay platform: note > known name > host, "
          "with https://host link")


def test_migration() -> None:
    with tempfile.TemporaryDirectory() as folder:
        check_migration(Path(folder) / "old.db")


def check_migration(path: Path) -> None:
    """A DB from before source/submitter backfilled from created_by, consumption from history."""
    d = sqlite3.connect(path)
    d.executescript(appmod.SCHEMA)
    rows = [("t1", "cli", "succeeded", "h:w", "claude_code"), ("t2", "mcp", "succeeded", "h:w", "codex"),
            ("t3", "OPERATOR2-test", "failed", "h:w", "claude_code"), ("t4", None, "queued", None, None)]
    for tid, by, st, wid, ad in rows:
        d.execute("INSERT INTO tasks(id, title, prompt, status, created_by, created_at, worker_id, adapter) "
                  "VALUES(?,?,?,?,?,?,?,?)", (tid, tid, "p", st, by, appmod.now(), wid, ad))
    d.execute("INSERT INTO workers(id, name, host, adapters, created_at) VALUES('h:w','w','h','[]',?)", (appmod.now(),))
    d.execute("INSERT INTO events(task_id, ts, kind, payload) VALUES('t1', ?, 'stdout', ?)",
              (appmod.now(), json.dumps(CLAUDE_RESULT)))
    d.execute("INSERT INTO events(task_id, ts, kind, payload) VALUES('t2', ?, 'stdout', ?)",
              (appmod.now(), json.dumps(CODEX_DONE)))
    d.commit()
    d.close()
    db = appmod.DB(str(path))
    got = {r["id"]: (r["source"], r["submitter"]) for r in db.all("SELECT id, source, submitter FROM tasks")}
    assert got == {"t1": ("cli", "cli"), "t2": ("mcp", "mcp"), "t3": ("api", "OPERATOR2-test"), "t4": ("api", "api")}, got
    used = {r["adapter"]: (r["used_tasks"], r["used_tokens"]) for r in db.all("SELECT * FROM adapter_usage WHERE host='h'")}
    assert used == {"claude_code": (2, 1154), "codex": (1, 2007)}, used
    appmod.DB(str(path))  # opening again changes nothing
    assert {r["adapter"]: (r["used_tasks"], r["used_tokens"]) for r in
            db.all("SELECT * FROM adapter_usage WHERE host='h'")} == used
    print("migration: old rows get source from created_by (cli / mcp, else api) and submitter = created_by; "
          "consumption backfilled per machine + adapter (finished tasks, tokens); a second start changes nothing")


def test_api() -> None:
    # The standalone test and pytest both start with a private database and fresh credentials.
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "AGENT_RUNTIME_DB": str(Path(folder) / "test.db"),
            "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1",
            "AGENT_RUNTIME_API_KEY": secrets.token_hex(),
            "AGENT_RUNTIME_WORKER_TOKEN": secrets.token_hex(),
    }), TestClient(appmod.app) as c:
        auth = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}

        def add(name, host, adapters=("claude_code", "codex"), usage=None):
            r = c.post("/v1/enroll", headers=auth, json={})
            tok = c.post("/w/enroll", json={"code": r.json()["code"], "name": name, "host": host}).json()["worker_token"]
            body = {"name": name, "host": host, "adapters": list(adapters), "max_concurrency": 5}
            if usage is not None:
                body["usage"] = usage
            r = c.post("/w/register", headers=bearer(tok), json=body)
            assert r.status_code == 200, r.text
            return r.json()["worker_id"], tok

        def lease(w):
            return c.post("/w/lease?wait=0", headers=bearer(w[1]), json={"worker_id": w[0]}).json()["task"]

        def submit(status=201, **kw):
            r = c.post("/v1/tasks", headers=auth, json={"prompt": "x"} | kw)
            assert r.status_code == status, r.text
            return r.json()

        def usage(wid, adapter):
            w = next(x for x in c.get("/v1/workers", headers=auth).json()["workers"] if x["id"] == wid)
            return next(u for u in w["usage"] if u["adapter"] == adapter)

        # ---- source + submitter, four entries
        cases = [({"source": "admin", "submitter": "someone else"}, ("admin", "管理员", "admin")),
                 ({"source": "cli", "created_by": "cli", "submitter": "james@mac"}, ("cli", "james@mac", "cli")),
                 ({"created_by": "cli"}, ("cli", "cli", "cli")),                 # ar.py before an earlier change
                 ({"source": "mcp", "created_by": "mcp"}, ("api", "mcp", "mcp")),  # REST cannot claim mcp
                 ({"created_by": "OPERATOR2"}, ("api", "OPERATOR2", "OPERATOR2")),
                 ({}, ("api", "api", None))]
        for body, (src, who, by) in cases:
            t = submit(**body)
            assert (t["source"], t["submitter"], t["created_by"]) == (src, who, by), (body, t)
        m = appmod.op_submit(appmod.TaskIn(prompt="via mcp", created_by="mcp", source="mcp", submitter="C21"), appmod.bearer_user(config.get("AGENT_RUNTIME_API_KEY")))
        assert (m["source"], m["submitter"]) == ("mcp", "C21"), m
        mcp_src = (ROOT / "server" / "mcp_app.py").read_text()
        assert 'source="mcp"' in mcp_src  # the MCP tool is the only way to get source=mcp
        listed = c.get("/v1/tasks?limit=20", headers=auth).json()["tasks"]
        assert all(t["source"] in appmod.SOURCES and t["submitter"] for t in listed)
        assert [t["source"] for t in listed[:2]] == ["mcp", "api"]
        print("source: admin (submitter always Maintainer), cli (ar.py; an older ar.py via created_by=cli), mcp (only "
              "the MCP tool), api (anything else, incl. REST claiming mcp); submitter = given name > created_by > "
              "source; GET /v1/tasks carries both")

        # ---- title, empty prompt
        assert submit(prompt="\n 修复登录页 \n细节……")["title"] == "修复登录页"
        assert submit(prompt="正文", title="  自己的标题 ")["title"] == "自己的标题"
        submit(status=400, prompt="  \n ")
        print("title: first non-empty line when not given, trimmed; an empty body is refused (400 EMPTY_PROMPT)")

        # ---- pinned worker (/admin 发给谁)
        for t in c.get("/v1/tasks?status=queued&limit=100", headers=auth).json()["tasks"]:
            c.post(f"/v1/tasks/{t['id']}/cancel", headers=auth)
        a = add("w1", "host-a", adapters=("claude_code",))
        b = add("w1", "host-b", adapters=("claude_code", "codex"),
                usage={"codex": {"exec_mode": "cli", "account_type": "bogus", "base_host": "https://api.relay.example.com/v1",
                                 "account_raw": "Logged in using an API key - sk-proj-abcdefgh12345678",
                                 "quota": CODEX_RL, "api_key": "sk-should-never-be-stored-1234567890"},
                       "claude_code": {"account_type": "subscription", "account_raw": "Claude Max (x@y.com)"},
                       "../../etc": {"account_type": "api"}})
        assert submit(status=400, worker_id="nobody:here")["error_code"] == "UNKNOWN_WORKER"
        assert submit(status=400, kind="inbox", target="C21", worker_id=b[0])["error_code"] == "BAD_INBOX_TASK"
        pinned = submit(worker_id=b[0], adapter="codex", source="admin")
        lst = {t["id"]: t for t in c.get("/v1/tasks", headers=auth).json()["tasks"]}
        assert lst[pinned["id"]]["pin_label"] == "未编号 W1" and lst[pinned["id"]]["pin_worker"] == b[0]
        assert lease(a) is None  # a is idle but the task is b's
        got = lease(b)
        assert got and got["id"] == pinned["id"] and got["adapter"] == "codex", got
        print("pin: worker_id must exist (400 UNKNOWN_WORKER), not on an inbox ticket; only that worker leases it "
              "(an idle other one does not); list shows pin_worker + pin_label")

        # ---- worker usage report, consumption
        cu = usage(b[0], "codex")
        assert (cu["exec_label"], cu["account_type"], cu["platform"], cu["platform_url"]) == \
            ("CLI", "relay", "TeamRelay", "https://api.relay.example.com"), cu
        assert cu["pct"] == 90.0 and cu["source"] == "auto"  # startup quota read in the report
        assert "sk-" not in (cu["account_raw"] or "") and cu["account_raw"].startswith("Logged in using an API key")
        ccu = usage(b[0], "claude_code")
        assert (ccu["account_type"], ccu["account_from"]) == ("subscription", "worker") and "x***@y.com" in ccu["account_raw"]
        dump = json.dumps([dict(r) for r in appmod.db.conn.execute("SELECT * FROM adapter_usage")], ensure_ascii=False)
        assert "sk-" not in dump and "should-never" not in dump and "etc" not in dump, dump
        c.post(f"/w/tasks/{got['id']}/events", headers=bearer(b[1]), json={"worker_id": b[0], "events": [
            {"kind": "stdout", "payload": CODEX_DONE}, {"kind": "stdout", "payload": {"type": "item.completed"}}]})
        c.post(f"/w/tasks/{got['id']}/complete", headers=bearer(b[1]),
               json={"worker_id": b[0], "status": "succeeded", "result": {"final_text": "ok"}})
        assert usage(b[0], "codex")["used"] == {"tasks": 1, "tokens": 2007}
        au = usage(a[0], "claude_code")
        assert (au["exec_label"], au["account_type"]) == ("CLI", None)  # not reported yet: CLI, type unknown
        r = c.post("/w/heartbeat", headers=bearer(a[1]), json={"worker_id": a[0], "usage": {
            "claude_code": {"account_type": "api", "base_host": "api.anthropic.com"}}})
        assert r.status_code == 200
        assert (usage(a[0], "claude_code")["account_type"], usage(a[0], "claude_code")["platform"]) == ("api", None)
        print("worker report (register / heartbeat): 使用方式 cli, 账号类型 only from the known three (else from "
              "the host: teamrelay -> 第三方 TeamRelay, api.anthropic.com -> 官方 API), host only, detection text masked, "
              "startup quota recorded; unknown fields and odd adapter names dropped, nothing key-like stored; "
              "consumption counts finished tasks + tokens per machine + adapter")

        # ---- 使用方式 in /admin: one of three, never empty
        host = "host-b"
        r = c.put(f"/v1/usage/{host}/codex", headers=auth, json={"exec_mode": "web"})
        assert r.status_code == 200 and r.json()["exec_label"] == "网页"
        for bad in (None, "", "app"):
            r = c.put(f"/v1/usage/{host}/codex", headers=auth, json={"exec_mode": bad})
            assert r.status_code == 400 and r.json()["error_code"] == "BAD_EXEC_MODE", (bad, r.text)
        c.post("/w/heartbeat", headers=bearer(b[1]), json={"worker_id": b[0], "usage": {"codex": {"exec_mode": "cli"}}})
        assert usage(b[0], "codex")["exec_label"] == "网页"  # the worker's report does not undo /admin
        print("使用方式: PUT exec_mode cli|desktop|web; empty / other -> 400; a later worker report keeps /admin's choice")

        # Inbox submission is in the sessions dialog. Neither dashboard has a task composer.
        html = c.get("/admin").text
        for node in ("messageDialog", "msgRecipient", "msgText", "msgFile", "msgSend", "writeMessage"):
            assert f'id="{node}"' in html
        for node in ("tbBody", "tbTo", "tbPri", "tbSend", "composer", "bPrompt"):
            assert f'id="{node}"' not in html


if __name__ == "__main__":
    test_helpers()
    test_usage_view()
    test_migration()
    test_api()
    print("example-change server test: ok")
