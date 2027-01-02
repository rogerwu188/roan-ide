"""machine numbers + notes, worker numbers / worker_label, adapter usage + quota, quota-blocked
scheduling, overview stats, and the display rename (User-Agent unchanged).

  .venv/bin/python tests/test_ui2_labels_quota.py

In-process only, on a throwaway DB: never talks to the running server or any real worker.
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-ui2-"))
os.environ["AGENT_RUNTIME_DB"] = str(TMP / "test.db")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


CLAUDE_RL = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed_warning", "resetsAt": 1797007200, "rateLimitType": "five_hour", "utilization": 0.99,
    "unifiedWindows": {"five_hour": {"utilization": 0.80, "resetsAt": int(time.time()) + 3600, "status": "allowed"},
                       "seven_day": {"utilization": 0.64, "resetsAt": int(time.time()) + 86400, "status": "allowed"}}}}
CODEX_RL = {"type": "token_count", "info": {"rate_limits": {
    "primary": {"used_percent": 97.0, "window_minutes": 300, "resets_in_seconds": 1800},
    "secondary": {"used_percent": 40.0, "window_minutes": 10080, "resets_at": int(time.time()) + 5 * 86400}}}}


def test_parse() -> None:
    q = appmod.quota_from_event(CLAUDE_RL)
    assert q["window"] == "five_hour" and q["pct"] == 20.0 and q["reset"], q
    assert set(q["windows"]) == {"five_hour", "seven_day"}
    q = appmod.quota_from_event({"type": "rate_limit_event", "rate_limit_info": {"utilization": 0.5, "resetsAt": 1}})
    assert q["pct"] == 50.0, q
    q = appmod.quota_from_event(CODEX_RL)
    assert q["pct"] == 3.0 and q["window"] == "300m" and q["reset"], q
    for p in ({"type": "turn.completed", "usage": {"input_tokens": 5}}, {"type": "assistant"}, "text", None, [1]):
        assert appmod.quota_from_event(p) is None, p
    print("parse: claude rate_limit_event (tightest unified window, 80% used -> 20% left) and top-level form; "
          "codex rate_limits anywhere in the line (97% used -> 3%); token-count / other lines -> none")


def test_levels() -> None:
    v = appmod.usage_view
    past, fut = appmod.now(-60), appmod.now(3600)
    assert v({"adapter": "x"})["level"] == "none" and not v({"adapter": "x"})["blocked"]
    assert v({"adapter": "x", "manual_pct": 50, "manual_at": appmod.now()})["level"] == "ok"
    assert v({"adapter": "x", "manual_pct": 14.9, "manual_at": appmod.now()})["level"] == "warn"
    r = v({"adapter": "x", "manual_pct": 4.9, "manual_at": appmod.now()})
    assert r["level"] == "red" and r["blocked"] and r["source"] == "manual"
    r = v({"adapter": "x", "auto_pct": 3, "auto_reset": past, "auto_at": appmod.now(-7200)})
    assert r["level"] == "red" and not r["blocked"] and r["reset_passed"], r  # window already reset
    r = v({"adapter": "x", "auto_pct": 3, "auto_reset": fut, "auto_at": appmod.now()})
    assert r["blocked"] and r["source"] == "auto"
    # newer wins: typed after auto -> typed; auto after typed -> auto
    r = v({"adapter": "x", "auto_pct": 80, "auto_at": appmod.now(-10), "manual_pct": 3, "manual_at": appmod.now()})
    assert r["source"] == "manual" and r["blocked"]
    r = v({"adapter": "x", "auto_pct": 80, "auto_at": appmod.now(), "manual_pct": 3, "manual_at": appmod.now(-10)})
    assert r["source"] == "auto" and not r["blocked"]
    r = v({"adapter": "x", "manual_pct": 60, "manual_at": appmod.now(-25 * 3600)})
    assert r["stale"] and r["level"] == "ok"
    r = v({"adapter": "x", "manual_pct": 2, "manual_at": appmod.now(-25 * 3600)})
    assert r["stale"] and r["blocked"]  # an old red number still blocks until someone updates it
    print("levels: none/ok/warn(<15)/red(<5); red blocks unless its reset time has passed; newer of auto/typed "
          "wins; >24h -> stale (red still blocks)")


def test_migration() -> None:
    path = TMP / "old.db"
    old = sqlite3.connect(path)
    old.executescript(appmod.SCHEMA)
    for wid, host, ts in (("hb:w2", "hb", "2026-01-02"), ("ha:w1", "ha", "2026-01-01"), ("hb:w1", "hb", "2026-01-01")):
        old.execute("INSERT INTO workers(id, name, host, adapters, created_at) VALUES(?,?,?,?,?)",
                    (wid, wid.split(":")[1], host, "[]", ts))
    old.execute("INSERT INTO tasks(id, title, prompt, status, adapter, worker_id, created_at) VALUES(?,?,?,?,?,?,?)",
                ("t_q1", "q", "p", "succeeded", "claude_code", "hb:w2", "2026-01-03"))
    for i, util in enumerate((0.10, 0.80)):  # the later one wins
        old.execute("INSERT INTO events(task_id, ts, kind, payload) VALUES(?,?,?,?)",
                    ("t_q1", f"2026-01-03T00:00:0{i}.000000Z", "stdout", json.dumps(
                        {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
                            "five_hour": {"utilization": util, "resetsAt": 1797007200}}}})))
    old.commit()
    old.close()
    d = appmod.DB(str(path))
    got = {r["worker_id"]: r["wnum"] for r in d.all("SELECT worker_id, wnum FROM worker_meta")}
    assert got == {"ha:w1": 1, "hb:w1": 1, "hb:w2": 2}, got
    ecols = {r["name"] for r in d.all("PRAGMA table_info(enroll_codes)")}
    assert {"num", "note"} <= ecols
    q = d.all("SELECT host, adapter, auto_pct, auto_at FROM adapter_usage")
    assert q == [{"host": "hb", "adapter": "claude_code", "auto_pct": 20.0, "auto_at": "2026-01-03T00:00:01.000000Z"}], q
    appmod.DB(str(path))
    print("migration: existing workers get W numbers per host by created_at; enroll_codes gains num/note; "
          "latest stored rate_limit_event per machine+adapter backfilled as auto quota (with its own time); "
          "second open no-op")


def main() -> None:
    test_parse()
    test_levels()
    test_migration()
    with TestClient(appmod.app) as c:
        def add(name, host, adapters=("claude_code", "codex"), num=None, note=None):
            body = {k: v for k, v in (("num", num), ("note", note)) if v is not None}
            r = c.post("/v1/enroll", headers=KEY, json=body)
            assert r.status_code == 201, r.text
            tok = c.post("/w/enroll", json={"code": r.json()["code"], "name": name, "host": host}).json()["worker_token"]
            r = c.post("/w/register", headers=bearer(tok),
                       json={"name": name, "host": host, "adapters": list(adapters), "max_concurrency": 10})
            return r.json()["worker_id"], tok

        def lease(w):
            return c.post("/w/lease?wait=0", headers=bearer(w[1]), json={"worker_id": w[0]}).json()["task"]

        def submit(**kw):
            r = c.post("/v1/tasks", headers=KEY, json={"prompt": "x"} | kw)
            assert r.status_code == 201, r.text
            return r.json()["id"]

        def workers():
            return {w["id"]: w for w in c.get("/v1/workers", headers=KEY).json()["workers"]}

        # ---- numbers, notes, W numbers, labels
        a1 = add("w1", "mac-a", adapters=("codex",), num=1, note=f"{1:d}#机 远程共享 Mac")
        a2 = add("w2", "mac-a", adapters=("codex",))
        b1 = add("w1", "box-b", adapters=("codex",))
        z1 = add("w1", "zeta", adapters=("claude_code",), num=0)
        ws = workers()
        assert (ws[a1[0]]["num"], ws[a1[0]]["note"], ws[a1[0]]["wnum"]) == (1, f"{1:d}#机 远程共享 Mac", 1)
        assert ws[a2[0]]["wnum"] == 2 and ws[a2[0]]["worker_label"] == f"{1:d}#机 W2"
        assert ws[b1[0]]["worker_label"] == "未编号 W1" and ws[b1[0]]["num"] is None
        assert list(ws) == [z1[0], a1[0], a2[0], b1[0]], list(ws)  # 示例工位, 示例工位 W1, 示例工位 W2, unnumbered last
        print("enroll with 编号: the machine gets num/note on enroll; W1/W2 per machine in join order; "
              f"labels '{1:d}#机 W2' / '未编号 W1'; /v1/workers sorted by number")

        r = c.post("/v1/enroll", headers=KEY, json={"num": 1})
        assert r.status_code == 409 and r.json()["error_code"] == "NUM_TAKEN"
        r = c.patch("/v1/machines/box-b", headers=KEY, json={"num": 1})
        assert r.status_code == 409
        r = c.patch("/v1/machines/box-b", headers=KEY, json={"num": -1})
        assert r.status_code == 400
        r = c.patch("/v1/machines/box-b", headers=KEY, json={"num": 2, "note": f"{2:d}#机 mini PC"})
        assert r.status_code == 200 and r.json()["num"] == 2, r.text
        r = c.patch("/v1/machines/box-b", headers=KEY, json={"note": "mini PC"})  # num kept
        assert r.json() | {"updated_at": None} == {"host": "box-b", "num": 2, "note": "mini PC", "updated_at": None}
        assert c.patch("/v1/machines/box-b", json={"num": 3}).status_code == 401
        assert workers()[b1[0]]["worker_label"] == f"{2:d}#机 W1"
        m = c.get("/v1/machines", headers=KEY).json()["machines"]
        assert [x["host"] for x in m] == ["zeta", "mac-a", "box-b"], m
        print("machines: PATCH num/note (only fields sent change), taken 409, bad 400, no key 401, "
              "enroll code with a taken number 409; label follows the number")

        assert c.patch(f"/v1/workers/{a2[0]}", headers=KEY, json={"wnum": 1}).status_code == 409
        assert c.patch("/v1/workers/nope:x", headers=KEY, json={"wnum": 3}).status_code == 404
        r = c.patch(f"/v1/workers/{a2[0]}", headers=KEY, json={"wnum": 5})
        assert r.status_code == 200 and r.json()["worker_label"] == f"{1:d}#机 W5"
        c.patch(f"/v1/workers/{a2[0]}", headers=KEY, json={"wnum": 2})
        print("workers: PATCH wnum, taken on the same machine 409, unknown 404")

        # ---- worker_label on a task everywhere it shows
        tid = submit(adapter="claude_code", title="label check")
        assert lease(z1)["id"] == tid
        assert c.get(f"/v1/tasks/{tid}", headers=KEY).json()["worker_label"] == f"{0:d}#机 W1"
        lst = {t["id"]: t for t in c.get("/v1/tasks", headers=KEY).json()["tasks"]}
        assert lst[tid]["worker_label"] == f"{0:d}#机 W1" and lst[tid]["worker_id"] == z1[0]
        assert workers()[z1[0]]["running_tasks"][0]["worker_label"] == f"{0:d}#机 W1"
        ev = c.get(f"/v1/tasks/{tid}/events/recent", headers=KEY).json()["events"]
        assert any(e["payload"].get("worker_label") == f"{0:d}#机 W1" for e in ev if isinstance(e["payload"], dict)), ev
        # automatic quota from the worker's own stream (claude rate_limit_event)
        r = c.post(f"/w/tasks/{tid}/events", headers=bearer(z1[1]),
                   json={"worker_id": z1[0], "events": [{"kind": "stdout", "payload": CLAUDE_RL}]})
        assert r.status_code == 200, r.text
        r = c.post(f"/w/tasks/{tid}/complete", headers=bearer(z1[1]),
                   json={"worker_id": z1[0], "status": "succeeded", "result": {"final_text": "ok"}})
        assert r.status_code == 200, r.text
        res = appmod.op_result(tid)  # what MCP get_task_result returns
        assert res["worker_label"] == f"{0:d}#机 W1" and res["worker_id"] == z1[0], res
        assert appmod.op_status(tid)["worker_label"] == f"{0:d}#机 W1"
        u = {x["adapter"]: x for x in workers()[z1[0]]["usage"]}["claude_code"]
        assert u["source"] == "auto" and u["pct"] == 20.0 and u["level"] == "ok" and u["window"] == "five_hour", u
        print("worker_label: task detail, /v1/tasks, running_tasks, event payloads, MCP get_task_result/status "
              "(worker_id unchanged); claude rate_limit_event in posted events -> auto quota 20% (five_hour)")

        # ---- usage modes + manual quota; no secrets
        r = c.put("/v1/usage/mac-a/codex", headers=KEY, json={"mode": "subscription", "account_note": "ChatGPT Pro"})
        assert r.status_code == 200 and r.json()["mode_label"] == "订阅" and r.json()["source"] is None, r.text
        assert c.put("/v1/usage/mac-a/codex", headers=KEY, json={"mode": "free"}).status_code == 400
        assert c.put("/v1/usage/mac-a/codex", headers=KEY, json={"manual_pct": 101}).status_code == 400
        for bad in ("sk-abc123", "my api key", "token xyz", "密码 123"):
            r = c.put("/v1/usage/mac-a/codex", headers=KEY, json={"account_note": bad})
            assert r.status_code == 400 and r.json()["error_code"] == "NO_SECRETS", bad
        assert c.put("/v1/usage/mac-a/codex", json={"mode": "api"}).status_code == 401
        cols = {r["name"] for r in appmod.db.all("PRAGMA table_info(adapter_usage)")}
        assert not {c_ for c_ in cols if "key" in c_ or "secret" in c_ or "password" in c_}, cols
        print("usage: mode subscription/api/relay + account note (names only: sk-/key/token/密码 refused 400), "
              "bad mode/pct 400, no key 401; table has no key/secret column")

        # ---- quota-blocked scheduling: hand-typed 3% on mac-a codex -> no new codex tasks there
        r = c.put("/v1/usage/mac-a/codex", headers=KEY, json={"manual_pct": 3})
        assert r.json()["blocked"] and r.json()["source"] == "manual" and r.json()["level"] == "red", r.text
        t1 = submit(adapter="codex", title="quota")
        assert lease(a1) is None and lease(a2) is None
        assert lease(b1)["id"] == t1  # the other machine still takes codex work
        c.post(f"/w/tasks/{t1}/complete", headers=bearer(b1[1]), json={"worker_id": b1[0], "status": "succeeded"})
        # only machine with codex left is blocked: the task waits, flagged with the reason
        c.put("/v1/usage/box-b/codex", headers=KEY, json={"manual_pct": 4.9})
        t2 = submit(adapter="codex", title="quota wait")
        assert lease(a1) is None and lease(b1) is None
        row = {t["id"]: t for t in c.get("/v1/tasks", headers=KEY).json()["tasks"]}[t2]
        assert row["no_executor"] and row["no_executor_reason"] == "QUOTA", row
        t3 = submit(adapter="gemini", title="nobody")
        row = {t["id"]: t for t in c.get("/v1/tasks", headers=KEY).json()["tasks"]}[t3]
        assert row["no_executor_reason"] == "NO_ADAPTER", row
        c.post(f"/v1/tasks/{t3}/cancel", headers=KEY)
        # any-adapter task: mac-a falls back to nothing (codex is its only adapter)
        t4 = submit(title="any")
        assert lease(a2) is None
        # warn (10%) still dispatches; raising the number unblocks
        c.put("/v1/usage/mac-a/codex", headers=KEY, json={"manual_pct": 10})
        got = {lease(a1)["id"], lease(a2)["id"]}
        assert got == {t2, t4}, got
        print(f"scheduling: codex typed 3% on {1:d}#机 -> its W1/W2 lease nothing, {2:d}#机 takes the codex task; "
              "both red -> task waits with no_executor_reason=QUOTA (NO_ADAPTER when nobody has it); "
              "10% (yellow) -> dispatched again")

        # auto red from codex rate_limits, reset in the future -> blocked; typed value afterwards wins
        t5 = submit(adapter="claude_code", title="auto red")
        assert lease(z1)["id"] == t5
        c.post(f"/w/tasks/{t5}/events", headers=bearer(z1[1]), json={"worker_id": z1[0], "events": [
            {"kind": "stdout", "payload": {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
                "five_hour": {"utilization": 0.99, "resetsAt": int(time.time()) + 3600}}}}}]})
        c.post(f"/w/tasks/{t5}/complete", headers=bearer(z1[1]), json={"worker_id": z1[0], "status": "succeeded"})
        t6 = submit(adapter="claude_code", title="after auto red")
        assert lease(z1) is None
        u = {x["adapter"]: x for x in workers()[z1[0]]["usage"]}["claude_code"]
        assert u["blocked"] and u["source"] == "auto" and u["pct"] == 1.0, u
        c.put("/v1/usage/zeta/claude_code", headers=KEY, json={"manual_pct": 70})
        assert lease(z1)["id"] == t6
        print(f"auto red (claude 99% used, reset ahead) -> no new claude tasks on {0:d}#机; typing 70% later unblocks")

        # ---- overview stats
        s = c.get("/v1/stats", headers=KEY).json()
        assert s["running"] == 3 and s["queued"] == 0 and s["done_since"] == 3, s
        assert c.get("/v1/stats").status_code == 401
        print(f"stats: running {s['running']}, queued {s['queued']}, finished ok since 24h {s['done_since']}")

        # ---- label survives uninstall (worker row gone, old tasks still say which machine)
        c.post("/w/deregister", headers=bearer(b1[1]), json={"worker_id": b1[0]})
        assert b1[0] not in workers()
        assert c.get(f"/v1/tasks/{t1}", headers=KEY).json()["worker_label"] == f"{2:d}#机 W1"
        b2 = add("w9", "box-b", adapters=("codex",))
        assert workers()[b2[0]]["worker_label"] == f"{2:d}#机 W2"
        print("uninstall: old tasks keep their label; the next worker on that machine gets W2")

        # ---- rename: display only
        html = c.get("/admin").text
        assert "<title>ROAN OS · 企业私有 Agent 算力池</title>" in html   # an earlier change title
        assert '<div class="brand brandIn"><b class="wordmark">ROAN OS</b>' in html   # an earlier change signed-in bar
        assert "Agent Runtime" not in html
        # the four overview cards became one stats line 在线 n/m · 在跑 · 排队 · 今日完成
        for s_ in ("worker_label", "换 Key", '["在线", ', 'scoped("在跑", ', 'scoped("排队", ', 'scoped("今日完成", ', "编号"):
            assert s_ in html, s_
    from common import version
    assert version.USER_AGENT == f"agent-runtime/{version.VERSION}", version.USER_AGENT
    for f in ("worker/main.py", "ar.py", "deploy/install-worker.sh"):
        assert "USER_AGENT" in (ROOT / f).read_text(), f
    assert "Roan" not in (ROOT / "common" / "version.py").read_text()
    readme = (ROOT / "README.md").read_text()
    assert readme.startswith("# ROAN OS · 企业私有 Agent 算力池\nROAN OS · Private Agent Compute Pool")
    assert (ROOT / "deploy" / "INSTALL.md").read_text().startswith("# ROAN OS · 企业私有 Agent 算力池")
    print("rename: /admin title + header + login say ROAN OS · 企业私有 Agent 算力池 / ROAN OS · Private Agent Compute Pool; "
          "README and INSTALL.md headers too; User-Agent still agent-runtime/<version>")
    print("example-change labels/quota test: ok")


if __name__ == "__main__":
    main()
