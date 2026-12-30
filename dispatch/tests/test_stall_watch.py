"""疑似卡住 - the fixed rule, the worker's safe counters, the status view and the dispatcher notice.
Synthetic events only, an isolated SQLite file under tmp_path, in-process requests. No real worker, process
signal, credential or service: process states come from fake /proc files and a fake `ps`."""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from adapters.claude_code import ClaudeCodeAdapter
from adapters.codex import CodexAdapter
from server import stall_watch as sw
from worker import stall_signals as ss
from page_source import chinese

ADMIN = {"Authorization": "Bearer admin-stall"}
T0 = datetime(2026, 12, 19, 8, 0, 0, tzinfo=timezone.utc)
TID = f"t_{1:016x}"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def at(s):
    return iso(T0 + timedelta(seconds=s))


# ---------------------------------------------------------------- the rule (pure)

def task(**kw):
    return {"id": "t_x", "kind": "run", "status": "running", "attempt": 0, "leased_at": at(0), **kw}


def row(**kw):
    return {"attempt": 0, "leased_at": at(0), "started_at": at(60), **kw}


def sig(ts, **kw):
    return {"signals": json.dumps({"v": 2, **kw}), "signals_at": ts}


def test_boundary_strictly_more_than_30_minutes():
    r = row(**sig(at(1850), proc_stopped=True, proc_stopped_samples=2))
    assert not sw.evaluate(task(), r, at(60 + 1800))["suspected"]          # exactly 30 min: no
    ev = sw.evaluate(task(), r, at(60 + 1801))
    assert ev["suspected"] and ev["reasons"] == ["proc_stopped"] and ev["quiet_s"] == 1801
    assert ev["achievement_from"] == "start"


def test_achievement_is_the_latest_of_start_commit_file():
    r = lambda now: row(**sig(at(now - 10), self_queries=9))   # noqa: E731  fresh signals at each look
    assert sw.evaluate(task(), r(2000), at(2000))["suspected"]
    assert not sw.evaluate(task(last_commit_at=at(900)), r(2600), at(2600))["suspected"]   # 1700 s since the commit
    assert sw.evaluate(task(last_commit_at=at(900)), r(2701), at(2701))["achievement_from"] == "commit"
    assert not sw.evaluate(task(last_artifact_at=at(1000)), r(2700), at(2700))["suspected"]
    ev = sw.evaluate(task(), dict(r(2900), file_at=at(1200)), at(2900))                      # outputs/ new artifact
    assert not ev["suspected"] and ev["achievement_from"] == "file"


def test_heartbeat_and_output_never_count_and_no_evidence_is_no_report():
    t = task(last_heartbeat_at=at(3000), last_output_at=at(3000), last_agent_output_at=at(3000))
    assert sw.evaluate(t, row(**sig(at(2950), not_your_task=3)), at(3001))["suspected"]
    ev = sw.evaluate(t, row(), at(5000))           # an older worker (no signals) or a long read-only run
    assert ev["quiet"] and not ev["suspected"] and ev["evidence"] == "none"
    assert not sw.evaluate(t, row(**sig(at(4990), self_queries=4, not_your_task=2, repeat_rounds=4)),
                           at(5000))["suspected"]


def test_thresholds_and_stale_signals():
    def hit(ts_sig="", now=4000, **kw):
        return sw.evaluate(task(), row(**sig(ts_sig or at(now - 10), **kw)), at(now))
    assert not hit(proc_stopped=True, proc_stopped_samples=1)["suspected"]
    assert not hit(proc_stopped=False, proc_stopped_samples=5)["suspected"]
    assert hit(self_queries=5)["reasons"] == ["self_query"]
    assert not hit(self_queries=4)["suspected"]
    assert hit(not_your_task=3)["reasons"] == ["not_your_task"]
    assert hit(repeat_rounds=5, repeat_cycle=3)["reasons"] == ["repeat_commands"]
    assert not hit(repeat_rounds=4, repeat_cycle=3)["suspected"]
    assert not hit(ts_sig=at(4000 - 301), self_queries=50)["suspected"]    # older than 300 s: no evidence


def test_only_running_and_only_this_round():
    r = row(**sig(at(3990), self_queries=9))
    for st in ("leased", "queued", "succeeded", "failed", "cancelled"):
        assert not sw.evaluate(task(status=st), r, at(4000))["suspected"], st
    retry = task(attempt=1, leased_at=at(3500))       # a retry: the old round's signals do not carry over
    ev = sw.evaluate(retry, r, at(4000))
    assert not ev["suspected"] and ev["achievement_from"] == "start" and ev["quiet_s"] == 500


def test_clean_signals_strict_whitelist():
    assert sw.clean_signals({"v": 2, "self_queries": 3, "proc_stopped": True}) == {"v": 2, "self_queries": 3,
                                                                                   "proc_stopped": True}
    for bad in ({"v": 2, "self_queries": 3, "cmdline": "curl -H token"}, {"v": 2, "repeat_rounds": "9"},
                {"v": 2, "commands": True}, {"v": 2, "self_queries": -1}, {"self_queries": 3}, "text", {}, None):
        assert sw.clean_signals(bad) is None, bad      # the whole report is dropped, not trimmed


# ---------------------------------------------------------------- worker side: process, commands, outputs

