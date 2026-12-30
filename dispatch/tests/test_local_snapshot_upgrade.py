"""Rollout off: no local file work in normal dispatch, and no old row changes on restart."""
import asyncio
import hashlib
import json
from contextlib import nullcontext
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta
from uuid import UUID
from itertools import count

import pytest
from fastapi.testclient import TestClient

from server import app as s


def test_default_off_ordinary_submit_continue_and_lease(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-legacy-key")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-legacy-worker")
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "legacy-site")
    monkeypatch.setattr(s, "package_info", lambda: {})
    clock = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(s, "now", lambda offset=0: s.utc_text(clock + timedelta(seconds=offset)))
    ids = count(1)
    monkeypatch.setattr(s.uuid, "uuid4", lambda: UUID(int=next(ids) << 64))
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "legacy.db")))
    admin = {"Authorization": "Bearer test-legacy-key"}
    worker = {"Authorization": "Bearer test-legacy-worker"}
    c = TestClient(s.app, headers=admin)
    try:
        assert not s.get_local_snapshot_settings().enabled
        wid = c.post("/w/register", headers=worker, json=dict(host="old", name="test", adapters=["codex"],
                     features=["slots", "prep", "attachments"], max_concurrency=1)).json()["worker_id"]

        def unexpected(*args, **kwargs):
            pytest.fail("ordinary task entered local snapshot handling")

        for module, name in ((s, "validate_local_snapshot"), (s.local_snapshot_settings, "read"),
                             (s.local_projects, "context"), (s.snapshot_attachments, "input_id"),
                             (s, "storage")):
            monkeypatch.setattr(module, name, unexpected)

        # Raw response bodies captured from fcc29f83e1 with the same clock, UUIDs and requests.
        # No JSON parsing, field omission or sorting before comparison.
        baseline = iter([
            "07005aa023b434636dc0ece69884fad389b29550a9a39b26e63ee6975a2253ed",  # /v1/tasks
            "237dcb9bc277e4093042fea8c065e44f83230b88cf28642bd77b683904c935b1",  # /w/lease
            "4062edaf750fb8074e7e83e0c9028c94e32468a8b6f1614774328ef045150f93",  # /w/tasks/sample_task/complete
            "4112cc9403e6feb39f87d3c9c8df8948415ae6a82f74de98eabc520c196f7526",  # /v1/tasks/sample_task
            "f57b6c9b1124ecc45446711bd3b7504f1e4d48a1eea30fdc9e5479f846759edd",  # /v1/tasks
            "4a1faf907600741ea550b56ccebdd183fcd16b305550e6eda366ae372362d7ae",  # /v1/tasks/sample_task/result
            "ecf57d285790e1ef9597feae20e20e213cd23f6f1d98a043a037be72bfdf853a",  # /v1/stats/usage
            "f8a2603808f140834d988f620dc7cbf164e5d667ceb4ba9a0e81dc42cb58fd6f",  # /w/tasks/cleanup
            "b2d6dcabe1697a283d7f7efe8b81af06630010828fd2e815cf55b9c7e1706e86",  # /v1/tasks
            "94d7daf0145d8ce1a28f34d8580f0261937bc46c1e86ebd8a2da24d53461b6d9",  # /w/lease
        ])

        def same(response):
            assert response.is_success, response.text
            assert hashlib.sha256(response.content).hexdigest() == next(baseline), response.request.url.path
            return response.json()

        def post(path, body, budget, headers=admin):
            statements = []
            s.db.conn._c.set_trace_callback(statements.append)
            try:
                response = c.post(path, headers=headers, json=body)
            finally:
                s.db.conn._c.set_trace_callback(None)
            assert response.is_success, response.text
            # fcc29f83e1: count statements rather than elapsed time on a shared host.
            assert len(statements) <= budget, (path, len(statements))
            assert not any("local-snapshot:" in q or "local_project_turns" in q for q in statements)
            assert "local_snapshot" not in response.text
            return same(response)

        root = post("/v1/tasks", dict(prompt="普通任务", task_type="coding", adapter="codex",
                                      idempotency_key="old-submit"), 64)
        job = post("/w/lease?wait=0", dict(worker_id=wid), 86, worker)["task"]
        assert job["id"] == root["id"] and job["adapter"] == "codex" and job["prompt"].endswith("普通任务")
        same(c.post(f"/w/tasks/{job['id']}/complete", headers=worker, json=dict(worker_id=wid,
               status="succeeded", result={"final_text": "旧数据"}, native_session_id="legacy-native")))
        same(c.get("/v1/tasks/" + root["id"]))
        same(c.get("/v1/tasks"))
        same(c.get("/v1/tasks/" + root["id"] + "/result"))
        same(c.get("/v1/stats/usage?days=0"))
        same(c.post("/w/tasks/cleanup", headers=worker, json=dict(worker_id=wid, ids=[root["id"]])))
        step = post("/v1/tasks", dict(prompt="普通续单", continue_from=root["id"], idempotency_key="old-follow"), 110)
        assert step["continued_from"] == root["id"]
        resumed = post("/w/lease?wait=0", dict(worker_id=wid), 118, worker)["task"]
        assert resumed["id"] == step["id"] and resumed["native_session_id"] == "legacy-native"
        assert next(baseline, None) is None
        assert resumed["prompt"].endswith("普通续单")
    finally:
        c.close()
        s.db.conn.close()


