"""Synthetic CLI, worker and lease. No real executor, network, account or user settings."""
import asyncio
import json
import runpy
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import adapters
from common import config
from test_gem5_acceptance import WID, lease, register, site, submit
from worker import clean_policy, gemini, main, probe, provision, selfcheck


def row(minutes=300, left=60, group="Gemini"):
    return dict(model_group=group, window_minutes=minutes, remaining_percent=left, resets_at=2000000000)


def payload(*rows):
    return dict(account_type="subscription", plan="Google AI Pro", quotas=rows)


def cli_report(*rows):
    # Process output only. Exercise the production text/JSON decoder, never replace it.
    lines = ["Model group | Limit | Remaining | Resets at"]
    for item in rows:
        group = item["model_group"]
        limit = {300: "5-hour", 10080: "weekly"}[item["window_minutes"]]
        left = item["remaining_count"] if "remaining_count" in item else f'{item["remaining_percent"]}%'
        lines.append(f'{group} | {limit} | {left} | {item.get("resets_at", "unknown")}')
    return {"status": "SUCCESS", "response": "\n".join(lines)}


@pytest.fixture
def cli(monkeypatch, tmp_path):
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/false\n")
    exe.chmod(0o700)
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "codex, gemini")
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_BIN", str(exe))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_PERSONAL", "owner-only-v1")
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "gemini-test")
    monkeypatch.setattr(adapters, "_resolved", None)
    monkeypatch.setitem(adapters.ADAPTERS, "gemini", Fake)
    state = SimpleNamespace(version=b"agy version 1.5.22", status=0, calls=[], models=b"gemini-test   Synthetic model",
                            login=b"signed in", usage_code=0,
                            data=cli_report(row(), row(10080, 20), row(left=0, group="Claude")))

    def run(cmd, **kw):
        assert cmd[0] == str(exe)
        assert not any(k.startswith("AGENT_RUNTIME_") for k in kw["env"])
        assert kw["stdin"] == kw["stderr"] == subprocess.DEVNULL
        state.calls.append(cmd[1:])
        code, out = {("--version",): (0, state.version), ("login", "--status"): (state.status, state.login),
                     ("models",): (0, state.models), ("usage", "--json"): (state.usage_code, json.dumps(state.data).encode())}[tuple(cmd[1:])]
        return subprocess.CompletedProcess(cmd, code, out)
    monkeypatch.setattr(gemini, "run_status", run)
    monkeypatch.setattr(gemini, "time", lambda: 1900000000)
    state.opened = set()
    monkeypatch.setattr(clean_policy, "opened", lambda path: path in state.opened)
    return state


def test_default_and_registration(cli, monkeypatch):
    for key in ("AGENT_RUNTIME_CLAUDE_BIN", "AGENT_RUNTIME_CODEX_BIN", "PATH"):
        monkeypatch.setenv(key, config.get(key))
    monkeypatch.setattr(adapters, "find_program", lambda name, **kw: name)
    monkeypatch.setattr(adapters, "_interpreter", lambda path: None)
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", config.DEFAULTS["AGENT_RUNTIME_ADAPTERS"])
    assert adapters.available(["claude_code", "codex", "gemini"]) == ["claude_code", "codex"]
    assert probe.command("gemini") is None
    assert asyncio.run(probe.probe("gemini"))["health"] == "missing"
    assert not cli.calls
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "gemini")
    assert adapters.available(["gemini"]) == ["gemini"]
    monkeypatch.delitem(adapters.ADAPTERS, "gemini")
    assert not adapters.available(["gemini"])
    assert gemini.check()["health"] == "missing"
    assert not cli.calls