def test_proc_state_linux_and_mac(tmp_path):
    root = tmp_path / "proc"
    (root / "42").mkdir(parents=True)
    (root / "42" / "stat").write_text("42 (claude (x) y) T 1 42 42 0 -1 4194560")
    assert ss.proc_state(42, root) == "T"
    (root / "42" / "stat").write_text("42 (node) S 1 42")
    assert ss.proc_state(42, root) == "S"
    calls = []

    def ps(cmd, **kw):   # macOS: no /proc, `ps -o stat=` prints e.g. "Ts" or "S+"
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="Ts  \n")
    assert ss.proc_state(7, tmp_path / "none", ps) == "T" and calls[0][:3] == ["ps", "-o", "stat="]
    assert ss.proc_state(7, tmp_path / "none", lambda *a, **k: SimpleNamespace(returncode=1, stdout="")) is None
    assert ss.parse_ps_stat("S+") == "S" and ss.parse_ps_stat("") is None
    assert ss.proc_state(None, root) is None


def use(cid, name, inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": name, "input": inp}]}}


def res(cid, text, err=False):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "is_error": err,
                                                     "content": [{"type": "text", "text": text}]}]}}


NYT_MCP = "Error executing tool cancel_task: 403 {'error_code': 'NOT_YOUR_TASK', 'error_msg': 'x'}"
NYT_AR = 'HTTP 403 {"error_code": "NOT_YOUR_TASK", "error_msg": "a worker token cancels only the tickets it sent"}'


def signals(tmp_path=None, **kw):
    clock = [1000.0]
    s = ss.Signals(TID, (tmp_path / "outputs") if tmp_path else None, clock=lambda: clock[0],
                   state_of=kw.get("state_of", lambda pid: "S"))
    s.clock_ref = clock
    return s


def test_self_query_only_when_it_really_targets_this_task():
    s = signals()
    real = [use("a1", "mcp__multiagent__get_task_status", {"task_id": TID}),
            use("a2", "mcp__multiagent__get_task_result", {"task_id": TID}),
            use("a3", "Bash", {"command": f"python3 ar.py get {TID}"}),
            use("a4", "Bash", {"command": f"cd repo && ./ar.py wait {TID} --timeout 60"}),
            use("a5", "Bash", {"command": f"curl -s -H 'Authorization: Bearer x' https://h/v1/tasks/{TID}/result"}),
            {"type": "item.completed", "item": {"id": "c1", "type": "mcp_tool_call", "tool": "get_task_status",
                                                "arguments": {"task_id": TID}, "result": {"text": "{}"}}},
            {"type": "item.completed", "item": {"id": "c2", "type": "command_execution",
                                                "command": f"bash -lc 'python ar.py result {TID}'",
                                                "aggregated_output": "", "exit_code": 0}}]
    not_queries = [use("b1", "mcp__multiagent__get_task_status", {"task_id": f"t_{2:016x}"}),
                   use("b2", "Bash", {"command": f"grep -n {TID} worker.log"}),
                   use("b3", "Bash", {"command": f"echo 'ar.py get {TID}' > notes.md"}),
                   use("b4", "Bash", {"command": f"curl -X POST https://h/v1/tasks/{TID}/cancel"}),
                   use("b5", "Bash", {"command": f"git log --grep {TID} status"}),
                   use("b6", "Read", {"file_path": f"/tmp/{TID}/status.json"}),
                   {"text": f"get_task_status {TID}"}]
    for p in real + not_queries:
        s.observe("stdout", p)
    s.observe("stdout", real[0])                       # the same call id again: counted once
    s.observe("stderr", real[2])                       # not structured agent output
    assert s.counts()["self_queries"] == len(real)


def test_403_only_from_a_task_api_result_with_the_error_structure():
    s = signals()
    s.observe("stdout", use("m1", "mcp__multiagent__cancel_task", {"task_id": "t_other"}))
    s.observe("stdout", res("m1", NYT_MCP, True))
    s.observe("stdout", use("m2", "Bash", {"command": "python3 ar.py cancel t_other"}))
    s.observe("stdout", res("m2", NYT_AR, True))
    s.observe("stdout", use("m3", "Bash", {"command": "curl -s https://h/v1/tasks/t_other/cancel -X POST"}))
    s.observe("stdout", res("m3", '{"error_code": "NOT_YOUR_TASK", "error_msg": "x"}'))
    assert s.counts()["not_your_task"] == 3
    s.observe("stdout", res("m3", '{"error_code": "NOT_YOUR_TASK"}'))      # the same result again
    # the word alone, outside a task-API call, or without the error structure: never
    s.observe("stdout", use("n1", "Bash", {"command": "grep -rn NOT_YOUR_TASK server/"}))
    s.observe("stdout", res("n1", 'server/app.py:5106:  raise HTTPException(403, {"error_code": "NOT_YOUR_TASK"'))
    s.observe("stdout", use("n2", "Bash", {"command": "python -m pytest -q tests/test_case_9_worker_sessions.py"}))
    s.observe("stdout", res("n2", NYT_AR + "\nFAILED", True))
    s.observe("stdout", use("n3", "Bash", {"command": "cat docs/API.md"}))
    s.observe("stdout", res("n3", "a worker token gets 403 NOT_YOUR_TASK for others' tickets"))
    s.observe("stdout", use("n4", "Bash", {"command": "python3 ar.py cancel t_other"}))
    s.observe("stdout", res("n4", "cancelled; earlier someone got NOT_YOUR_TASK"))
    s.observe("stdout", res("zz", NYT_MCP, True))                         # a result with no call we saw
    s.observe("stdout", {"type": "assistant", "message": {"content": [{"type": "text", "text": NYT_AR}]}})
    # codex: one completed item holds call and result
    s.observe("stdout", {"type": "item.completed", "item": {"id": "x1", "type": "command_execution",
                                                            "command": "bash -lc 'python3 ar.py cancel t_o'",
                                                            "aggregated_output": NYT_AR, "exit_code": 1}})
    s.observe("stdout", {"type": "item.completed", "item": {"id": "x1", "type": "command_execution",
                                                            "command": "bash -lc 'python3 ar.py cancel t_o'",
                                                            "aggregated_output": NYT_AR, "exit_code": 1}})
    s.observe("stdout", {"type": "item.completed", "item": {"id": "x2", "type": "command_execution",
                                                            "command": "bash -lc 'grep -r NOT_YOUR_TASK .'",
                                                            "aggregated_output": NYT_AR, "exit_code": 0}})
    assert s.counts()["not_your_task"] == 4


