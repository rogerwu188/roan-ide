"""Disposable Git objects, local ASGI and an in-memory output store. No remote writes."""
import asyncio
import subprocess
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from test_code_delivery import A, B, W, finish
from test_cont_quota_acceptance import PROJECT, REPO, WORKER, lease, rt, submit, task
from worker import attachments, main, prep


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), "-c", "user.name=Test", "-c",
                           "user.email=test@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name, content):
    (repo / name).write_text(content)
    git(repo, "add", name)
    git(repo, "commit", "-qm", "work")
    return prep.head(repo)


@pytest.fixture
def origin(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    source = tmp_path / "source"
    git(tmp_path, "init", "-q", "-b", "main", str(source))
    commit(source, "base", "baseline")
    return source


@pytest.mark.parametrize("mode", ["reject", "success", "credential", "upload_error", "disabled", "custom"])
def test_periodic_and_final_delivery(rt, origin, tmp_path, monkeypatch, mode):
    s, c, key = rt
    mirror = tmp_path / "mirror"
    git(tmp_path, "init", "-q", "--bare", str(mirror))
    git(mirror, "remote", "add", "origin", str(origin))
    monkeypatch.setattr(prep, "ensure_mirror", lambda *_: (mirror, str(origin)))
    monkeypatch.setattr(main.deps, "ensure", lambda *_: None)
    monkeypatch.setattr(main, "PUSH_INTERVAL_SECONDS", 0.03, raising=False)
    stored, pushes, commits = {}, [], []
    first, ended = threading.Event(), threading.Event()
    original = prep._git

    class Store:
        def presign(self, method, key, ttl, query=None):
            return "mem://" + key

        def head_size(self, key):
            return len(stored[key])

    def put(url, data, mime):
        if mode == "upload_error":
            raise attachments.AttachmentError("OUTPUT_UPLOAD", "refused")
        stored[url[len("mem://"):]] = bytes(data)

    def transport(args, cwd=None, **kwargs):
        if args[0] != "push":
            return original(args, cwd=cwd, **kwargs)
        ref, dest = args[-1].split(":")
        pushes.append((ended.is_set(), ref, dest, git(cwd, "show", ref + ":file"), args))
        first.set()
        if ended.is_set() and mode in ("reject", "upload_error"):
            return 1, "rejected"
        return 0, ""

    monkeypatch.setattr(s, "storage", Store)
    monkeypatch.setattr(s, "attachment_key", lambda tid, aid, name: f"{tid}/{aid}/{name}")
    monkeypatch.setattr(attachments, "_put", put)
    monkeypatch.setattr(prep, "_git", transport)
    request = "review/explicit" if mode == "custom" else mode != "disabled"
    tid = submit(c, key, repo=REPO, base_ref="main", push=request, task_type="coding", prompt="implement")
    job = lease(c, W)
    job["attachments"] = []
    own = f"ar/{PROJECT}-{tid}"

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, **kwargs):
            self.repo = Path(cwd) / "repo"
            if mode == "credential":
                commit(self.repo, ".env", "synthetic")
                git(self.repo, "rm", "-q", ".env")
            commits.append(commit(self.repo, "file", "first"))
            (self.repo / "file").write_text("uncommitted")
            git(self.repo, "add", "file")

        async def result(self):
            if mode in ("credential", "disabled"):
                await asyncio.sleep(0.3)
            else:
                await asyncio.to_thread(first.wait, 5)
                await asyncio.sleep(0.1)  # unchanged tip must not be pushed on every tick
            ended.set()
            commits.append(commit(self.repo, "file", "last"))
            (self.repo / "file").write_text("unstaged")
            (self.repo / "draft").write_text("local")
            return dict(ok=True, exit_code=0, final_text="done")

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    monkeypatch.setitem(main.ADAPTERS, "claude_code", Agent)
    w = main.Worker.__new__(main.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id=W, live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=["claude_code"], procs=Mock(), post=post)
    asyncio.run(w.run_task(job))
    row = task(c, key, tid)
    receipt = s.receipts.history(s.db, tid)[-1]
    assert len(commits) == 2, row.get("error_code")
    if mode in ("credential", "disabled"):
        assert not pushes and not stored
        if mode == "credential":
            assert row["error_code"] == "DELIVERY_PUSH_FAILED"
            assert receipt["push_backup"]["status"] == "blocked"
        return
    target = request if mode == "custom" else own
    assert [p[:4] for p in pushes] == [(False, commits[0], "refs/heads/" + own, "first"),
                                       (True, commits[1], "refs/heads/" + target, "last")]
    assert all(not any(flag.startswith(("+", "--force", "--mirror", "--all")) or flag == "-f"
                       for flag in p[-1]) for p in pushes)
    events = s.code_delivery.lease_events(s, {"id": tid}, "push")
    assert len(events) == 1 and events[0] == row["result"]["push"]
    if mode in ("success", "custom"):
        assert row["status"] == "succeeded" and row["delivery"] == "delivered"
        assert not stored and "push_backup" not in receipt
        return
    assert row["error_code"] == "DELIVERY_PUSH_FAILED" and row["delivery"] == "missing"
    assert "commit_sha" not in receipt and "branch" not in receipt
    backup = receipt["push_backup"]
    if mode == "upload_error":
        assert backup["status"] == "failed" and not stored
        assert (w.work_root / job["work_subdir"] / "repo").exists()
        return
    assert backup["status"] == "uploaded" and backup["name"].endswith(".bundle")
    assert backup["name"] in row["result"]["outputs"] and backup["name"] in receipt["error_msg"]
    bundle = tmp_path / "received.bundle"
    (data,) = stored.values()
    bundle.write_bytes(data)
    git(origin, "bundle", "verify", str(bundle))
    git(origin, "fetch", "-q", str(bundle), "refs/heads/" + own)
    assert git(origin, "rev-parse", "FETCH_HEAD") == commits[1]
    assert git(origin, "show", "FETCH_HEAD:file") == "last"
    assert git(origin, "ls-tree", "--name-only", "FETCH_HEAD").splitlines() == ["base", "file"]