def test_metadata_only(cli):
    result = asyncio.run(probe.probe("gemini"))
    assert cli.calls == [["--version"], ["login", "--status"], ["models"], ["usage", "--json"]]
    assert result == {"account_type": "subscription", "active_model": "gemini-test", "health": "ok",
                      "models": ["gemini-test"],
                      "quota": {"rate_limits": {
                          "primary": {"used_percent": 40, "window_minutes": 300, "resets_at": 2000000000},
                          "secondary": {"used_percent": 80, "window_minutes": 10080, "resets_at": 2000000000}}}}
    cli.data = cli_report(row(), row(10080, 0))
    assert gemini.check()["health"] == "quota"
    cli.data = cli_report(row(), row(10080, 10))
    assert gemini.check()["health"] == "ok"


def test_count(cli):
    count = dict(model_group="Gemini", window_minutes=300, remaining_count=9)
    cli.data = cli_report(count, row(10080))
    assert list(gemini.check()["quota"]["rate_limits"]) == ["secondary"]
    count["remaining_count"] = 0
    cli.data = cli_report(count, row(10080))
    assert gemini.check()["health"] == "quota"


@pytest.mark.parametrize("data", [payload(), payload(row()), payload(row(), row()), payload(row(group="GPT")),
    payload(row(left=True), row(10080)), payload(row(left=101), row(10080)), payload(row(left=-1)),
    payload(row() | {"resets_at": 2000000000000}, row(10080)), payload(row(group="not Gemini"), row(10080)),
    {"nested": payload(row(), row(10080))}, payload(row(), row(10080)) | {"account_type": "api"},
    payload(row(), row(10080)) | {"plan": "enterprise"}, "private"])
def test_unknown(cli, data):
    cli.data = data
    report = gemini.check()
    assert report["health"] in ("error", "auth")
    assert "private" not in str(report)


def test_requirements(cli, monkeypatch):
    cli.version = b"1.5.21"
    assert gemini.check()["health"] == "missing"
    cli.version = b"Gemini CLI 2.0.0"
    assert gemini.check()["health"] == "missing"
    cli.version, cli.status = b"v1.6.0", 1
    assert gemini.check()["health"] == "auth"
    assert ["usage", "--json"] not in cli.calls
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "auto")
    assert gemini.check()["health"] == "model"
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "gemini-test")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "synthetic")
    assert gemini.check()["health"] == "auth"
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("agy", 10)
    monkeypatch.setattr(gemini, "run_status", timeout)
    assert gemini.check()["health"] == "timeout"