def test_repeated_group_of_commands_and_polling():
    s = signals()
    n = [0]

    def run(cmd):
        n[0] += 1
        s.observe("stdout", use(f"r{n[0]}", "Bash", {"command": cmd}))
    for _ in range(4):
        for c in ("git status", "pytest -q tests/x.py", "git diff"):
            run(c)
    assert (s.counts()["repeat_rounds"], s.counts()["repeat_cycle"]) == (4, 3)
    run("git status"), run("pytest -q  tests/x.py"), run("sleep 60"), run("git diff")   # a wait in between: ignored
    assert (s.counts()["repeat_rounds"], s.counts()["repeat_cycle"]) == (5, 3)
    run("ls")                                          # the loop is broken: only the tail counts
    assert s.counts()["repeat_rounds"] == 0
    p = signals()                                      # polling: waits are never a repeated group
    for i in range(10):
        p.observe("stdout", use(f"p{i}", "Bash", {"command": "sleep 30"}))
        p.observe("stdout", use(f"w{i}", "Bash", {"command": "gh run watch 123"}))
    assert p.counts()["repeat_rounds"] == 0 and p.counts()["commands"] == 0
    v = signals()                                      # varied work never repeats
    for i in range(30):
        v.observe("stdout", use(f"v{i}", "Bash", {"command": f"pytest -q tests/test_{i}.py"}))
    assert v.counts()["repeat_rounds"] == 0
    assert ss.tail_cycle(list("ABABAB")) == (3, 2) and ss.tail_cycle(list("AAAAA")) == (5, 1)
    s.clock_ref[0] += ss.WINDOW_S + 1                  # the window is bounded in time (and length)
    assert s.counts()["commands"] == 0


@pytest.mark.parametrize("command", [
    "python3 -c '" + "中" * 600_000 + "'",
    ["/bin/zsh", "-lc", "echo '" + "x" * 1_200_000 + "'"],
    "bash -lc \"cat > f <<X\n" + ("y" * 70 + "\n") * 12_000 + "X\"",
    "echo '" + "z" * 1_200_000])               # no closing quote
def test_a_very_long_command_does_not_hold_the_event_loop(command):
    f"""2026-12-25, {0:d}#: one command with a long quoted text stopped every order of the machine for six minutes."""
    codex = dict(type="item.completed", item=dict(type="command_execution", id="one", command=command,
                 aggregated_output="ok\n" * 200_000, exit_code=0, status="completed"))
    text = command if isinstance(command, str) else command[-1]
    s, began = signals(), time.monotonic()
    s.observe("stdout", codex)
    s.observe("stdout", use("two", "Bash", {"command": text}))
    CodexAdapter(None).on_json(codex)
    ClaudeCodeAdapter(None).on_json(use("two", "Bash", {"command": text}))
    assert time.monotonic() - began < 0.5
    s.observe("stdout", use("three", "Bash", {"command": "git status"}))
    assert s.counts()["commands"] == 1            # the ones after it still count


def test_report_is_counts_only_and_proc_samples(tmp_path):
    states = {"v": "S"}
    s = signals(tmp_path, state_of=lambda pid: states["v"])
    s.prime(None)
    for i in range(6):
        s.observe("stdout", use(f"q{i}", "mcp__x__get_task_status", {"task_id": TID}))
        s.observe("stdout", use(f"g{i}", "Bash", {"command": "curl -H 'Authorization: Bearer sk-SYNTH' x"}))
    s.sample(123)
    states["v"] = "T"
    s.sample(123)
    s.sample(123)
    rep = s.report()
    assert rep["proc_stopped"] is True and rep["proc_stopped_samples"] == 2 and rep["self_queries"] == 6
    assert rep["repeat_rounds"] == 6 and rep["repeat_cycle"] == 1
    blob = json.dumps(rep)
    assert "curl" not in blob and "SYNTH" not in blob and TID not in blob and str(tmp_path) not in blob
    assert sw.clean_signals(rep) == rep                # exactly what the server accepts
    assert s.report() is None
    s.clock_ref[0] += ss.RESEND_S
    assert s.report() is not None                      # non-zero: repeated so the server keeps it fresh
    states["v"] = "S"
    s.sample(123)
    assert s.report()["proc_stopped"] is False         # SIGCONT seen: back to zero at once


def test_outputs_new_artifacts_only(tmp_path):
    out = tmp_path / "outputs"
    out.mkdir()
    (out / "old.md").write_text("already here before the start")
    s = signals(tmp_path)
    s.sample(1)
    assert not s.out_changed                           # before prime nothing is judged
    s.prime(None)
    s.sample(1)
    assert not s.out_changed
    for name, data in (("empty.txt", ""), (".hidden", "x"), ("frame.tmp", "x")):
        (out / name).write_text(data)
    os.utime(out / "old.md", None)                     # touch: mtime changes, content does not
    s.sample(1)
    assert not s.out_changed
    os.rename(out / "old.md", out / "renamed.md")      # rename / move: not new
    s.sample(1)
    assert not s.out_changed
    (out / "renamed.md").unlink()                      # delete: not new
    s.sample(1)
    assert not s.out_changed
    (out / "report.md").write_text("done v1")
    s.sample(1)
    assert s.report()["outputs_changed"] is True
    time.sleep(0.05)   # past the kernel's coarse timestamp tick (the worker samples every 30 s)
    st = os.stat(out / "report.md")                    # a same-size rewrite that keeps mtime: still new content
    (out / "report.md").write_text("done v2")
    os.utime(out / "report.md", ns=(st.st_atime_ns, st.st_mtime_ns))
    s.sample(1)
    assert s.out_changed
    s.report()
    (out / "report.md").write_text("done v1")          # back to content already seen: not new
    s.sample(1)
    assert not s.out_changed


