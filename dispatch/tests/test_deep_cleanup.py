import json
"""Only temporary trees, fixed measurement responses, and an isolated worker."""
import hashlib
import os
import time
from types import SimpleNamespace

from worker import cleanup, deep_cleanup as deep, homecache

GB = deep.GB


def test_measurement_timeout_and_accounting(tmp_path, monkeypatch):
    root = tmp_path / "work"
    (tmp_path / "Library/a").mkdir(parents=True)
    (tmp_path / "Downloads").mkdir()
    (tmp_path / ".cache/example").mkdir(parents=True)
    (tmp_path / ".local/share/large").mkdir(parents=True)

    def run(cmd, timeout):
        assert timeout <= 30
        if cmd[0] == "tmutil":
            return 0, b"Snapshots:\ncom.apple.TimeMachine.2026-12-20-101112.local\n"
        if cmd[0] == "find" or cmd[-1].endswith("/a"):
            return None
        if cmd[-1].endswith("/example"):
            return 1, b""
        # The fake volume has no other roots. Never count the host's /Applications, /opt, etc.
        if not cmd[-1].startswith(str(tmp_path)):
            return 1, b""
        return 0, b"1048576\tx\n"

    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setattr(deep, "VOLUME", volume)
    monkeypatch.setattr(homecache, "run_limited", run)
    disk = SimpleNamespace(total=100 * GB, free=8 * GB, used=90 * GB)
    d = deep.investigate(tmp_path, root, [], disk, mac=True)
    assert any(r.get("status") == "未测完" for r in d["measured"])
    assert any(r.get("status") == "无权限" for r in d["measured"])
    assert any(r["path"].endswith("/large") for r in d["measured"])
    assert any(r.get("count") == 1 and r.get("mtime") for r in d["needs_confirm"])
    assert 84 * GB <= d["unaccounted_bytes"] <= 89 * GB


def test_large_busy(tmp_path):
    busy = tmp_path / "t_1"
    busy.mkdir()
    for p in (busy / "file", tmp_path / "big", tmp_path / "small"):
        with p.open("wb") as stream:
            stream.truncate(GB - (p.name == "small"))
    rows, error = deep.large_files(tmp_path, [busy])
    assert not error and [r["path"] for r in rows] == [str(tmp_path / "big")]


def test_local_rules(tmp_path):
    root = tmp_path / "work"
    root.mkdir()

    def old(p, days):
        os.utime(p, (time.time() - days * 86400,) * 2)
        return p

    def file(rel, days, cwd=root / f"t_{1:016x}"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(cwd)}}) + "\n"
                     if ".codex" in rel else json.dumps({"type": "user", "cwd": str(cwd)}) + "\n")
        return old(p, days)

    # an earlier change / C: the sessions of this worker's tasks (cwd inside the work root) older than 3 days, on every machine
    codex = file(".codex/sessions/x/log.jsonl", 8)
    claude = file(".claude/projects/x/log.jsonl", 15)
    keep = [file(".codex/sessions/new.jsonl", 2), file(".claude/projects/new.jsonl", 2),
            file(".claude/projects/owner.jsonl", 30, cwd=tmp_path / "code"),      # the owner's own session
            file(".codex/sessions/owner.jsonl", 30, cwd=tmp_path),
            file(".claude/projects/old.txt", 18), file(".codex/sessions/open.jsonl", 9)]
    for name in ("s_busy", "s_active", "s_old", "tmp-user", "tmp-worker", "worker-tmp"):
        p = root / name
        p.mkdir()
        old(p, 3)
        if "worker" in name:
            os.close(deep.record_temp(p))
    policy = cleanup.Policy(root, {"s_busy"})
    with keep[-1].open():
        rows = deep.sweep_local(policy, tmp_path, lambda: [root / "s_busy"], {"s_active"}, machine_num=2)
        assert (root / "tmp-worker").exists()
        rows += deep.sweep_recorded(policy, list)
        assert cleanup.own_sessions(tmp_path, root, policy) == 0
    assert all(p.exists() for p in keep)
    assert all((root / n).exists() for n in ("s_busy", "s_active", "tmp-user"))
    assert not any(p.exists() for p in (codex, claude, root / "s_old", root / "tmp-worker", root / "worker-tmp"))
    assert sum(r["removed"] for r in rows) == 5


