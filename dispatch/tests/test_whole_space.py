f"""2026-12-29 ({1:d}#: 66 task directories, 27.12 GB, the receipt said 0.6 GB): the receipt counts every task directory of
every project whatever the round got to, and the workers' own temp directories."""
import os
import time

import pytest

from server import app
from worker import cleanup, tmp_expire


@pytest.fixture
def lab(tmp_path, monkeypatch):
    base = tmp_path / "tmp"
    base.mkdir()
    monkeypatch.setattr(tmp_expire, "FALLBACK_BASE", str(base))
    root = tmp_path / "work"
    for n, project in enumerate(["", "projects/default", "projects/default", "projects/multiagent"]):
        d = root / project / f"t_{n:016x}"
        d.mkdir(parents=True)
        (d / "data").write_bytes(b"x" * 100_000 * (n + 1))
    (root / ".state").mkdir()
    return root, base


def test_all_projects_are_counted_when_the_round_reached_none(lab):
    root, base = lab
    own = tmp_expire.fallback("t_" + "a" * 16, root / ".state")
    old, live = base / f"ar-t_{'b' * 16}-x", base / f"ar-t_{'c' * 16}-x"
    old.mkdir(), live.mkdir()
    (base / "something-else").mkdir()
    (old / "f").write_bytes(b"x" * 50_000)
    policy = cleanup.Policy(root)
    policy.tasks_only = True
    cleanup.whole_space(policy, {"t_" + "c" * 16})
    every, temps = policy.finished["all_dirs"], policy.finished["task_tmp"]
    assert every["n"] == 4 and every["bytes"] >= 1_000_000 and every["unmeasured"] == 0
    assert {k: v["n"] for k, v in every["projects"].items()} == {"": 1, "default": 2, "multiagent": 1}
    assert temps["old"]["n"] == 1 and temps["old"]["bytes"] >= 50_000 and temps["waiting"]["n"] == 1
    assert temps["confirm"] is True and old.exists() and os.path.isdir(own)
    # what was measured is remembered: nothing to walk in the next round
    again = cleanup.Policy(root)
    cleanup.whole_space(again, {"t_" + "c" * 16}, seconds=0)
    assert again.finished["all_dirs"] == every
    said = cleanup.finished_text(policy.finished)
    assert "全部任务目录：4 个" in said and "default 2 个" in said and "等待确认，未删除" in said
    # the server keeps and shows it
    kept = app.cleanup_finished({"removed": 0, "freed_bytes": 0, "kept": 0, **policy.finished})
    assert kept["all_dirs"] == every and kept["task_tmp"] == temps
    said = app.cleanup_finished_text(kept)
    assert "全部项目的任务目录：4 个" in said and "以前留下的任务临时目录：1 个" in said and "等待确认" in said


def test_out_of_time_is_said_as_unmeasured(lab):
    policy = cleanup.Policy(lab[0])
    start = time.monotonic()
    cleanup.whole_space(policy, seconds=0)
    assert time.monotonic() - start < 5
    assert policy.finished["all_dirs"]["unmeasured"] == policy.finished["all_dirs"]["n"] == 4
    assert "4 个未测" in cleanup.finished_text(policy.finished)


def test_server_drops_malformed_counts():
    base = {"removed": 0, "freed_bytes": 0, "kept": 0}
    for bad in (None, [], {"n": -1, "bytes": 0, "unmeasured": 0}, {"n": 1}):
        out = app.cleanup_finished({**base, "all_dirs": bad, "task_tmp": {"removed": 1, "freed_bytes": 1, "old": bad}})
        assert "all_dirs" not in out and "task_tmp" not in out