def test_outputs_symlinks_are_not_followed(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "outputs").symlink_to(elsewhere)       # outputs/ itself a symlink
    s = signals(tmp_path)
    s.prime(None)
    (elsewhere / "a.md").write_text("x")
    s.sample(1)
    assert not s.out_changed
    (tmp_path / "outputs").unlink()
    (tmp_path / "outputs").mkdir()
    s2 = signals(tmp_path)
    s2.prime(None)
    (tmp_path / "outputs" / "link.md").symlink_to(elsewhere / "a.md")   # an entry that is a symlink
    (tmp_path / "outputs" / "dir").symlink_to(elsewhere)
    s2.sample(1)
    assert not s2.out_changed


# ---------------------------------------------------------------- the server, end to end

@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-stall")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-stall")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    from server import app as s
    clock = [T0]

    def now(offset=0):
        clock[0] += timedelta(microseconds=1)
        return iso(clock[0] + timedelta(seconds=offset))

    monkeypatch.setattr(s, "now", now)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    monkeypatch.setattr(s, "LEASE_SECONDS", 10 ** 6)
    c = TestClient(s.app)
    keys = [c.post("/v1/clients", headers=ADMIN, json={"name": n}).json()["key"] for n in ("Alice", "Bob")]
    alice, bob = [{"Authorization": "Bearer " + k} for k in keys]
    code = c.post("/v1/enroll", headers=ADMIN, json={"num": 1}).json()["code"]
    tok = c.post("/w/enroll", json={"code": code, "name": "w", "host": "one"}).json()["worker_token"]
    wtok = {"Authorization": "Bearer " + tok}
    assert c.post("/w/register", headers=wtok, json=dict(host="one", name="w", max_concurrency=2,
                                                       adapters=["claude_code"])).is_success
    env = SimpleNamespace(s=s, c=c, alice=alice, bob=bob, w=wtok, wid="one:w", clock=clock)
    env.advance = lambda sec: clock.__setitem__(0, clock[0] + timedelta(seconds=sec))
    try:
        yield env
    finally:
        c.close()
        s.db.conn.close()


def start(env, notify=None, who=None):
    body = {"prompt": "job", "adapter": "claude_code", **({"notify": notify} if notify else {})}
    r = env.c.post("/v1/tasks", headers=who or env.alice, json=body)
    assert r.is_success, r.text
    tid = r.json()["id"]
    task = env.c.post("/w/lease?wait=0", headers=env.w, json={"worker_id": env.wid}).json()["task"]
    assert task["id"] == tid and task["stall_watch"] == 1        # the worker is told it may send signals
    owner = {"worker_id": env.wid, "attempt": task["attempt"], "leased_at": task["leased_at"]}
    events(env, tid, owner, ("started", {"worker_id": env.wid}))
    return tid, owner


def events(env, tid, owner, *items):
    r = env.c.post(f"/w/tasks/{tid}/events", headers=env.w,
                   json={**owner, "events": [{"kind": k, "payload": p} for k, p in items]})
    assert r.is_success, r.text
    return r.json()


def receipts_of(env, kind=None, who=None):
    got = env.c.get("/v1/events", headers=who or env.alice).json()["events"]
    return [e for e in got if kind is None or e["type"] == kind]


def status(env, tid, h=None):
    r = env.c.get("/v1/tasks/" + tid, headers=h or env.alice)
    assert r.is_success, r.text
    return r.json()


def stopped(n=3, **kw):
    return {"v": 2, "proc_stopped": True, "proc_stopped_samples": n, **kw}


def test_signals_are_isolated_before_any_generic_handling(srv, monkeypatch):
    tid, owner = start(srv)
    before = status(srv, tid)
    n_events = srv.s.db.one("SELECT count(*) n FROM events WHERE task_id=?", tid)["n"]
    seen = []
    for name in ("quota_from_event", "tokens_from_event"):
        orig = getattr(srv.s, name)
        monkeypatch.setattr(srv.s, name, lambda p, *a, _o=orig: (seen.append(p), _o(p, *a))[1])
    orig_models = srv.s.run_models.on_events
    monkeypatch.setattr(srv.s.run_models, "on_events", lambda db, t, ev, **kw: (seen.extend(ev), orig_models(db, t, ev, **kw))[1])
    srv.advance(10)
    assert events(srv, tid, owner, (sw.EVENT, stopped()))["accepted"] == 1
    after = status(srv, tid)
    assert not [p for p in seen if p == stopped() or (isinstance(p, dict) and p.get("kind") == sw.EVENT)]
    assert srv.s.db.one("SELECT count(*) n FROM events WHERE task_id=?", tid)["n"] == n_events   # not stored
    for k in ("last_output_at", "last_agent_output_at", "last_commit_at", "lease_expires_at", "status",
              "last_heartbeat_at"):
        assert after[k] == before[k], k
    assert after["stall"]["evidence"] == "worker" and after["stall"]["counts"]["proc_stopped_samples"] == 3
    # mixed batch: the other events go on as before, the report still never becomes an event
    events(srv, tid, owner, ("stdout", {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}),
           (sw.EVENT, stopped(4)))
    kinds = [r["kind"] for r in srv.s.db.all("SELECT kind FROM events WHERE task_id=?", tid)]
    assert sw.EVENT not in kinds and "stdout" in kinds