def test_outputs_only_verified(tmp_path):
    task = tmp_path / f"t_{1:016x}"
    base = task / "outputs"
    base.mkdir(parents=True)
    for name in ("uploaded", "changed", "open", "new"):
        (base / name).write_text(name)
    hashes = {n: [hashlib.sha256(n.encode()).hexdigest()] for n in ("uploaded", "open")}
    hashes["changed"] = hashes["uploaded"]
    facts = dict(status="running", outputs="uploaded", uploaded_hashes=hashes)
    policy = cleanup.Policy(tmp_path)
    assert not deep.uploaded_outputs(policy, task, facts, list)
    facts["status"] = "succeeded"
    with (base / "open").open():
        assert deep.uploaded_outputs(policy, task, facts, list)["removed"] == 1
    assert sorted(x.name for x in base.iterdir()) == ["changed", "new", "open"]


def test_confirmation_guards(tmp_path):
    p = tmp_path / "Downloads"
    p.mkdir()
    child = p / "x"
    child.write_text("mine")
    root = tmp_path / "work"
    row = dict(path=str(p), identity=deep.identity(p))
    scan = dict(id="a", needs_confirm=[row])

    def delete(path=p, token="a", busy=list):
        return deep.confirm_delete(scan, dict(request_id="req", id=token, path=str(path)), tmp_path, root, busy)

    assert delete(tmp_path)["status"] == "已拒绝"
    assert delete(token="b")["status"] == "已拒绝"
    delete(busy=lambda: [child])
    with child.open():
        delete()
    assert child.exists()
    p.rename(tmp_path / "original")
    p.symlink_to(tmp_path / "original")
    delete()
    assert child.exists()
    p.unlink()
    p.mkdir()
    assert delete()["status"] == "路径已变化"
    row["identity"] = deep.identity(p)
    assert delete()["status"] == "已删除" and not p.exists()
    assert delete()["status"] == "已拒绝"


def test_unknown_process_state_and_replaced_temp(tmp_path, monkeypatch):
    root = tmp_path / "work"
    scratch = root / "tmp-example"
    scratch.mkdir(parents=True)
    os.close(deep.record_temp(scratch))
    (scratch / ".ar-created").unlink()
    assert not list(deep.recorded(root))
    log = tmp_path / ".claude/projects/stale.jsonl"
    log.parent.mkdir(parents=True)
    log.touch()
    os.utime(log, (1, 1))
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: None)
    assert not deep.sweep_local(cleanup.Policy(root), tmp_path, list, set(), machine_num=2)
    assert log.exists() and scratch.exists()


def test_confirmation_never_bypasses_repository_or_output_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(homecache, "in_use_snapshot", set)
    home, root = tmp_path, tmp_path / "work"
    downloads = home / "Downloads"
    for name in (".git", "outputs"):
        nested = downloads / name
        nested.mkdir(parents=True)
        draft = nested / "draft"
        draft.write_text("unpublished")
        scan = dict(id="a", needs_confirm=[dict(path=str(downloads), identity=deep.identity(downloads))])
        command = dict(id="a", request_id="req", path=str(downloads))
        assert deep.confirm_delete(scan, command, home, root, list)["status"] == "已拒绝"
        assert draft.read_text() == "unpublished"
        nested.rename(tmp_path / name)


def test_busy_or_unpushed_session_and_local_outputs_survive(tmp_path):
    root = tmp_path / "work"
    for name in ("s_local", "s_repo", "s_open"):
        (root / name).mkdir(parents=True)
    files = [root / "s_local/outputs/draft", root / "s_repo/repo/.git/HEAD", root / "s_open/file"]
    for p in files:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("unpublished")
    for p in root.rglob("*"):
        os.utime(p, (1, 1))
    with files[-1].open():
        assert not deep.sweep_local(cleanup.Policy(root), tmp_path, list, set(), machine_num=1)
    assert all(p.exists() for p in files)
