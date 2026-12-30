f"""example-change (2026-12-22, {2:d}#: 4.4 GB free, 69 finished directories kept, 63 as 会话最新): below the cleanup target the
code copy of a finished task kept for continuation goes when it is clean and on the remote; a small resume record
stays. Temporary directories, synthetic repositories and a local file:// remote only."""
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from common import disk_goal
from worker import cleanup, salvage
from worker.clean_policy import Policy

GB = disk_goal.GB
SLUG = "synth-org/strip-repo"
LOW = (3 * GB, 100 * GB)          # under the target (20 GB), above the 2 GB alert line


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@x", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def lab(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("GIT_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("AGENT_RUNTIME_GIT_BASE", tmp_path.as_uri() + "/")
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)
    origin = tmp_path / (SLUG + ".git")
    origin.mkdir(parents=True)
    git(origin, "init", "-q", "--bare", "-b", "main")
    seed = tmp_path / "seed"
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "a.txt").write_text("base\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "base")
    git(seed, "push", "-q", str(origin), "main")
    root = tmp_path / "work"
    (root / "projects/default").mkdir(parents=True)
    policy = Policy(root, set())
    made = {}

    def task(n, *, push=True, age_h=30.0):
        tid = f"t_{n:016x}"
        path = root / "projects/default" / tid
        path.mkdir()
        repo = path / "repo"
        git(path, "clone", "-q", str(origin), "repo")
        git(repo, "checkout", "-qb", f"ar/default-{tid}")
        (repo / "work.txt").write_text(f"work {n}\n" * 1000)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", f"work {n}")
        if push:
            git(repo, "push", "-q", "origin", "HEAD")
        (path / "outputs").mkdir()
        (path / "outputs/report.md").write_text("not uploaded yet")
        (path / "note").write_text("session context")
        when = time.time() - age_h * 3600
        for p in [path, *path.rglob("*")]:
            os.utime(p, (when, when), follow_symlinks=False)
        facts = {"status": "succeeded", "finished_age_s": int(age_h * 3600), "session_latest": True,
                 "receipt": git(repo, "rev-parse", "HEAD"), "repo": SLUG, "outputs": "none"}
        made[n] = (path, facts)
        return path, facts

    return dict(root=root, policy=policy, task=task, origin=origin, made=made)


def entry(path, facts, code="session_latest"):
    return path, facts, time.time() - cleanup.age(path), code


def summary(policy):
    return policy.finished


def test_clean_and_pushed_checkout_goes_resume_record_stays(lab):
    path, facts = lab["task"](1)
    head = facts["receipt"]
    cleanup.strip_kept(lab["policy"], [entry(path, facts)], lambda: LOW)
    assert not (path / "repo").exists()
    record = json.loads((path / cleanup.RESUME_FILE).read_text())
    assert record["commit"] == head and record["branch"] == f"ar/default-{path.name}" and record["task_id"] == path.name
    assert cleanup.resume_marker(path, record["branch"]) == head
    assert cleanup.resume_marker(path, "ar/other") is None
    assert (path / "outputs/report.md").read_text() == "not uploaded yet"      # not delivered: stays
    assert (path / "note").read_text() == "session context"
    assert not list(path.glob(cleanup.STRIP_PREFIX + "*"))
    s = summary(lab["policy"])
    assert s["checkout_removed"] == 1 and s["checkout_freed_bytes"] > 0
    text = cleanup.finished_text(s)
    assert "代码副本：删除 1 份，释放 " in text and "保留 0 份" in text


@pytest.mark.parametrize("case", ["untracked", "modified", "staged", "ignored", "stash", "unpushed", "receipt",
                                  "detached", "remote_gone"])
def test_kept_with_reason(lab, case):
    path, facts = lab["task"](2, push=case != "unpushed")
    repo = path / "repo"
    expected = {"untracked": "dirty", "modified": "dirty", "staged": "dirty", "ignored": "dirty", "stash": "dirty",
                "unpushed": "unpushed_kept", "receipt": "unverifiable", "detached": "unverifiable",
                "remote_gone": "unverifiable"}[case]
    if case == "untracked":
        (repo / "new.txt").write_text("x")
    elif case == "modified":
        (repo / "a.txt").write_text("changed")
    elif case == "staged":
        (repo / "a.txt").write_text("changed")
        git(repo, "add", "a.txt")
    elif case == "ignored":
        (repo / ".gitignore").write_text(".env\n")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-qm", "ignore")
        git(repo, "push", "-q", "origin", "HEAD")
        facts["receipt"] = git(repo, "rev-parse", "HEAD")
        (repo / ".env").write_text("SECRET=1")
    elif case == "stash":
        (repo / "a.txt").write_text("changed")
        git(repo, "stash", "-q")
    elif case == "receipt":
        facts["receipt"] = None
    elif case == "detached":
        git(repo, "checkout", "-q", "--detach")
    elif case == "remote_gone":
        lab["origin"].rename(lab["origin"].with_name("gone.git"))
    cleanup.strip_kept(lab["policy"], [entry(path, facts)], lambda: LOW)
    assert (repo / ".git").is_dir() and not (path / cleanup.RESUME_FILE).exists()
    s = summary(lab["policy"])
    assert s.get("checkout_removed", 0) == 0
    assert s["checkout_kept"] == [{"task": path.name, "bytes": s["checkout_kept"][0]["bytes"], "reason": expected}]
    assert s["checkout_kept"][0]["bytes"] is None and "未测" in cleanup.finished_text(s)
    assert f"{path.name}（" in cleanup.finished_text(s) and cleanup.STRIP_LABELS[expected] in cleanup.finished_text(s)


def test_rebuildable_ignored_files_do_not_hold(lab):
    path, facts = lab["task"](3)
    repo = path / "repo"
    (repo / ".gitignore").write_text("__pycache__/\nnode_modules/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    git(repo, "push", "-q", "origin", "HEAD")
    facts["receipt"] = git(repo, "rev-parse", "HEAD")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__/a.pyc").write_bytes(b"x")
    (repo / "node_modules/x").mkdir(parents=True)
    cleanup.strip_kept(lab["policy"], [entry(path, facts)], lambda: LOW)
    assert not (path / "repo").exists() and summary(lab["policy"])["checkout_removed"] == 1


def test_running_or_open_directories_untouched(lab):
    busy_path, busy_facts = lab["task"](4)
    open_path, open_facts = lab["task"](5)
    policy = Policy(lab["root"], {busy_path.name})
    proc = subprocess.Popen(["sleep", "30"], cwd=open_path / "repo")
    try:
        cleanup.strip_kept(policy, [entry(busy_path, busy_facts), entry(open_path, open_facts)], lambda: LOW)
    finally:
        proc.kill()
        proc.wait()
    assert (busy_path / "repo/.git").is_dir() and (open_path / "repo/.git").is_dir()
    assert policy.finished["checkout_kept_reasons"] == {"running": 2}


def test_oldest_first_until_the_target(lab):
    # under 24 hours since the end (2026-12-22: from then on a checkout goes whatever the disk; test_rules78)
    old, f_old = lab["task"](6, age_h=20)
    mid, f_mid = lab["task"](7, age_h=15)
    new, f_new = lab["task"](8, age_h=10)
    calls = []

    def room():   # the target is met once one checkout has gone
        calls.append(1)
        return (3 * GB, 100 * GB) if not lab["policy"].finished.get("checkout_removed") else (30 * GB, 100 * GB)
    lab["policy"].finished = cleanup.finished_summary(lab["policy"])
    cleanup.strip_kept(lab["policy"], [entry(new, f_new), entry(old, f_old), entry(mid, f_mid)], room)
    assert not (old / "repo").exists()
    assert (mid / "repo/.git").is_dir() and (new / "repo/.git").is_dir()
    assert lab["policy"].finished["checkout_removed"] == 1


def test_above_target_nothing_and_recent_only_below_alert(lab):
    path, facts = lab["task"](9, age_h=1)
    cleanup.strip_kept(lab["policy"], [entry(path, facts, "retention")], lambda: (30 * GB, 100 * GB))
    cleanup.strip_kept(lab["policy"], [entry(path, facts, "retention")], lambda: LOW)
    assert (path / "repo/.git").is_dir()                          # finished under 2 hours, 3 GB free: stays
    other, f_other = lab["task"](10, age_h=10)
    cleanup.strip_kept(lab["policy"], [entry(other, f_other)], lambda: (30 * GB, 100 * GB))
    assert (other / "repo/.git").is_dir()                         # above the target, under 24 hours: stays
    cleanup.strip_kept(lab["policy"], [entry(path, facts, "retention")], lambda: (1 * GB, 100 * GB))
    assert not (path / "repo").exists()                           # below the 2 GB alert line
    for code in ("outputs_pending", "not_finished", "unknown"):
        third, f_third = lab["task"](11 + len(code), age_h=10)
        cleanup.strip_kept(lab["policy"], [entry(third, f_third, code)], lambda: (1 * GB, 100 * GB))
        assert (third / "repo/.git").is_dir()


def test_shallow_worker_checkout(lab):
    """Worker checkouts are shallow clones of the machine cache: that alone does not hold them."""
    path, facts = lab["task"](20)
    shallow = path / "shallow"
    git(path, "clone", "-q", "--depth", "1", "-b", f"ar/default-{path.name}", lab["origin"].as_uri(), str(shallow))
    import shutil
    shutil.rmtree(path / "repo")
    shallow.rename(path / "repo")
    assert (path / "repo/.git/shallow").exists()
    cleanup.strip_kept(lab["policy"], [entry(path, facts)], lambda: LOW)
    assert not (path / "repo").exists() and summary(lab["policy"])["checkout_removed"] == 1