def test_reports_need_this_rounds_live_lease_and_strict_fields(srv):
    tid, owner = start(srv)
    st = lambda: status(srv, tid)["stall"]   # noqa: E731
    no_proof = {"worker_id": srv.wid}
    r = srv.c.post(f"/w/tasks/{tid}/events", headers=srv.w,
                   json={**no_proof, "events": [{"kind": sw.EVENT, "payload": stopped()}]})
    assert r.is_success and st()["evidence"] == "none"          # without the round proof: not used
    events(srv, tid, owner, (sw.EVENT, {**stopped(), "cmdline": "secret"}))
    assert st()["evidence"] == "none"                           # an extra field: whole report dropped
    bad = dict(owner, attempt=owner["attempt"] + 1)
    r = srv.c.post(f"/w/tasks/{tid}/events", headers=srv.w,
                   json={**bad, "events": [{"kind": sw.EVENT, "payload": stopped()}]})
    assert r.status_code == 409 and st()["evidence"] == "none"   # another round's proof
    srv.s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", at(-1), tid)
    events(srv, tid, owner, (sw.EVENT, stopped()))
    assert st()["evidence"] == "none"                           # lease ran out: late report, not evidence
    srv.s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", at(10 ** 7), tid)
    events(srv, tid, owner, (sw.EVENT, stopped()))
    assert st()["evidence"] == "worker"


def test_suspected_notice_dedup_and_recovery(srv):
    tid, owner = start(srv)
    s = status(srv, tid)["stall"]
    assert s["state"] == "no_evidence" and s["evidence"] == "none"   # never shown as fine without evidence
    events(srv, tid, owner, (sw.EVENT, stopped()))
    s = status(srv, tid)["stall"]
    assert s["suspected"] is False and s["state"] == "none" and s["evidence"] == "worker"
    srv.s.reap_stalls()
    assert not receipts_of(srv, "stall_suspected")             # not quiet for 30 minutes yet
    srv.advance(1700)
    srv.c.post(f"/w/tasks/{tid}/renew", headers=srv.w, json=owner)   # a heartbeat moves nothing
    events(srv, tid, owner, ("stdout", {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "still thinking"}]}}), (sw.EVENT, stopped()))
    srv.advance(102)                                           # 1802 s after the start, signals 102 s old
    srv.s.reap_stalls()
    sent = receipts_of(srv, "stall_suspected")
    assert len(sent) == 1 and sent[0]["reasons"] == ["proc_stopped"] and sent[0]["warn_only"] is True
    assert sent[0]["round"] == 1 and sent[0]["retry"] is False
    assert not receipts_of(srv, "stall_suspected", srv.bob)    # only the task's own dispatcher
    st = status(srv, tid)
    assert st["status"] == "running"                           # warning only: nothing stopped or moved
    s = st["stall"]
    assert s["suspected"] and s["state"] == "suspected" and s["reasons"] == ["proc_stopped"]
    assert s["since"] and s["notified_at"] and s["round"] == 1 and s["heartbeat_counts"] is False
    lst = srv.c.get("/v1/tasks", headers=srv.alice).json()["tasks"]   # the submitter's own list (工作台)
    assert [(t["stall_suspected"], t["stall_reasons"]) for t in lst if t["id"] == tid] == [(True, ["proc_stopped"])]
    srv.s.reap_stalls()
    srv.advance(60)
    events(srv, tid, owner, (sw.EVENT, stopped(5, self_queries=7)))
    srv.s.reap_stalls()
    assert len(receipts_of(srv, "stall_suspected")) == 1      # one notice per episode
    assert status(srv, tid)["stall"]["reasons"] == ["proc_stopped", "self_query"]
    events(srv, tid, owner, ("commit", {"commit_sha": "ab" * 20}))   # new commit: cleared, told once
    srv.s.reap_stalls()
    srv.s.reap_stalls()
    cleared = receipts_of(srv, "stall_cleared")
    assert len(cleared) == 1 and cleared[0]["cleared_by"] == "commit"
    s = status(srv, tid)["stall"]
    assert not s["suspected"] and s["state"] == "cleared" and s["cleared_by"] == "commit"
    lst = srv.c.get("/v1/tasks", headers=ADMIN).json()["tasks"]
    assert [t["stall_suspected"] for t in lst if t["id"] == tid] == [False]
    srv.advance(1801)                                          # quiet again after that commit: a new episode
    events(srv, tid, owner, (sw.EVENT, stopped(9)))
    srv.s.reap_stalls()
    assert len(receipts_of(srv, "stall_suspected")) == 2


def test_evidence_gone_clears_silently_and_does_not_flap(srv):
    tid, owner = start(srv)
    srv.advance(1900)
    events(srv, tid, owner, (sw.EVENT, stopped()))
    srv.s.reap_stalls()
    events(srv, tid, owner, (sw.EVENT, {"v": 2, "proc_stopped": False, "proc_stopped_samples": 0}))
    srv.s.reap_stalls()
    assert status(srv, tid)["stall"]["state"] == "cleared" and not receipts_of(srv, "stall_cleared")
    events(srv, tid, owner, (sw.EVENT, stopped()))
    srv.s.reap_stalls()
    assert status(srv, tid)["stall"]["state"] == "suspected"
    assert len(receipts_of(srv, "stall_suspected")) == 1      # same round, nothing new: no second notice


