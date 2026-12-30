"""Synthetic events and process data only. Never invoke ps or inspect host /proc."""
import json
import os
from types import SimpleNamespace

import pytest

from server import executor_view as view
from test_progress_notes import ADMIN, WORKER, claim, runtime
from worker import executor_view as cpu


def test_interleaved_output_and_rotation(runtime):
    s, c = runtime
    for host in ("one", "two"):
        assert c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=1,
                      adapters=["claude_code"], features=["progress_notes", "executor_view"])).is_success
    task, note = claim(c)
    tid = task["id"]
    owner = {k: task[k] for k in ("attempt", "leased_at", "executor_lease")}
    owner["worker_id"] = "one:w"
    path = f"/w/tasks/{tid}/"

    def send(*payloads):
        events = [dict(kind="stdout", payload=p) for p in payloads]
        assert c.post(path + "events", headers=WORKER, json=owner | dict(events=events)).is_success

    def detail():
        return c.get("/v1/tasks/" + tid, headers=ADMIN).json()["executor"]

    send(dict(type="assistant", message=dict(content=[
        dict(type="tool_use", name="Read", input={"path": "/private"}),
        dict(type="thinking", thinking="3 passed"), dict(type="text", text="正在编译"),
        dict(type="tool_use", name="Edit"), dict(type="tool_use", name="Bash")])))
    assert c.post(path + "progress", headers=WORKER, json=note).json() == {"accepted": True}
    send(dict(type="user", message=dict(content=[
        dict(type="tool_result", content="=== 2 passed, 1 skipped in 0.50s ==="),
        dict(type="tool_result", is_error=True, content="https://invalid/?sig=x\n1 passed")])),
         dict(type="item.completed", item=dict(type="command_execution", exit_code=1,
              aggregated_output="1 failed, 3 passed in 0.07s\n")))
    snapshot = dict(cpu_basis="short_window", sampled_at=s.now(), processes=[
        dict(name="executor", number=0, cpu_percent=1.0), dict(name="child", number=7, cpu_percent=12.5)])
    assert c.post(path + "renew", headers=WORKER, json=owner | dict(executor_sample=snapshot)).is_success
    result = detail()
    assert {k: result[k] for k in snapshot} == snapshot
    lines = result["output"]
    assert [line["text"] for line in lines] == [
        "读取开始", "编辑开始", "命令开始", "正在测试", "工具返回", "2 passed, 1 skipped",
        "工具报错", "命令失败", "1 failed, 3 passed"]
    assert lines == sorted(lines, key=lambda line: line["at"])
    # Same-project shared credentials cannot see this projection.
    key = s.issue_client_key(s.DEFAULT_PROJECT, "submitter", "program", None, None, project=s.DEFAULT_PROJECT)[1]
    assert "executor" not in c.get("/v1/tasks/" + tid, headers={"Authorization": "Bearer " + key}).json()
    blocks = [dict(type="tool_use", name="Read")] * 100 + [dict(type="tool_use", name="Write")]
    send(dict(type="assistant", message=dict(content=blocks)))
    assert [line["text"] for line in detail()["output"]] == ["读取开始"] * 79 + ["写入开始"]
    assert len(json.dumps(detail()).encode()) <= view.MAX_BYTES
    assert c.post(path + "complete", headers=WORKER,
                  json=dict(worker_id="one:w", status="failed", error_code="NO_PROGRESS")).is_success
    claim(c, "two", tid)
    assert detail() == {"output": []}
    assert c.post(path + "progress", headers=WORKER, json=note).status_code == 409


@pytest.mark.parametrize("value", [
    "private\n1 passed", "1 passed\nprivate", "1 passed\r\nsecret", "1 passed\u2028",
    "1 passed https://invalid/?sig=x", "123456 passed", "1 passed\x1b[0m", "1 passed\0",
    [{"type": "thinking", "text": "1 passed"}], [{"type": "text", "text": "1 passed"}] * 2])
def test_summary_whole_result_only(value):
    assert view.summary(value) is None
    assert list(view.unpack('["result","private","error"]')) == ["工具返回", "工具报错"]
    assert list(view.unpack("started")) == ["执行器启动"]