def test_manual_only(cli, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_BIN", "/nonexistent/agy")
    items = selfcheck.login_items({"gemini": gemini.check()})
    prov = provision.Provisioner(None, None, None)
    assert not prov.plan(items) and not prov.retry("gemini")
    assert "agy login" in prov.annotate(items)["gemini"]["install"]["hint"]
    assert not cli.calls
    args = adapters.subscription_command(["agy", "-p", '--settings={"useG1Credits":true,"x":1}'])
    assert json.loads(args[2]) == {"useG1Credits": False, "x": 1}


class Fake:
    name = "gemini"
    proc = None

    def __init__(self, emit):
        self.native_ids = set()
        self.emit = emit

    async def submit(self, prompt, cwd, resume):
        self.seen.append((prompt, resume, "AR_PROGRESS_PIPE" in self.extra_env))
        await self.emit("stdout", {"text": "synthetic"})

    async def result(self):
        return {"ok": True, "exit_code": 0, "model_limited": {"model": "gemini-test"}}


@pytest.fixture
def worker(cli, tmp_path, monkeypatch):
    w = main.Worker.__new__(main.Worker)
    w.worker_id, w.adapters, w.stopping = "local", ["gemini"], False
    w.work_root, w.busy_dirs, w.live_adapters, w.retrying = tmp_path, set(), {}, {}
    w.post = AsyncMock(return_value=SimpleNamespace(status_code=200))
    w.send_heartbeat = AsyncMock()
    w.procs = SimpleNamespace(remove=lambda tid: None)
    w.task_residue = lambda *args: None
    w.task = dict(id="t_synthetic", adapter="gemini", attempt=2, leased_at="synthetic", prompt="test",
                  native_session_id="resume", attachments=[{}], progress_proof="synthetic")
    monkeypatch.setattr(Fake, "seen", [], raising=False)
    monkeypatch.setattr(main.att, "download_inputs", lambda *args: [{"path": "attachments/demo.txt", "size": 1}])
    monkeypatch.setattr(main.prep, "unpack_archives", lambda *args: [])
    return w


@pytest.mark.parametrize("flag", [None, False, 1, "true"])
def test_reject_before_prep(worker, cli, flag):
    if flag is not None:
        worker.task[gemini.FEATURE] = flag
    del worker.work_root
    asyncio.run(worker.run_task(worker.task))
    body = worker.post.call_args.args[1]
    assert body["error_code"] == "ADAPTER_UNAVAILABLE" and body["attempt"] == 2
    assert not cli.calls and not Fake.seen


@pytest.mark.parametrize("mode", ["ok", "quota", "auth", "cancel"])
def test_lease(worker, cli, mode):
    if mode == "quota":
        cli.data = cli_report(row(left=0))
    if mode == "auth":
        cli.status = 1
    if mode == "cancel":
        worker.post.return_value.status_code = 409
    asyncio.run(worker.run_task(worker.task | {gemini.FEATURE: True}))
    path, body = worker.post.call_args.args
    if mode == "cancel":
        assert not Fake.seen and path.endswith("/events")
        return
    assert path.endswith("/complete") and body["leased_at"] == "synthetic"
    if mode == "ok":
        assert body["status"] == "succeeded" and len(Fake.seen) == 1
        assert "attachments/demo.txt" in Fake.seen[0][0] and Fake.seen[0][1:] == ("resume", True)
    else:
        assert not Fake.seen and body["error_code"] == {"quota": "QUOTA", "auth": "GEMINI_AUTH"}[mode]
        if mode == "quota":
            assert body["result"] == {"quota_limited": True, "resets_at": 2000000000}
        else:
            assert body["result"] is None
        assert worker.send_heartbeat.call_args.args[0]["usage"]["gemini"]["health"] == mode


def test_register_capability_independent_of_opt_in(worker, cli, monkeypatch):
    w = worker
    w.adapters = ["codex"]
    w.name = w.host = w.url = "synthetic"
    w.max_concurrency = w.local_concurrency = 1
    w.code_report = w.runtime_report = w.onboard_report = dict
    w.machine_report = AsyncMock(return_value={})
    w.post.return_value = SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                         json=lambda: {"worker_id": "local"})
    w.note_package = w.note_slots = w.note_onboard = lambda reply: None
    w.backoff = SimpleNamespace(reset=lambda: None)
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "codex")
    asyncio.run(w.register())
    body = w.post.call_args.args[1]
    assert gemini.FEATURE in body["features"] and body["adapters"] == ["codex"]
    assert not cli.calls


def test_recheck_after_good_probe(worker, cli):
    worker.capabilities = {"items": {"codex": {"ok": True}}}
    assert asyncio.run(worker.probe_once())["gemini"]["health"] == "ok"
    cli.data = cli_report(row(), row(10080, 0))
    asyncio.run(worker.run_task(worker.task | {gemini.FEATURE: True}))
    assert not Fake.seen and cli.calls.count(["usage", "--json"]) == 2
    assert asyncio.run(worker.probe_once())["gemini"]["health"] == "quota"
    cli.data = cli_report(row(), row(10080))
    assert asyncio.run(worker.probe_once())["gemini"]["health"] == "ok"
    assert worker.capabilities["items"]["codex"] == {"ok": True}


def test_settings():
    for args in (["agy", "-p"], ["agy", "--settings", "{}", "-p"]):
        cmd = adapters.subscription_command(args)
        assert cmd[1] == "--settings" and json.loads(cmd[2]) == {"useG1Credits": False}
        assert cmd[3:] == ["-p"]
    with pytest.raises(ValueError):
        adapters.subscription_command(["agy", "--settings", "{}", "--settings={}"])