def test_requests_never_count_as_executor_evidence(srv):
    tid, owner = start(srv)
    other = srv.c.post("/v1/tasks", headers=ADMIN, json={"prompt": "x", "kind": "inbox", "target": "C1"}).json()["id"]
    srv.advance(1900)
    events(srv, tid, owner, (sw.EVENT, {"v": 2, "self_queries": 0}))
    for h in (srv.w, dict(srv.w, **{"X-AR-Task": tid}), srv.alice, ADMIN, dict(srv.alice, **{"X-AR-Task": tid})):
        for _ in range(10):
            status(srv, tid, h)
            r = srv.c.post(f"/v1/tasks/{other}/cancel", headers=dict(srv.w, **{"X-AR-Task": tid}))
            assert r.status_code == 403 and r.json().get("error_code") == "NOT_YOUR_TASK"   # unchanged answer
    srv.s.reap_stalls()
    assert not receipts_of(srv, "stall_suspected")
    c = status(srv, tid)["stall"]["counts"]
    assert c["self_queries"] == 0 and c["not_your_task"] == 0


def test_no_evidence_old_worker_and_finished_task(srv):
    tid, owner = start(srv)
    srv.advance(5000)                                          # quiet for long, but no signal at all
    events(srv, tid, owner, ("stdout", {"type": "assistant", "message": {"content": [{"type": "text", "text": "x"}]}}))
    srv.s.reap_stalls()
    assert not receipts_of(srv, "stall_suspected")
    s = status(srv, tid)["stall"]
    assert not s["suspected"] and s["evidence"] == "none" and s["state"] == "no_evidence" and s["quiet_s"] > 1800
    events(srv, tid, owner, (sw.EVENT, {"v": 2, "not_your_task": 4}))
    srv.s.reap_stalls()
    assert len(receipts_of(srv, "stall_suspected")) == 1
    r = srv.c.post(f"/w/tasks/{tid}/complete", headers=srv.w, json={**owner, "status": "succeeded", "result": {}})
    assert r.is_success, r.text
    srv.s.reap_stalls()
    assert status(srv, tid)["stall"]["state"] == "ended" and not receipts_of(srv, "stall_cleared")
    assert srv.s.db.one("SELECT state FROM stall_watch WHERE task_id=?", tid)["state"] == "ended"


def test_retry_is_a_new_round(srv):
    tid, owner = start(srv)
    srv.advance(1900)
    events(srv, tid, owner, (sw.EVENT, {"v": 2, "self_queries": 8}))
    srv.s.reap_stalls()
    assert len(receipts_of(srv, "stall_suspected")) == 1
    srv.s.db.run("UPDATE tasks SET status='queued', worker_id=NULL, attempt=1, leased_at=NULL WHERE id=?", tid)
    task = srv.c.post("/w/lease?wait=0", headers=srv.w, json={"worker_id": srv.wid}).json()["task"]
    owner2 = {"worker_id": srv.wid, "attempt": task["attempt"], "leased_at": task["leased_at"]}
    r = srv.c.post(f"/w/tasks/{tid}/events", headers=srv.w,
                   json={**owner, "events": [{"kind": sw.EVENT, "payload": {"v": 2, "self_queries": 9}}]})
    assert r.status_code == 409                                # the old round's late report is refused
    events(srv, tid, owner2, ("started", {}))
    srv.s.reap_stalls()
    s = status(srv, tid)["stall"]
    assert s["round"] == 2 and s["retry"] is True and s["state"] == "no_evidence" and not s["suspected"]
    assert srv.s.db.one("SELECT state FROM stall_watch WHERE task_id=?", tid)["state"] != "suspected"
    events(srv, tid, owner2, (sw.EVENT, {"v": 2, "self_queries": 8}))
    srv.advance(1801)
    events(srv, tid, owner2, (sw.EVENT, {"v": 2, "self_queries": 8}))
    srv.s.reap_stalls()
    got = receipts_of(srv, "stall_suspected")
    assert len(got) == 2 and got[1]["round"] == 2 and got[1]["retry"] is True


def test_each_dispatcher_gets_only_their_own_and_notify_session(srv):
    a, oa = start(srv, notify="C7")
    b, ob = start(srv, who=srv.bob)
    srv.advance(1900)
    events(srv, a, oa, (sw.EVENT, {"v": 2, "repeat_rounds": 6, "repeat_cycle": 2}))
    srv.s.reap_stalls()
    assert [e["task_id"] for e in receipts_of(srv, "stall_suspected")] == [a]
    assert not receipts_of(srv, "stall_suspected", srv.bob)
    tickets = srv.s.db.all("SELECT title FROM tasks WHERE kind='inbox' AND target='C7'")
    assert any("疑似停滞" in t["title"] for t in tickets), tickets
    events(srv, b, ob, (sw.EVENT, {"v": 2, "self_queries": 6}))
    srv.s.reap_stalls()
    assert [e["task_id"] for e in receipts_of(srv, "stall_suspected", srv.bob)] == [b]
    assert len(receipts_of(srv, "stall_suspected")) == 1


def test_sweep_reads_only_running_rows_and_needed_fields(srv, monkeypatch):
    tid, owner = start(srv)
    for i in range(30):   # finished history must not be scanned
        srv.s.db.run("INSERT INTO tasks(id,title,prompt,priority,status,attempt,max_attempts,created_at,kind) "
                     "VALUES(?,?,?,5,'succeeded',0,1,?,'run')", f"t_hist{i:012d}", "h", "p", at(0))
    queries = []
    orig = srv.s.db.all

    def spy(sql, *a):
        queries.append(" ".join(sql.split()))
        return orig(sql, *a)
    monkeypatch.setattr(srv.s.db, "all", spy)
    srv.s.reap_stalls()
    task_q = [q for q in queries if "FROM tasks" in q]
    assert task_q and all("SELECT *" not in q and "JOIN" not in q and "status='running'" in q for q in task_q)
    plan = " ".join(str(r[3]) for r in srv.s.db.conn.execute(
        f"EXPLAIN QUERY PLAN SELECT {sw.TASK_FIELDS} FROM tasks WHERE status='running' AND kind='run'").fetchall())
    assert "INDEX" in plan.upper(), plan
    plan = " ".join(str(r[3]) for r in srv.s.db.conn.execute(
        "EXPLAIN QUERY PLAN SELECT task_id FROM stall_watch WHERE state='suspected'").fetchall())
    assert "stall_watch_state" in plan, plan