def test_legacy_append_digest():
    body = s.TaskIn(prompt="next", continue_from="previous", append_if_active=True)
    old = body.model_dump(mode="json", exclude={"source", "submitter", "client", "client_app",
                                               "web_user", "created_by", "idempotency_key", "local_snapshot"})
    assert s.task_append._digest(body) == hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()


def test_upgrade_and_restart_preserve_legacy_rows(tmp_path, monkeypatch):
    path = tmp_path / "upgrade.db"
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(path))
    monkeypatch.setenv("AGENT_RUNTIME_INITIAL_ADMINS", "")
    monkeypatch.setattr(s, "db", None)
    monkeypatch.setattr(s.mcp_server.session_manager, "run", nullcontext)
    monkeypatch.setattr(s, "http_server", SimpleNamespace(started=False, should_exit=False))
    def schema():
        return {r["name"]: r["sql"] for r in s.db.all("SELECT name,sql FROM sqlite_master WHERE type='table'")}

    # Simulate the previous schema, including all ordinary scheduler tables.
    with monkeypatch.context() as old:
        old.setattr(s.local_projects, "SCHEMA", "")
        s.init_db()
        s.db.run("""INSERT INTO tasks(id,kind,project,status,prompt,title,created_at,idempotency_key)
                    VALUES('old','run','default','queued','旧提示词','历史任务',?,'existing')""", s.now())
        s.db.event("old", "queued", {"source": "api"})
        s.db.run("INSERT INTO meta VALUES('custom','keep')")
        task = s.db.one("SELECT * FROM tasks WHERE id='old'")
        assert "local_snapshot" not in task
        before = schema()
        events = s.db.all("SELECT * FROM events")
        meta = s.db.all("SELECT * FROM meta ORDER BY key")
        s.db.conn.close()

    async def start():
        async with s.lifespan(s.app):
            assert await s.healthz() == {"ok": True}
            after = schema()
            assert after.keys() - before.keys() == {"local_snapshot_tasks", "local_project_turns"}
            assert all(after[k] == sql for k, sql in before.items())
            assert s.db.one("SELECT * FROM tasks WHERE id='old'") == task
            assert s.db.all("SELECT * FROM local_snapshot_tasks") == []
            assert s.db.all("SELECT * FROM events") == events
            assert s.db.all("SELECT * FROM meta ORDER BY key") == meta
            assert s.db.all("SELECT * FROM local_project_turns") == []
            assert not s.get_local_snapshot_settings().enabled
            assert s.db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        s.db.conn.close()

    asyncio.run(start())
    asyncio.run(start())