def test_gem1_command_contract(cli, monkeypatch):
    class Stub:
        def command(self, workdir, resume):
            return ["agy", "--model", "gemini-test", "--conversation", resume, "-p"]

    monkeypatch.setitem(sys.modules, "adapters.gemini", SimpleNamespace(GeminiAdapter=Stub))
    registry = runpy.run_path(adapters.__file__)["ADAPTERS"]
    args = registry["gemini"]().command(".", "resume")
    assert json.loads(args[2]) == {"useG1Credits": False}
    assert args[3:] == ["--model", "gemini-test", "--conversation", "resume", "-p"]
    assert args[0] == config.get("AGENT_RUNTIME_GEMINI_BIN")
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "gemini-other")
    with pytest.raises(ValueError):
        registry["gemini"]().command(".", "resume")


def test_invalid_model_not_offered(cli, monkeypatch):
    monkeypatch.setattr(adapters, "resolve_programs", lambda: {"gemini": "agy"})
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "")
    assert adapters.available(["gemini"]) == []
    assert gemini.check()["health"] == "model" and not cli.calls


def test_changed_lease_after_prep(worker, cli, monkeypatch):
    worker.task[gemini.FEATURE] = True

    async def changed(name):
        worker.task.pop(gemini.FEATURE)
        return {"health": "ok"}

    monkeypatch.setattr(probe, "probe", changed)
    asyncio.run(worker.run_task(worker.task))
    assert not Fake.seen and worker.post.call_args.args[1]["error_code"] == "ADAPTER_UNAVAILABLE"


@pytest.mark.parametrize("models", [b"gemini-test-x  Gemini", b"other gemini-test", b""])
def test_real_model_column_only(cli, models):
    cli.models = models
    assert gemini.check()["health"] == "model"
    assert cli.calls[-1] == ["models"]


@pytest.mark.parametrize("extra", [{}, {"plan": "Free"}, {"plan": "Google AI Pro", "account_type": "subscription"},
                                  {"account_type": "api"}, {"plan": "enterprise"}])
def test_unverified_is_not_entitlement(cli, extra):
    data = {"quotas": [row(), row(10080)], **extra}
    for value in (data, {"status": "SUCCESS", "response": json.dumps(data), "usage": {"total_tokens": 0}}):
        cli.data = value
        result = gemini.check()
        assert result["health"] == "auth"
        assert "account_type" not in result and "quota" not in result


def test_local_shape_only(cli, monkeypatch):
    monkeypatch.delitem(adapters.ADAPTERS, "gemini")
    private = "https://example.invalid/person@example.invalid"
    cli.data = {"status": "SUCCESS", "response": json.dumps({"quotas": [row() | {private: private}]}),
                "usage": {"total_tokens": 999}, private: private}
    result = gemini.diagnose()
    assert not result["supported"] and result["model_listed"] and result["signed_in"]
    assert result["envelope"] == "success" and result["response"] == "object"
    assert result["fields"]["remaining_percent"] == ["number"]
    for marker in ("http", "@", "private", "gemini-test", "2000000000", "999", "example.invalid"):
        assert marker not in json.dumps(result)
    cli.data = {"status": "SUCCESS", "response": private}
    assert gemini.diagnose()["response"] == "text"
    cli.data = {"status": "ERROR", "response": private}
    assert gemini.diagnose()["envelope"] == "unsupported"


def test_synthetic_occupancy(worker, cli):
    work = worker.work_root / worker.task["id"]
    cli.opened.add(work)
    asyncio.run(worker.run_task(worker.task | {gemini.FEATURE: True}))
    assert work.is_dir()
    cli.opened.clear()
    assert main.cleanup.remove_dir(worker.work_root, work)
    assert not work.exists()