def test_mcp_status_carries_stall(srv):
    tid, owner = start(srv)
    detail = srv.s.op_status(tid)
    assert detail["stall"]["state"] == "no_evidence" and detail["stall"]["warn_only"] is True


def test_ui_shows_the_mark():
    html = chinese((Path(__file__).resolve().parent.parent / "server" / "static" / "admin.html").read_text())
    assert "疑似卡住" in html and "stallText(t)" in html and "卡住检测" in html and "stallMark(t)" in html
    no_report = html[html.index('if (s.state === "no_evidence"'):html.index('return UNFINISHED.has(t.status) ? `运行正常')]
    assert 's.evidence === "none"' in no_report and '终端未上报状态 · ${round}' in no_report
    assert "正常" not in no_report and '"正常 · "' not in html


def test_ar_py_sends_no_task_header(monkeypatch):
    import ar
    monkeypatch.setenv("AR_WORKER_TASK", TID)
    assert "X-AR-Task" not in ar.Http("http://127.0.0.1:9", "k").headers


# ---------------------------------------------------------------- the real worker loop, a stand-in `claude`

FAKE = '''
import json, os, sys, time
sys.stdin.read()
tid = os.environ["FAKE_TID"]
os.makedirs("outputs", exist_ok=True)
open("outputs/report.md", "w").write("synthetic result")
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
for i in range(int(os.environ["FAKE_N"])):
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "q%d" % i, "name": "mcp__multiagent__get_task_status", "input": {"task_id": tid}},
        {"type": "tool_use", "id": "c%d" % i, "name": "Bash", "input": {"command": "python3 ar.py cancel t_other"}}]}}),
        flush=True)
    print(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "c%d" % i, "is_error": True,
         "content": 'HTTP 403 {"error_code": "NOT_YOUR_TASK", "error_msg": "synthetic"}'}]}}), flush=True)
time.sleep(float(os.environ["FAKE_SLEEP"]))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done"}), flush=True)
'''