def test_legacy_worker_has_no_backup_claim(rt):
    s, c, key = rt
    for pushed in (True, False):
        tid = submit(c, key, repo=REPO, base_ref="main", push=True, task_type="coding", prompt="legacy")
        assert lease(c, W)["id"] == tid
        proof = dict(branch="ar/" + tid, pushed=pushed, commit_sha=B)
        assert finish(c, tid, A, B, push=proof).is_success
        assert task(c, key, tid)["delivery"] == ("delivered" if pushed else "missing")
        assert "push_backup" not in s.receipts.history(s.db, tid)[-1]


def test_bundle_rechecks_credentials_in_history(origin, tmp_path):
    base = prep.head(origin)
    commit(origin, ".env.local", "synthetic")
    git(origin, "rm", "-q", ".env.local")
    head = commit(origin, "file", "safe tip")
    dest = tmp_path / "unsafe.bundle"
    with pytest.raises(prep.PrepError) as error:
        prep.commit_bundle(origin, head, base, "ar/own", dest)
    assert error.value.code == "PUSH_CREDENTIAL" and not dest.exists()


def test_retry_rescue_does_not_publish_withheld_commit(origin, monkeypatch):
    from worker import project_cleanup

    base = prep.head(origin)
    commit(origin, ".env", "synthetic")
    run = project_cleanup.git
    pushes = []

    def local(path, command, *args):
        if command == "ls-remote":
            return base + "\trefs/heads/main"
        if command == "push":
            pushes.append(args)
            return ""
        return run(path, command, *args)

    monkeypatch.setattr(project_cleanup, "git", local)
    result = prep.rescue(origin, str(origin), "t_synthetic")
    assert not pushes and result["error"] == "PUSH_CREDENTIAL"