def test_reset_count_and_unknown(cli):
    count = dict(model_group="Gemini models", window_minutes=10080, remaining_count=0)
    health, extra = gemini.windows([row(left=0), count])
    assert health == "quota" and "resets_at" not in extra
    assert "secondary" not in extra["quota"]["rate_limits"]
    count["resets_at"] = "2034-01-01T00:00:00Z"
    health, extra = gemini.windows([count, row(left=0) | {"extra": "ignored"}, row(left=0, group="Claude")])
    assert extra["resets_at"] == 2019686400 and health == "quota"


@pytest.mark.parametrize("health", ["quota", "auth"])
def test_server_completion(worker, cli, monkeypatch, site, health):
    server, client, users, headers = site
    peer = (server, client, users, {})
    register(site)
    register(peer, name="peer")
    worker.worker_id = WID
    posted = []

    async def post(path, body):
        response = client.post(path, headers=headers, json=body)
        posted.append((path, body, response.status_code))
        return response

    async def heartbeat(fields):
        return await post("/w/heartbeat", {"worker_id": WID, **fields})

    worker.post, worker.send_heartbeat = post, heartbeat
    assert asyncio.run(worker.probe_once())["gemini"]["health"] == "ok"
    tid = submit(site, worker_id=WID).json()["id"]
    task = lease(site)
    assert task["id"] == tid and task[gemini.FEATURE] is True
    cli.status = int(health == "auth")
    count = dict(model_group="Gemini", window_minutes=10080, remaining_count=0, resets_at=2019686400)
    cli.data = cli_report(count)
    asyncio.run(worker.run_task(task))
    assert not Fake.seen and all(status == 200 for _, _, status in posted)
    path, body, _ = posted[-1]
    assert path.endswith("/complete") and body["error_code"] == ("QUOTA" if health == "quota" else "GEMINI_AUTH")
    assert client.post(path, headers=headers, json=body).status_code == 409
    stored = server.get_task(tid)
    assert stored["adapter"] == "gemini" and stored["pin_worker"] == WID
    assert stored["status"] == ("queued" if health == "quota" else "failed")
    assert not server.blocked_adapters("desk") and not server.gemini_ready(server.require_worker(WID))
    assert server.gemini_ready(server.require_worker("desk:peer"))
    assert not server.db.all("SELECT * FROM repo_denials")
    assert lease(site) is None
    if health == "quota":
        u = server.gemini_usage(server.require_worker(WID))
        assert u["quota_recovery_at"].startswith("2034-01-01T00:00:00")
        assert u["pct"] is None
    # Same host, different worker. Actually take both a Gemini and a Codex lease.
    second = submit(site, worker_id="desk:peer").json()["id"]
    other = lease(peer, "desk:peer")
    assert other["id"] == second and other[gemini.FEATURE] is True
    codex = submit(site, "bob", "codex", worker_id=WID).json()["id"]
    assert lease(site)["id"] == codex
    assert client.post(f"/w/tasks/{second}/complete", headers=peer[3], json=dict(
        worker_id="desk:peer", status="succeeded", attempt=other["attempt"], leased_at=other["leased_at"])).is_success
    # Simulate a new post-skew probe, without sleeping or altering the pause record.
    clock = server.now
    offset = server.QUOTA_PROBE_SKEW_S + 2
    monkeypatch.setattr(server, "now", lambda seconds=0: clock(seconds + offset))
    cli.status, cli.data = 0, cli_report(row(), row(10080))
    state = gemini.check() | {"probed_at": server.now()}
    assert asyncio.run(heartbeat({"usage": {"gemini": state}})).is_success
    assert server.gemini_ready(server.require_worker(WID))
    assert server.get_task(codex)["status"] == "leased"
    if health == "quota":
        resumed = lease(site)
        assert resumed["id"] == tid and resumed[gemini.FEATURE] is True
        assert client.post(path, headers=headers, json=body).status_code == 409
    else:
        assert lease(site) is None


def test_missing_model_visible_without_offer(cli, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "")
    offered = ["codex", "gemini", "gemini"]
    report = gemini.initial_probe(offered)
    assert offered == ["codex"] and not cli.calls
    assert "gemini-* 型号" in selfcheck.login_items(report)["gemini"]["detail"]