@pytest.fixture
def worker(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from worker.main import Worker
    exe = tmp_path / "fake-claude"
    exe.write_text(f"#!{sys.executable}\n" + FAKE)
    exe.chmod(0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", str(exe))
    monkeypatch.delenv("AGENT_RUNTIME_CLAUDE_FALLBACK_MODELS", raising=False)
    monkeypatch.setattr(ss, "SAMPLE_S", 0.2)
    w = Worker.__new__(Worker)
    posts: list = []

    async def post(path, body):
        posts.append((path.split("/")[-1], body))
        return SimpleNamespace(status_code=200)

    (tmp_path / "work").mkdir()
    w.__dict__.update(work_root=tmp_path / "work", worker_id="w", live_adapters={}, stopping=False, busy_dirs=set(),
                      retrying={}, adapters=["claude_code"], procs=Mock(), post=post, claude_fallback=None)
    return w, posts


def run_worker(w, posts, monkeypatch, tid, n, sleep, **task):
    import asyncio
    monkeypatch.setenv("FAKE_TID", tid)
    monkeypatch.setenv("FAKE_N", str(n))
    monkeypatch.setenv("FAKE_SLEEP", str(sleep))
    asyncio.run(asyncio.wait_for(w.run_task(dict(id=tid, adapter="claude_code", prompt="p", timeout_s=0,
                                                 attachments=[], **task)), sleep + 20))
    events = [e for kind, body in posts if kind == "events" for e in body["events"]]
    return [b for k, b in posts if k == "complete"][-1], events


def test_worker_sends_counts_only_when_the_server_asks(worker, monkeypatch):
    w, posts = worker
    done, events = run_worker(w, posts, monkeypatch, "t_51", 6, 2, idle_timeout_s=0, stall_watch=1)
    assert done["status"] == "succeeded", done
    reps = [e["payload"] for e in events if e["kind"] == ss.EVENT]
    assert reps, [e["kind"] for e in events]
    last = reps[-1]
    assert last["self_queries"] == 6 and last["not_your_task"] == 6 and last["repeat_rounds"] == 6
    assert last["proc_seen"] is True and last["proc_stopped"] is False
    assert any(r["outputs_changed"] for r in reps)     # written after the baseline: a new artifact
    blob = json.dumps(reps)
    assert "ar.py" not in blob and "synthetic" not in blob and "t_51" not in blob
    assert all(sw.clean_signals(r) == r for r in reps)
    posts.clear()                                      # an older server (no stall_watch on the lease): nothing sent
    done, events = run_worker(w, posts, monkeypatch, "t_52", 3, 1, idle_timeout_s=0)
    assert done["status"] == "succeeded" and not [e for e in events if e["kind"] == ss.EVENT]


def test_signals_continue_past_old_lease_thresholds(worker, monkeypatch):
    w, posts = worker
    done, events = run_worker(w, posts, monkeypatch, "t_53", 1, 3, idle_timeout_s=1, stall_watch=1)
    assert done["status"] == "succeeded" and not any(e["kind"] == "stopped" for e in events)
    assert [e for e in events if e["kind"] == ss.EVENT]


def test_startup_timeout_silent_existing_lease_and_notice(srv):
    tid, owner = start(srv, notify="desk")
    # started is before launch. Long preparation, renewals and worker messages are not CLI output.
    srv.advance(300)
    srv.s.apply_usage_report("one", {"claude_code": {"health": "timeout"}})
    assert not srv.s.blocked_adapters("one")
    events(srv, tid, owner, ("prep_timing", {"launched": True}))
    srv.advance(179)
    srv.s.reap_stalls()
    assert not srv.s.blocked_adapters("one") and not status(srv, tid)["stall"]["suspected"]
    srv.advance(1)
    assert srv.c.post(f"/w/tasks/{tid}/renew", headers=srv.w, json=owner).is_success
    srv.s.reap_stalls()
    srv.s.reap_stalls()
    assert srv.s.blocked_adapters("one") == {"claude_code"}
    view = status(srv, tid)
    message = "执行器启动后无输出，疑似本机外接盘无响应"
    assert view["status"] == "running" and view["worker_id"] == srv.wid
    assert view["leased_at"] == owner["leased_at"] and view["attempt"] == owner["attempt"]
    assert view["stall"]["reason_text"] == message and view["stall"]["warn_only"]
    notices = receipts_of(srv, "stall_suspected")
    assert len(notices) == 1 and message in notices[0]["message"]
    assert not receipts_of(srv, "stall_suspected", srv.bob)
    assert srv.s.db.one("SELECT count(*) n FROM tasks WHERE kind='inbox' AND target='desk' AND prompt LIKE ?",
                        "%" + message + "%")["n"] == 1
    srv.s.apply_usage_report("one", {"claude_code": {"health": "ok"}})
    assert not srv.s.blocked_adapters("one")
    assert status(srv, tid)["stall"]["suspected"]  # the old launch still has not answered
    events(srv, tid, owner, ("stderr", {"text": "awake"}))
    srv.s.reap_stalls()
    assert not status(srv, tid)["stall"]["suspected"]


@pytest.mark.parametrize("output", ["stdout", "stderr", "partial"])
def test_startup_any_output_disqualifies_even_after_long_quiet(srv, output):
    tid, owner = start(srv)
    events(srv, tid, owner, ("prep_timing", {"launched": True}))
    if output == "partial":
        assert srv.c.post(f"/w/tasks/{tid}/renew", headers=srv.w, json=dict(owner, startup_output=True)).is_success
    else:
        events(srv, tid, owner, (output, {"type": "thread.started"}))
    srv.advance(400)
    srv.s.apply_usage_report("one", {"claude_code": {"health": "timeout"}})
    srv.s.reap_stalls()
    assert not srv.s.blocked_adapters("one")
    assert not status(srv, tid)["stall"]["suspected"]
    assert not receipts_of(srv, "stall_suspected")


def test_startup_no_prep_timing_when_prompt_writer_is_blocked(srv):
    tid, owner = start(srv)
    srv.advance(181)
    renew = f"/w/tasks/{tid}/renew"
    assert srv.c.post(renew, headers=srv.w, json=dict(owner, startup_silent_s=181)).is_success
    srv.s.apply_usage_report("one", {"codex": {"health": "timeout"}})
    assert not srv.s.blocked_adapters("one")  # different executor
    srv.s.apply_usage_report("one", {"claude_code": {"health": "timeout"}})
    assert srv.s.blocked_adapters("one") == {"claude_code"}
    srv.s.reap_stalls()
    assert status(srv, tid)["stall"]["reasons"] == ["startup_timeout"]
    assert len(receipts_of(srv, "stall_suspected")) == 1


def test_dispatch_limits_warn_only_on_detail_and_existing_notice(srv):
    body = dict(prompt="long job", timeout_s=3600, idle_timeout_s=600, max_attempts=1)
    tid = srv.c.post("/v1/tasks", headers=srv.alice, json=body).json()["id"]
    job = srv.c.post("/w/lease?wait=0", headers=srv.w, json={"worker_id": srv.wid}).json()["task"]
    assert job["id"] == tid
    assert (job["timeout_s"], job["idle_timeout_s"]) == (0, 0)
    raw = srv.s.get_task(tid)
    assert (raw["timeout_s"], raw["idle_timeout_s"]) == (3600, 600)
    owner = {k: job[k] for k in ("attempt", "leased_at")} | {"worker_id": srv.wid}
    events(srv, tid, owner, ("started", {}))
    srv.advance(610)
    assert "无进展" in status(srv, tid)["stall"]["limit_warning"]
    events(srv, tid, owner, ("stdout", {"text": "working"}))
    assert not status(srv, tid)["stall"]["limit_warning"]
    srv.advance(3100)
    srv.s.reap_stuck()
    srv.s.reap_stalls()
    st = status(srv, tid)
    assert (st["status"], st["attempt"], st["stops"]) == ("running", 0, [])
    warning = "已运行超过设定的 60 分钟"
    assert warning in st["stall"]["limit_warning"]
    assert not st["stall"]["suspected"] and not receipts_of(srv, "stall_suspected")
    events(srv, tid, owner, (sw.EVENT, stopped()))
    srv.s.reap_stalls()
    srv.s.reap_stalls()
    notices = receipts_of(srv, "stall_suspected")
    assert len(notices) == 1 and warning in notices[0]["message"]
    assert status(srv, tid)["status"] == "running"


def test_no_default_dispatch_limits(srv):
    tid, _ = start(srv)
    srv.advance(86400)
    srv.s.reap_stuck()
    st = status(srv, tid)
    assert (st["timeout_s"], st["idle_timeout_s"]) == (0, 0)
    assert st["status"] == "running" and not st["stall"]["limit_warning"]
