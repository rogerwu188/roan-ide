"""Synthetic temporary roots only. No remote, no user processes or production mounts."""
import os
import subprocess
import time
from pathlib import Path

import pytest

from worker import clean_policy, cleanup, deep_cleanup as deep, homecache, resguard


def age(path):
    stamp = time.time() - homecache.TMP_AGE - 60
    for child in [*path.rglob("*"), path]:
        os.utime(child, (stamp, stamp), follow_symlinks=False)
    return path


@pytest.fixture
def roots(tmp_path, monkeypatch):
    tmp, shm = tmp_path / "tmp", tmp_path / "shm"
    tmp.mkdir()
    shm.mkdir()
    monkeypatch.setattr(deep, "TMP_ROOT", tmp)
    monkeypatch.setattr(deep, "SHM_ROOT", shm)
    monkeypatch.setattr(homecache, "in_use_snapshot", set)
    return tmp, shm, cleanup.Policy(tmp_path / "work")


def tree(path):
    (path / "sub").mkdir(parents=True)
    (path / "sub/package.json").write_text("{}")
    return age(path)


def test_scratch_age_scope_and_claims(roots, monkeypatch):
    tmp, shm, policy = roots
    clean = [tree(tmp / "tmp.good"), tree(shm / "frames")]
    busy = tree(shm / "active")
    live = tree(tmp / "tmp.t_active-copy")
    new = tree(tmp / "tmp.new")
    os.utime(new / "sub/package.json")
    plain = tmp / "tmp.user"
    plain.mkdir()
    age(plain)
    keep = [live, new, plain, busy, tree(shm / "pulse-shm-1"), tree(tmp / "other")]
    (shm / "linked").symlink_to(clean[0])
    (shm / "file").touch()
    (shm / "history/.claude").mkdir(parents=True)
    keep.append(age(shm / "history"))
    monkeypatch.setattr(clean_policy, "opened", lambda _, strict: not strict)
    with monkeypatch.context() as m:
        m.setattr(os, "getuid", lambda: tmp.stat().st_uid + 1)
        assert not deep.sweep_scratch(policy, list)
    rows = deep.sweep_scratch(policy, lambda: [busy / "sub", policy.work / "t_active"])
    assert {r["path"] for r in rows if r["removed"]} == set(map(str, clean))
    assert all(p.exists() for p in keep) and all(not p.exists() for p in clean)
    assert (shm / "linked").is_symlink() and (shm / "file").exists()


@pytest.mark.parametrize("output,error,rc", [
    (b"p34\nn/elsewhere\n", b"lsof: WARNING: incomplete scan", 0),
    (b"", b"", 0), (b"bad data", b"", 0), (b"p34\nn/elsewhere\n", b"", 1),
    (b"p34\nn{path}/sub/file\n", b"", 0),
])
def test_uncertain_or_occupied_never_removes(roots, monkeypatch, output, error, rc):
    tmp, shm, policy = roots
    p = tree(shm / "keep")
    monkeypatch.setattr(clean_policy, "PROC", tmp / "missing")

    def probe(cmd, **kw):
        assert cmd[0] == "lsof" and kw["capture_output"] and kw["check"]
        result = subprocess.CompletedProcess(cmd, rc, output.replace(b"{path}", os.fsencode(p)), error)
        result.check_returncode()
        return result

    monkeypatch.setattr(subprocess, "run", probe)
    assert deep.sweep_scratch(policy, list)[0]["removed"] == 0 and p.exists()


def test_late_claim_and_unknown(roots, monkeypatch):
    tmp, shm, policy = roots
    p = tree(shm / "held")
    monkeypatch.setattr(clean_policy, "opened", lambda *a, **kw: False)
    claims = iter([[], [p]])
    assert not deep.sweep_scratch(policy, lambda: next(claims))[0]["removed"]
    for unknown in (None, homecache.UNKNOWN, {str(p / "sub/package.json")}):
        monkeypatch.setattr(homecache, "in_use_snapshot", lambda: unknown)
        assert not deep.sweep_scratch(policy, list)[0]["removed"]
    assert p.exists()