def test_unverified_registration_and_zero_not_authority(cli):
    cli.data = {"status": "SUCCESS", "response": json.dumps([row(left=0), row(10080)]), "extra": True}
    offered = ["codex", "gemini"]
    report = gemini.initial_probe(offered)
    assert offered == ["codex", "gemini"] and report["gemini"]["health"] == "auth"
    assert "quota" not in report["gemini"]
    assert gemini.diagnose()["row_structure"] == "candidate"


@pytest.mark.parametrize("declaration", ["", "1", "true", "owner-only-v2"])
def test_owner_declaration_required(worker, cli, monkeypatch, declaration):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_PERSONAL", declaration)
    assert gemini.check()["health"] == "auth"
    assert not gemini.diagnose()["supported"]
    asyncio.run(worker.run_task(worker.task | {gemini.FEATURE: True}))
    assert not cli.calls and not Fake.seen
    assert worker.post.call_args.args[1]["error_code"] == "ADAPTER_UNAVAILABLE"


@pytest.mark.parametrize("metadata", [{}, {"plan_tier": "Free"}, {"plan": "Google AI Pro"}])
def test_personal_without_percentage(worker, cli, metadata):
    cli.data = {"status": "SUCCESS", "response": "Gemini models   weekly   N/A   in 1d 2h",
                "usage": {"total_tokens": 0}, **metadata}
    result = asyncio.run(worker.probe_once())["gemini"]
    assert result["health"] == "ok" and result["account_type"] == "subscription"
    assert "quota" not in result and "百分比" in result["health_reason"]
    asyncio.run(worker.run_task(worker.task | {gemini.FEATURE: True}))
    assert len(Fake.seen) == 1 and cli.calls.count(["usage", "--json"]) == 2


@pytest.mark.parametrize("metadata", [
    {"account_type": "api"}, {"plan_tier": "Enterprise"}, {"auth_mode": "service_account"},
    {"organization": "opaque"}, {"isBusiness": True}, {"source": "relay"}, {"apiKey": "synthetic"},
    {"auth": {"type": "api"}}, {"error": "denied"}, {"status": "FAILED"}, {"response": ""},
    {"response": "arbitrary Gemini report"}, {"response": "Claude | weekly | 80% | unknown"},
    {"response": "Gemini | weekly | 110% | unknown"}, {"response": "Gemini | weekly | -1 | unknown"},
    {"response": "Gemini | weekly | 80% | unknown\nquota exceeded"}, {"quota_exhausted": True},
    {"logged_in": False}, {"useG1Credits": True}, {"disabled": True},
])
def test_negative_evidence_wins(worker, cli, metadata):
    cli.data.update(metadata)
    asyncio.run(worker.run_task(worker.task | {gemini.FEATURE: True}))
    assert not Fake.seen
    report = worker.send_heartbeat.call_args.args[0]["usage"]["gemini"]
    assert report["health"] in ("auth", "quota") and "account_type" not in report


@pytest.mark.parametrize("login", [b"API key", b"Service Account", b"Workspace", b"not signed in",
                                   b'{"account_type":"enterprise"}', b'{"logged_in":false}'])
def test_login_contradiction(cli, login):
    cli.login = login
    assert gemini.check()["health"] == "auth"
    assert cli.calls[-1] == ["login", "--status"]


def test_statusline_is_not_usage(cli):
    data = {"plan_tier": "Pro", "product": "antigravity",
            "quota": {"gemini-weekly": {"remaining_fraction": 0.6, "reset_time": "2034-01-01T00:00:00Z"}}}
    for output in (data, {"status": "SUCCESS", "response": json.dumps(data)}):
        cli.data = output
        assert gemini.check()["health"] == "auth"


