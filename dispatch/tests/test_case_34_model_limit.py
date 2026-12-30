"""an earlier change. Exercise the real CLI adapter with a local stand-in and no network."""
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from worker import probe
from worker.main import Worker

LIMIT = "You've hit your Fable limit · resets Dec 17, 3am (America/Los_Angeles). Switch to another model to continue."
DETAIL = {"model": "fable", "resets_at": "Dec 17, 3am (America/Los_Angeles)"}
ACCOUNT = "You've hit your limit · resets 11pm"
CLAUDE = "claude_code"


async def run_cli(coro):
    # Some sandboxes drop the asyncio child watcher's wakeup. Poll with a bounded deadline.
    task = asyncio.create_task(coro)
    for _ in range(200):
        done, _ = await asyncio.wait([task], timeout=0.05)
        if done:
            return task.result()
    pytest.fail("fake CLI did not finish within 10 seconds")


@pytest.fixture
def cli(tmp_path, monkeypatch):
    exe = tmp_path / "fake-claude"
    calls = tmp_path / "calls"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", str(exe))
    monkeypatch.delenv("AGENT_RUNTIME_CLAUDE_FALLBACK_MODELS", raising=False)
    monkeypatch.setenv("LIMITED", "fable")
    exe.write_text(f"#!{sys.executable}\n" + f"limit={LIMIT!r}\naccount={ACCOUNT!r}\ncalls={str(calls)!r}\n" + '''
import json, os, sys
sys.stdin.read()
model = sys.argv[sys.argv.index("--model")+1] if "--model" in sys.argv else "fable"
with open(calls, "a") as f:
    print(model, file=f)
print(json.dumps(dict(type="system", model=model)))
limited = os.environ["LIMITED"]
bad = limited == "account" or model in limited.split(",")
if bad:
    print(json.dumps(dict(type="rate_limit_event", rate_limit_info=dict(status="rejected", utilization=1))))
text = account if limited == "account" else limit.replace("Fable", model.title())
print(json.dumps(dict(type="result", result=text if bad else "ok", is_error=bad)))
sys.exit(int(bad))
''')
    exe.chmod(0o700)
    return calls


def test_scope(cli):
    assert probe.classify(CLAUDE, [], LIMIT, 1)["model_limited"] == DETAIL
    assert probe.classify(CLAUDE, [ACCOUNT], "", 1)["health"] == "quota"
    assert probe.classify(CLAUDE, ["Switch to another model"], "", 1)["health"] != "quota"
    assert probe.classify(CLAUDE, [json.dumps(dict(type="result", result=LIMIT))], "", 0)["health"] == "ok"


@pytest.mark.parametrize("limited,expected,health", [
    ("fable", ["fable", "opus"], "ok"),
    ("fable,opus", ["fable", "opus", "sonnet"], "ok"),
    ("fable,opus,sonnet", ["fable", "opus", "sonnet"], "quota"),
    ("account", ["fable"], "quota"),
])
def test_probe(cli, monkeypatch, limited, expected, health):
    monkeypatch.setenv("LIMITED", limited)
    report = asyncio.run(run_cli(probe.probe(CLAUDE)))
    assert cli.read_text().splitlines() == expected
    assert report["health"] == health
    if health == "ok":
        assert report["active_model"] == expected[-1]
        assert report["model_limited"] == DETAIL
        assert "quota" not in report


@pytest.mark.parametrize("limited,models,expected,status", [
    ("fable", "opus,sonnet", ["fable", "opus"], "succeeded"),
    ("fable", "fable,sonnet", ["fable", "sonnet"], "succeeded"),
    ("fable,opus", "opus,sonnet", ["fable", "opus"], "failed"),
    ("account", "opus,sonnet", ["fable"], "failed"),
])
def test_task(cli, monkeypatch, limited, models, expected, status):
    monkeypatch.setenv("LIMITED", limited)
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_FALLBACK_MODELS", models)
    worker = Worker.__new__(Worker)
    posts = {}

    async def post(path, body):
        posts[path.split("/")[-1]] = body
        return SimpleNamespace(status_code=200)

    worker.__dict__.update(work_root=cli.parent, worker_id="w", live_adapters={}, stopping=False,
                           busy_dirs=set(), retrying={}, adapters=[CLAUDE], procs=Mock(), post=post, claude_fallback=None)
    asyncio.run(run_cli(worker.run_task(dict(id="test", adapter=CLAUDE, prompt="test"))))
    assert cli.read_text().splitlines() == expected
    body = posts["complete"]
    assert body["status"] == status
    assert body["result"]["model"] == expected[-1]
    if limited != "account":
        assert body["result"]["model_limited"] == DETAIL
        assert any(e["payload"].get("model_limited") == DETAIL for e in posts["events"]["events"])


def test_uncertain_candidate(cli, monkeypatch):
    from unittest.mock import AsyncMock
    attempts = AsyncMock(side_effect=[{"health": "error", "model_limited": DETAIL},
                                      {"health": "timeout"}, {"health": "model"}])
    monkeypatch.setattr(probe, "_probe_once", attempts)
    assert asyncio.run(probe.probe(CLAUDE))["health"] == "timeout"


def test_server_card(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "db"))
    from server import app
    assert app.quota_from_event(dict(type="rate_limit_event", rate_limit_info=dict(utilization=1),
                                     model_limited=DETAIL)) is None
    windows = {"seven_day_fable": {"utilization": 1}, "five_hour": {"utilization": 0.2}}
    assert app.quota_from_event(dict(type="rate_limit_event", rate_limit_info={"unifiedWindows": windows}))["pct"] == 80
    row = dict(adapter=CLAUDE, health="ok", health_at=app.now(), model_limited=json.dumps(DETAIL),
               active_model="opus", auto_pct=0, auto_at=app.now(-10))
    view = app.usage_view(row)
    assert not view["blocked"] and view["model_limited"] == DETAIL and view["active_model"] == "opus"
    assert app.usage_view(dict(row, manual_pct=0, manual_at=app.now()))["blocked"]