def test_private_tmp_visible_in_receipt(roots, monkeypatch):
    from server import app
    tmp, shm, policy = roots
    p = tree(tmp / "tmp.untouched")
    with monkeypatch.context() as m:
        m.setattr(deep.sys, "platform", "linux")
        m.setattr(deep, "TMP_ROOT", Path("/tmp"))
        m.setattr(Path, "read_text", lambda _: "27 24 8:1 /tmp/systemd-private-xyz/tmp /tmp rw - ext4 /dev/foo rw")
        msg = deep.tmp_visibility()
    assert "私有 /tmp" in msg and "未清理" in msg
    monkeypatch.setattr(deep, "tmp_visibility", lambda: msg)
    assert app.cleanup_steps(deep.sweep_scratch(policy, list))[0]["note"] == msg
    assert p.exists()


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=t@example.invalid", *args],
                   cwd=repo, check=True, capture_output=True)


@pytest.mark.parametrize("case", ["clean", "dirty", "untracked", "staged", "side", "unpublished", "no_remote"])
def test_checkout_safety(roots, monkeypatch, case):
    from server import app
    tmp, shm, policy = roots
    p = (shm / "copy" if case in ("side", "dirty") else tmp / "tmp.copy")
    repo = p / "nested" if case in ("dirty", "clean") else p
    repo.mkdir(parents=True)
    git(repo, "init", "-qb", "main")
    (repo / "file").write_text("published")
    git(repo, "add", "file")
    git(repo, "commit", "-qm", "published")
    if case != "no_remote":
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    if case == "untracked":
        (repo / "draft").write_text("keep")
    elif case in ("dirty", "staged"):
        (repo / "file").write_text("edit")
        if case == "staged":
            git(repo, "add", "file")
    elif case in ("side", "unpublished"):
        git(repo, "switch", "-qc", "extra")
        git(repo, "commit", "--allow-empty", "-qm", "local")
        if case == "side":
            git(repo, "switch", "-q", "main")
    age(p)
    monkeypatch.setattr(clean_policy, "opened", lambda *a, **kw: False)
    row, = app.cleanup_steps(deep.sweep_scratch(policy, list))
    assert row["path"] == str(p) and row["bytes"] > 0
    if case == "clean":
        assert not p.exists() and row["removed"] == 1
    else:
        assert p.exists() and row["removed"] == 0
        assert ("有改动" if case in ("dirty", "staged", "untracked") else "未推送") in row["note"]


def test_shm_directory_never_bypasses_gate(roots):
    tmp, shm, policy = roots
    tracker = resguard.Tracker(tmp / "state", shm_root=shm, proc_root=tmp / "proc")
    tracker.start("mine")
    (shm / "data").mkdir()
    tracker.tasks["mine"]["shm"] = ["data"]
    assert tracker.active_shm() == [shm / "data"]
    assert tracker._clear_shm("mine", set()) == (0, 0) and (shm / "data").is_dir()


def test_admin_receipt_keeps_sizes_and_visibility_without_cross_project_paths():
    from server import app
    notice = "执行器使用私有 /tmp，真实 /tmp 不可见，未清理"
    steps = app.cleanup_steps([
        dict(name="/tmp", removed=0, freed_bytes=0, note=notice),
        dict(name="共享内存目录", path="/dev/shm/private-copy", bytes=1256, removed=0,
             freed_bytes=0, note="保留，未推送")])
    report = dict(free_bytes=0, target_bytes=100000000, cache_steps=steps)
    msg = app.goal_prompt(report)
    assert notice in msg and "private-copy" in msg and "1256 B" in msg and "未推送" in msg
    assert list(app.scratch_notes(steps)) == [notice]


def test_replaced_after_check_is_not_deleted(roots, monkeypatch):
    tmp, shm, policy = roots
    p = tree(tmp / "tmp.switch")
    monkeypatch.setattr(clean_policy, "opened", lambda *a, **kw: False)

    def replace(_):
        p.rename(tmp / "kept")
        tree(p)
        return type("Disk", (), {"free": 10})

    monkeypatch.setattr(deep.shutil, "disk_usage", replace)
    assert not deep.sweep_scratch(policy, list)[0]["removed"] and p.exists()