@pytest.mark.parametrize("initial", ["missing", "auth", "quota"])
def test_registered_unhealthy_then_heartbeat_recovers(worker, cli, initial, monkeypatch, tmp_path):
    w = worker
    w.name = w.host = w.url = "synthetic"
    w.max_concurrency = w.local_concurrency = 1
    w.code_report = w.runtime_report = w.onboard_report = dict
    w.machine_report = AsyncMock(return_value={})
    w.post.return_value = SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                         json=lambda: {"worker_id": "local"})
    w.note_package = w.note_slots = w.note_onboard = lambda reply: None
    w.backoff = SimpleNamespace(reset=lambda: None)
    monkeypatch.setenv("AGENT_RUNTIME_ADAPTERS", "gemini")
    exe = tmp_path / "agy"
    if initial == "missing":
        exe.chmod(0o600)
    if initial == "auth":
        cli.status = 1
    if initial == "quota":
        cli.data = cli_report(row(left=0), row(10080))
    w.adapters = [] if initial == "missing" else ["gemini"]
    w.last_probe = gemini.initial_probe(w.adapters)
    asyncio.run(w.register())
    body = w.post.call_args.args[1]
    assert body["adapters"] == ["gemini"] and body["usage"]["gemini"]["health"] == initial
    assert gemini.FEATURE in body["features"]
    exe.chmod(0o700)
    cli.status = 0
    cli.data = {"status": "SUCCESS", "response": "Gemini models | 5-hour | 8 | 2034-01-01T00:00:00Z"}
    result = asyncio.run(w.probe_once())["gemini"]
    assert result["health"] == "ok" and "quota" not in result
    assert w.send_heartbeat.call_args.args[0]["usage"]["gemini"] == result
    cli.usage_code = 1
    asyncio.run(w.run_task(w.task | {gemini.FEATURE: True}))
    assert not Fake.seen and w.post.call_args.args[1]["error_code"] == "GEMINI_AUTH"
    cli.usage_code = 0
    asyncio.run(w.run_task(w.task | {"id": "t_next", gemini.FEATURE: True}))
    assert len(Fake.seen) == 1 and w.post.call_args.args[1]["status"] == "succeeded"


def test_local_diagnostics_distinguish_setup_login_and_usage(cli, monkeypatch):
    monkeypatch.delenv("AGENT_RUNTIME_GEMINI_PERSONAL")
    state = gemini.check()
    assert state["setup_code"] == "owner_required" and not cli.calls
    assert selfcheck.login_items({"gemini": state})["gemini"]["code"] == "GEMINI_OWNER_REQUIRED"
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_PERSONAL", "owner-only-v1")
    cli.status = 1
    state = gemini.check()
    assert state["health"] == "auth" and "setup_code" not in state
    assert selfcheck.login_items({"gemini": state})["gemini"]["code"] == "LOGIN_MISSING"
    cli.status = 0
    cli.data = {"status": "SUCCESS", "response": "private-fixture"}
    state = gemini.check()
    assert state["setup_code"] == "usage_format" and "未登录" not in state["health_reason"]
    assert gemini.diagnose()["setup_code"] == "usage_format"
    assert "private-fixture" not in str(gemini.diagnose())
    cli.usage_code = 1
    assert gemini.check()["setup_code"] == "usage_failed"


def test_gemini_limit_never_downgrades_model_or_uses_paid_fallback(worker, cli, monkeypatch):
    worker.claude_fallback = "opus"      # paid/other-model fallback is configured, but never used for Gemini
    worker.task[gemini.FEATURE] = True

    async def limited(self):
        return {"ok": False, "exit_code": 1, "model_limited": {"model": "gemini-test", "resets_at": 2000000000}}

    monkeypatch.setattr(Fake, "result", limited)
    asyncio.run(worker.run_task(worker.task))
    path, body = worker.post.call_args.args
    assert path.endswith("/complete") and body["status"] == "failed"
    assert body["result"]["model_limited"] == {"model": "gemini-test", "resets_at": 2000000000}
    assert len(Fake.seen) == 1          # one submit only: no retry with another model or fallback