def test_linux_short_window(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu.os, "sysconf", lambda key: 100)
    proc = SimpleNamespace(pid=100, returncode=None)
    tracker = cpu.Tracker()

    def put(pid, parent, birth, ticks, children=""):
        directory = tmp_path / str(pid)
        thread = directory / "task" / str(pid)
        thread.mkdir(exist_ok=True, parents=True)
        (thread / "children").write_text(children)
        fields = ["S", str(parent)] + ["0"] * 18
        fields[11], fields[19] = str(ticks), str(birth)
        (directory / "stat").write_text(f"{pid} (private ) name) " + " ".join(fields))

    def at(t):
        table = cpu.linux_tree(proc.pid, tmp_path)
        return tracker.project(proc, table, "short_window", t)

    put(100, os.getpid(), 1, 30000, "110 120 130")
    put(110, 100, 2, 100)
    put(120, 100, 3, 100)
    put(130, 99, 4, 888)
    assert at(0) is None
    put(100, os.getpid(), 1, 30050, "120 110")
    put(120, 100, 3, 850)
    data = at(5)
    assert data["cpu_basis"] == "short_window"
    assert [(p["number"], p["cpu_percent"]) for p in data["processes"]] == [(0, 10), (2, 150), (1, 0)]
    put(120, 100, 7, 900)  # reused PID, even a larger counter cannot be paired
    assert [p["number"] for p in at(10)["processes"]] == [0, 1]
    assert [p["number"] for p in at(15)["processes"]] == [0, 3, 1]
    assert at(40) is None
    put(100, os.getpid(), 9, 40000)
    assert at(45) is None


def test_mac_birth_fence_and_wire_validation():
    proc = SimpleNamespace(pid=100, returncode=None)
    starts = iter([101, 102, 103, 101, 104])
    def children(pid):
        return {100: [110], 110: [120]}.get(pid, [])

    def run(cmd, **kwargs):
        assert cmd[1:3] == ["-p", "100,110,120"]
        assert cmd[-1] == "pid=,ppid=,pcpu=,stat="
        return SimpleNamespace(stdout=f"100 {os.getpid()} 12.0 R\n110 100 4 S\n120 110 1 S\n")
    table = cpu.mac_tree(proc, run, lambda pid: next(starts), children)
    assert table == {100: (101, 12.0)}  # parent identity changed, grandchild excluded too
    table = cpu.mac_tree(proc, run, lambda pid: pid + 1, children)
    tracker = cpu.Tracker()
    data = tracker.project(proc, table, "macos_ps", 1)
    def clean(value):
        return view.clean_sample(value, "2000-01-01T00:00:00.000000Z",
                                 lambda offset=0: "2000" if offset else "2099")
    assert clean(data) == data
    assert [r["number"] for r in data["processes"]] == [0, 1, 2]
    assert clean(data | {"cpu_basis": "secret"}) is None
    for extra in [dict(number=True), dict(number=0), dict(number=2), dict(pid=123), dict(number=100000)]:
        rows = [dict(row) for row in data["processes"]]
        rows[1].update(extra)
        assert clean(data | dict(processes=rows)) is None
    missing = cpu.mac_tree(proc, run, lambda pid: None if pid == 120 else pid + 1, children)
    assert 120 not in missing


def test_sampler_platform_switches(monkeypatch):
    proc = SimpleNamespace(pid=100, returncode=None, executor_tracker=cpu.Tracker())
    tables = iter([{100: (20, 1), 110: (21, 2)}, {100: (20, 2), 110: (21, 3)}])
    ticks = iter([1, 6, 11])
    monkeypatch.setattr(cpu, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(cpu, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(cpu, "linux_tree", lambda pid: next(tables))
    assert cpu.sample(proc) is None
    point = cpu.sample(proc)
    assert point["cpu_basis"] == "short_window"
    assert point["processes"][1] == dict(name="child", number=1, cpu_percent=20.0)
    proc.executor_tracker.reset_root()
    monkeypatch.setattr(cpu, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(cpu, "mac_tree", lambda p: {100: (30, 15.1), 110: (31, 8.8)})
    point = cpu.sample(proc)
    assert point["cpu_basis"] == "macos_ps"
    assert point["processes"][1] == dict(name="child", number=2, cpu_percent=8.8)
    proc.returncode = 0
    assert cpu.sample(proc) is None
