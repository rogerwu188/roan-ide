"""EXEC-HEALTH: each executor's own probe (worker/probe.py) reported with the heartbeat; an executor that
cannot work is shown as such, gets no new tasks, and a machine with none usable shows 在线 · 无可用执行器.

  .venv/bin/python tests/test_exec_health.py

In-process only, throwaway DB; the probe parser is tested on recorded CLI output, no agent is run.
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ["AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"] = "1"
os.environ.setdefault("AGENT_RUNTIME_API_KEY", "synthetic-admin-exec-health")
os.environ.setdefault("AGENT_RUNTIME_WORKER_TOKEN", "synthetic-worker-exec-health")
ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-health-"))
os.environ["AGENT_RUNTIME_DB"] = str(TMP / "test.db")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402
from sources_util import previous_order  # noqa: E402
from worker.probe import classify  # noqa: E402

KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
J = json.dumps


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def test_classify() -> None:
    ok = [J({"type": "system", "subtype": "init"}),
          J({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "utilization": 0.4, "resetsAt": 1}}),
          J({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})]
    r = classify("claude_code", ok, "", 0)
    assert r["health"] == "ok" and r["quota"]["type"] == "rate_limit_event", r
    rej = [J({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1797116400}}),
           J({"type": "result", "subtype": "success", "is_error": True, "result": "Claude AI usage limit reached|1797116400"})]
    assert classify("claude_code", rej, "", 1)["health"] == "quota"
    assert classify("claude_code", [J({"type": "result", "is_error": True, "result": "You've hit your limit · resets 11pm"})],
                    "", 1)["health"] == "quota"
    assert classify("claude_code", [], "Invalid API key · Please run /login", 1)["health"] == "auth"
    assert classify("codex", [J({"type": "thread.started"}), J({"type": "turn.completed"})], "", 0)["health"] == "ok"
    assert classify("codex", [J({"type": "error", "message": "You've hit your usage limit. Try again later."})],
                    "", 1)["health"] == "quota"
    assert classify("codex", [], "Error: not logged in. Run codex login", 1)["health"] == "auth"
    e = classify("codex", [], "segfault somewhere\n", 139)
    assert e["health"] == "error" and e["health_reason"] == "segfault somewhere", e
    print("probe parser: ok / quota (rejected rate-limit line, 'usage limit', 'hit your limit') / auth / error")


def main() -> None:
    test_classify()
    # This script checks the very next read after each worker heartbeat, like tests/conftest.py.
    with patch("server.page_cache.SHARING", False), TestClient(appmod.app) as c:
        def add(name, host):
            r = c.post("/v1/enroll", headers=KEY, json={})
            tok = c.post("/w/enroll", json={"code": r.json()["code"], "name": name, "host": host}).json()["worker_token"]
            r = c.post("/w/register", headers=bearer(tok),
                       json={"name": name, "host": host, "adapters": ["claude_code", "codex"], "max_concurrency": 5})
            return r.json()["worker_id"], tok

        def beat(w, usage):
            assert c.post("/w/heartbeat", headers=bearer(w[1]), json={"worker_id": w[0], "usage": usage}).status_code == 200

        def card(w):
            return next(x for x in c.get("/v1/workers", headers=KEY).json()["workers"] if x["id"] == w[0])

        def lease(w):
            return c.post("/w/lease?wait=0", headers=bearer(w[1]), json={"worker_id": w[0]}).json()["task"]

        w = add("worker", "worker")
        appmod.record_auto_quota("worker", "claude_code", {"pct": 33.0, "reset": appmod.now(86400), "window": "seven_day",
                                                         "windows": {}})
        u = {x["adapter"]: x for x in card(w)["usage"]}
        assert u["claude_code"]["pct"] == 33.0 and u["claude_code"]["usable"] and not card(w)["no_usable_executor"]
        # an old worker that never probes: unchanged (no health, usable)
        assert u["claude_code"]["health"] is None and not u["claude_code"]["blocked"]

        beat(w, {"claude_code": {"health": "quota", "health_reason": "额度用尽 sk-abcdefghijklmnopqrstuvwxyz123"},
                 "codex": {"health": "ok"}})
        u = {x["adapter"]: x for x in card(w)["usage"]}
        cc = u["claude_code"]
        assert cc["health"] == "quota" and cc["health_label"] == "额度已用完" and cc["blocked"] and not cc["usable"], cc
        assert "sk-" not in json.dumps(cc), cc  # reasons are cleaned like any reported text
        assert u["codex"]["usable"] and not card(w)["no_usable_executor"]
        # account fields the probe did not send are left alone
        appmod.db.run("UPDATE adapter_usage SET account_auto='subscription' WHERE host='worker' AND adapter='claude_code'")
        beat(w, {"claude_code": {"health": "quota"}})
        assert appmod.db.one("SELECT account_auto FROM adapter_usage WHERE host='worker' AND adapter='claude_code'")[
            "account_auto"] == "subscription"

        def finish(tid):
            r = c.post(f"/w/tasks/{tid}/complete", headers=bearer(w[1]),
                       json={"worker_id": w[0], "status": "succeeded", "result": {"ok": True, "final_text": "ok"}})
            assert r.is_success, r.text

        named = {"prompt": "x", "adapter": "claude_code"}
        with previous_order(appmod):
            prev = c.post("/v1/tasks", headers=KEY, json=named).json()["id"]
            assert lease(w) is None
            assert c.post(f"/v1/tasks/{prev}/cancel", headers=KEY).is_success
        t1 = c.post("/v1/tasks", headers=KEY, json=named | {"source": "admin"}).json()["id"]
        current = c.post("/v1/tasks", headers=KEY, json=named).json()["id"]
        got = lease(w)
        assert (got["id"], got["adapter"]) == (current, "codex")
        finish(current)
        t2 = c.post("/v1/tasks", headers=KEY, json={"prompt": "y"}).json()["id"]
        got = lease(w)
        assert got and got["id"] == t2 and got["adapter"] == "codex", got
        assert lease(w) is None  # t1 (claude_code only) not handed out while claude_code is unusable
        c.post(f"/v1/tasks/{t1}/cancel", headers=KEY)
        finish(t2)

        beat(w, {"codex": {"health": "auth", "health_reason": "未登录或登录已失效"}})
        cw = card(w)
        assert cw["no_usable_executor"] and cw["status"] == "online", cw
        # a probe older than an hour says nothing
        appmod.db.run("UPDATE adapter_usage SET health_at=? WHERE host='worker'", appmod.now(-4000))
        assert not card(w)["no_usable_executor"]
        beat(w, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
        assert all(x["usable"] and not x["blocked"] for x in card(w)["usage"])
        html = c.get("/admin").text
        for s_ in ("在线 · 无可用执行器", "no_usable_executor", "health_label", "暂停调度"):
            assert s_ in html, s_
    main_src = (ROOT / "worker" / "main.py").read_text()
    assert "probe_loop" in main_src and "AGENT_RUNTIME_PROBE_SECONDS" in main_src
    print("server: probe results stored per host+adapter; 额度用尽/未登录 block that executor (any-task goes to the "
          "other one, a pinned task waits); all unusable -> no_usable_executor (在线 · 无可用执行器); stale after 1h; "
          "account fields untouched by health-only reports; reasons cleaned")
    print("EXEC-HEALTH test: ok")




def test_retry() -> None:
    """A timeout followed by an ok answer is reported ok (one stall does not bench the executor)."""
    import asyncio
    from worker import main as wm
    answers = iter([{"health": "timeout", "health_reason": "x"}, {"health": "ok", "health_reason": None},
                    {"health": "timeout"}, {"health": "timeout"}])

    async def fake(name):
        return next(answers)
    from unittest.mock import AsyncMock, patch
    w = wm.Worker.__new__(wm.Worker)
    w.live_adapters, w.worker_id = {}, None
    w.adapters = ["codex"]
    with (patch.object(wm.probes, "probe", fake), patch.object(wm.asyncio, "sleep", AsyncMock()),
          patch.object(wm.startup, "pressure", return_value=False)):
        assert asyncio.run(w.probe_once())["codex"]["health"] == "ok"
        assert not w.startup_blocked
        assert asyncio.run(w.probe_once())["codex"]["health"] == "timeout"
        assert w.startup_blocked == {"codex"}
    print("retry: timeout then ok -> ok; two timeouts -> timeout")


if __name__ == "__main__":
    main()
    test_retry()
