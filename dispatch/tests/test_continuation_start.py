"""A continuation starts from the commit its parent delivered. Temporary SQLite, file:// Git, synthetic executors."""
import asyncio
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_cont_quota_acceptance import PROJECT, REPO, WORKER, lease, rt, submit, task  # noqa: F401
from worker import main, prep, salvage

W = "one:w"


def git(where, *args):
    return subprocess.check_output(["git", "-C", where, "-c", "user.name=lab", "-c",
                                    "user.email=lab@example.invalid", *args], text=True).strip()


@pytest.fixture
def lab(rt, tmp_path, monkeypatch):
    s, c, key = rt
    for k in list(os.environ):
        if k.startswith("GIT_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("AGENT_RUNTIME_GIT_BASE", tmp_path.as_uri() + "/")
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)
    origin = tmp_path / (REPO + ".git")
    origin.mkdir(parents=True)
    git(origin, "init", "-qb", "main")
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    git(origin, "config", "uploadpack.allowFilter", "true")
    (origin / "source").write_text("base")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "base")
    r = SimpleNamespace(s=s, c=c, key=key, origin=origin, base=git(origin, "rev-parse", "HEAD"), seen=[], act=None)

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, resume=None, **kw):
            repo = Path(cwd) / "repo"
            r.seen.append(SimpleNamespace(head=prep.head(repo), prompt=prompt, resume=resume, repo=repo))
            if r.act:
                r.act(repo)

        async def result(self):
            return dict(ok=True, exit_code=0, final_text="done", native_session_id="synthetic")

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    monkeypatch.setattr(main, "own_secrets", set)
    monkeypatch.setattr(main.runtime, "task_env", dict)
    monkeypatch.setattr(main.deps, "prepare", lambda *_: (None, None))
    for name in ("claude_code", "codex"):
        monkeypatch.setitem(main.ADAPTERS, name, Agent)

    def run(wid=W, change=None):
        """One poll and one run on this worker. change: edit the lease as another worker would see it."""
        got = lease(c, wid)
        assert got, "nothing leased"
        if change:
            change(got)
        w = main.Worker.__new__(main.Worker)
        w.__dict__.update(work_root=tmp_path / wid.split(":")[0], worker_id=wid, live_adapters={}, stopping=False,
                          busy_dirs=set(), cleaning={}, retrying={}, adapters=["claude_code", "codex"],
                          procs=Mock(), post=post)
        asyncio.run(w.run_task(got))
        return got
    r.run = run
    return r


def commits(n, tag):
    def act(repo):
        for i in range(n):
            (repo / f"{tag}{i}").write_text(tag)
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", f"{tag} {i}")
    return act


def old_worker(got):
    got.pop("start_from", None)   # 0.5.22 does not know the field


def parent(r, tag="parent", **kw):
    args = dict(prompt=tag, repo=REPO, base_ref=r.base, push=True, task_type="coding", adapter="claude_code") | kw
    if "continue_from" in kw:
        args = dict(prompt=tag) | kw
    tid = submit(r.c, r.key, **args)
    r.act = commits(2, tag)
    r.run()
    r.act = None
    t = r.s.get_task(tid)
    assert t["status"] == "succeeded", t["error_msg"]
    return tid, json.loads(t["result"])["commit_sha"]


def started(r, tid):
    rows = r.s.db.all("SELECT payload FROM events WHERE task_id=? AND kind='started' ORDER BY id", tid)
    return [json.loads(row["payload"]) for row in rows]


@pytest.mark.parametrize("where", ["same", "old_worker", "machine", "executor"])
def test_starts_from_parent_delivery(lab, where):
    """The incident: the parent's base was a fixed commit, and the continuation began there again."""
    r = lab
    root, sha = parent(r, adapter=None if where == "executor" else "claude_code")
    git(r.origin, "commit", "--allow-empty", "-qm", "main moved on")
    wid, extra = W, {}
    if where == "machine":
        r.s.db.run("UPDATE workers SET status='offline' WHERE host='one'")
        wid = "two:w"
    elif where == "executor":
        wid, extra = "one:x", {"adapter": "codex"}
    child = submit(r.c, r.key, prompt="next", continue_from=root, **extra)
    note = f"从父任务 {root} 的提交 {sha[:10]} 开始"
    assert task(r.c, r.key, child)["start_note"] == note           # known before it is leased
    r.act = commits(1, "child")
    got = r.run(wid, old_worker if where == "old_worker" else None)
    assert got["id"] == child and got["base_ref"] == sha != r.base
    assert r.seen[-1].head == sha and (r.seen[-1].repo.parent.name == child)
    view = task(r.c, r.key, child)
    assert view["status"] == "succeeded" and view["result"]["base_commit"] == sha, view
    assert view["base_ref"] == r.base and view["start_note"] == note and not view["start_warning"]
    assert git(r.origin, "merge-base", "--is-ancestor", sha, view["result"]["commit_sha"]) == ""
    event = started(r, child)[-1]
    assert event["repo"]["commit"] == sha
    assert event.get("start_check") == (None if where == "old_worker" else {"commit": sha, "contained": True})
    if where != "old_worker":
        assert root in r.seen[-1].prompt and "父单的改动已在其中" in r.seen[-1].prompt


def test_submitted_while_parent_runs(lab):
    r = lab
    root = submit(r.c, r.key, prompt="p", repo=REPO, base_ref="main", push=True, adapter="claude_code")
    child = []

    def act(repo):
        child.append(submit(r.c, r.key, prompt="next", continue_from=root))
        assert "start_note" not in task(r.c, r.key, child[0])
        commits(1, "p")(repo)
    r.act = act
    r.run()
    r.act = None
    sha = json.loads(r.s.get_task(root)["result"])["commit_sha"]
    r.run()
    assert r.seen[-1].head == sha and task(r.c, r.key, child[0])["base_ref"] == "main"


def test_parallel_retry_checkout_ignores_later_parent_delivery(lab):
    r = lab
    root = submit(r.c, r.key, prompt="parent", repo=REPO, base_ref=r.base, push=True)
    child = []

    def while_running(repo):
        child.append(submit(r.c, r.key, prompt="parallel", continue_from=root))
        first = lease(r.c, "two:w")
        assert first["id"] == child[0] and first["base_ref"] == r.base
        r.s.unlease(child[0], "two:w")
        commits(1, "parent")(repo)

    r.act = while_running
    r.run()
    assert task(r.c, r.key, root)["result"]["commit_sha"] != r.base
    r.act = None
    retry = r.run("two:w")
    assert retry["id"] == child[0] and "start_from" not in retry
    assert r.seen[-1].head == r.base and len(r.seen) == 2
    view = task(r.c, r.key, child[0])
    assert view["status"] == "succeeded" and not view["start_warning"]


def test_nearest_delivered_ancestor(lab):
    r = lab
    root, sha = parent(r)
    quiet = submit(r.c, r.key, prompt="look only", continue_from=root, require_changes=False)
    r.run()
    assert task(r.c, r.key, quiet)["result"]["push"]["pushed"] is False
    failed = submit(r.c, r.key, prompt="breaks", continue_from=quiet, require_changes=False)
    lease(r.c, W)
    assert r.c.post(f"/w/tasks/{failed}/complete", headers=WORKER, json=dict(
        worker_id=W, status="failed", error_code="RUN_TIMEOUT")).is_success
    last = submit(r.c, r.key, prompt="next", continue_from=failed)
    r.run()
    assert r.seen[-1].head == sha
    assert task(r.c, r.key, last)["start_note"] == (
        f"从父任务 {root} 的提交 {sha[:10]} 开始（直接父任务 {failed} 未交付代码）")


def test_nothing_delivered_keeps_base(lab):
    r = lab
    root = submit(r.c, r.key, prompt="look", repo=REPO, base_ref=r.base, push=True, adapter="claude_code")
    r.run()
    git(r.origin, "commit", "--allow-empty", "-qm", "later")
    child = submit(r.c, r.key, prompt="next", continue_from=root)
    got = r.run()
    assert got["base_ref"] == r.seen[-1].head == r.base and "start_from" not in got
    assert "start_note" not in task(r.c, r.key, child)


@pytest.mark.parametrize("ref", ["parent_base", "main"])
def test_explicit_base_is_kept(lab, ref):
    r = lab
    root, sha = parent(r)
    child = submit(r.c, r.key, prompt="next", continue_from=root, require_parent_delivery=True,
                   base_ref=r.base if ref == "parent_base" else "main")
    got = r.run()
    assert r.seen[-1].head == r.base and "start_from" not in got
    view = task(r.c, r.key, child)
    assert view["start_commit"] is None and "start_note" not in view


def test_message_step_and_forwarded_turn(lab):
    """The other entrances copy the parent's base_ref themselves. That is not an explicit choice."""
    r = lab
    root, _ = parent(r)
    first, sha = parent(r, "second", continue_from=root)
    out = r.c.post(f"/v1/tasks/{first}/messages", headers=r.key, json={"prompt": "more"})
    assert out.is_success, out.text
    r.run()
    assert r.seen[-1].head == sha


@pytest.mark.parametrize("old", [False, True])
def test_unavailable_commit_fails(lab, old):
    r = lab
    root, sha = parent(r)
    gone = "e" * 40
    r.s.db.run("UPDATE tasks SET result=replace(result,?,?) WHERE id=?", sha, gone, root)
    r.s.db.run("UPDATE events SET payload=replace(payload,?,?) WHERE task_id=?", sha, gone, root)
    child = submit(r.c, r.key, prompt="next", continue_from=root)
    r.run(change=old_worker if old else None)
    view = task(r.c, r.key, child)
    assert (view["status"], view["error_code"]) == ("failed", "PARENT_COMMIT_UNAVAILABLE")
    assert root in view["error_msg"] and gone in view["error_msg"] and len(r.seen) == 1


def test_worker_refuses_other_checkout(lab):
    r = lab
    root, sha = parent(r)
    child = submit(r.c, r.key, prompt="next", continue_from=root)
    r.run(change=lambda got: got.update(base_ref=r.base))   # whatever the reason the checkout is elsewhere
    view = task(r.c, r.key, child)
    assert (view["status"], view["error_code"]) == ("failed", "START_MISMATCH"), view["error_msg"]
    assert sha[:10] in view["error_msg"] and r.base[:10] in view["error_msg"]
    assert len(r.seen) == 1 and not started(r, child)


def test_shallow_history_is_read_not_guessed(lab, tmp_path):
    r = lab
    _, sha = parent(r)
    branch = next(b for b in git(r.origin, "branch", "--format=%(refname:short)").splitlines() if b != "main")
    git(r.origin, "switch", "-q", branch)
    git(r.origin, "commit", "--allow-empty", "-qm", "on top")
    tip = git(r.origin, "rev-parse", "HEAD")
    git(r.origin, "switch", "-q", "main")
    url = r.origin.as_uri()
    for ref, expected in ((branch, True), ("main", False)):
        dest = tmp_path / ref.replace("/", "-")
        subprocess.check_call(["git", "clone", "-q", "--depth=1", "--branch", ref, url, dest])
        git(dest, "commit", "--allow-empty", "-qm", "local")
        assert prep.contains(dest, sha, url) is expected
    with pytest.raises(prep.PrepError) as e:   # nothing to read it from
        prep.contains(tmp_path / "main", tip, None)
    assert e.value.code == "START_MISMATCH"


def report(r, tid, commit, **extra):
    t = r.s.get_task(tid)
    return r.c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
        worker_id=t["worker_id"], events=[dict(kind="started", payload=dict(
            worker_id=t["worker_id"], repo=dict(dir="repo", commit=commit), **extra))]))


def test_server_warns_for_old_worker(lab):
    r = lab
    root, sha = parent(r)
    child = submit(r.c, r.key, prompt="next", continue_from=root)
    assert lease(r.c, W)["id"] == child
    for _ in range(2):
        assert report(r, child, r.base).is_success
    view = task(r.c, r.key, child)
    assert view["status"] == "running" and sha[:10] in view["start_warning"] and r.base[:10] in view["start_warning"]
    assert r.s.db.one("SELECT count(*) n FROM events WHERE task_id=? AND kind='start_mismatch'", child)["n"] == 1
    rows = r.s.db.all("SELECT payload FROM receipts WHERE task_id=? AND type='start_mismatch'", child)
    assert len(rows) == 1 and json.loads(rows[0]["payload"])["expected"] == sha


@pytest.mark.parametrize("commit,quiet", [("checkpoint", True), ("other", False), (None, False)])
def test_server_accepts_own_later_commit(lab, commit, quiet):
    """A retry resumes on its own commit made on top of the start: no alarm. Anything unproven: an alarm."""
    r = lab
    root, sha = parent(r)
    child = submit(r.c, r.key, prompt="next", continue_from=root)
    own = "c" * 40
    r.s.db.run("UPDATE tasks SET stops=? WHERE id=?", json.dumps([dict(
        reason="QUOTA", detail="synthetic", worker_id=W, published=True, commit_sha=own, base_commit=sha)]), child)
    got = lease(r.c, W)
    assert got["base_ref"] == own and got["start_from"] == {"task": root, "commit": sha}
    assert report(r, child, {"checkpoint": own, "other": "d" * 40}.get(commit)).is_success
    assert bool(task(r.c, r.key, child)["start_warning"]) is not quiet


def test_required_delivery_from_inherited_fixed_base(lab):
    """The declared base stays the parent's: it must not be taken for an explicit repair base at settlement."""
    r = lab
    root, sha = parent(r, task_type="other", require_changes=False)
    child, head = parent(r, "child", continue_from=root, task_type="coding")
    assert r.s.get_task(child)["require_parent_delivery"] == 0
    assert git(r.origin, "rev-parse", head + "~2") == sha


def as_before(r, tid):
    """The row an older server left behind."""
    r.s.db.run("UPDATE tasks SET start_from=NULL,start_commit=NULL,start_warning=NULL WHERE id=?", tid)


def test_audit_is_read_only_and_finds_old_starts(lab, tmp_path, capsys):
    from server import start_point
    r = lab
    root, sha = parent(r)

    def legacy(act, **kw):
        tid = submit(r.c, r.key, prompt="next", continue_from=root, **kw)
        r.act = act
        r.run(change=lambda got: (old_worker(got), got.update(base_ref=r.base)))
        r.act = None
        as_before(r, tid)
        return tid

    def merges(repo):   # what the two comparison orders can have done: the executor fetched the parent itself
        deepen = ["--unshallow"] if (repo / ".git/shallow").exists() else []    # newer workers bring the whole history
        git(repo, "fetch", "-q", *deepen, r.origin.as_uri(), "+refs/heads/*:refs/remotes/o/*")
        git(repo, "merge", "-q", "--ff-only", sha)
        commits(1, "merged")(repo)

    lost = legacy(commits(1, "lost"))
    merged = legacy(merges)
    good, _ = parent(r, "good", continue_from=root)
    as_before(r, good)
    silent = submit(r.c, r.key, prompt="silent", continue_from=root)
    lease(r.c, W)
    as_before(r, silent)
    path = str(tmp_path / "cq.db")
    before = r.s.db.all("SELECT * FROM tasks ORDER BY id")
    capsys.readouterr()
    assert start_point.main(["--db", path, "--mirror", str(r.origin)]) == 0
    rows = {x["task"]: x for x in map(json.loads, capsys.readouterr().out.splitlines())}
    assert set(rows) == {lost, merged, silent}
    assert rows[lost]["verdict"] == rows[merged]["verdict"] == "missing"
    assert rows[lost]["start"] == rows[merged]["start"] == r.base and rows[lost]["parent_commit"] == sha
    assert rows[lost]["commit_contains_parent"] is False and rows[merged]["commit_contains_parent"] is True
    assert rows[silent]["verdict"] == "unknown" and rows[silent]["why"]
    # Without a repository the receipts alone still settle the start.
    assert {x["task"]: x["verdict"] for x in start_point.audit(r.s, "2000")}[lost] == "missing"
    assert start_point.audit(r.s, "2999") == []
    assert r.s.db.all("SELECT * FROM tasks ORDER BY id") == before
    s = start_point.reader(path)
    with pytest.raises(sqlite3.OperationalError):
        s.db.all("DELETE FROM tasks")
    s.db.conn.close()


from test_backlog15_acceptance import pool  # noqa: E402,F401


@pytest.mark.parametrize("explicit", [False, True])
def test_workbench_turn(pool, explicit):  # noqa: F811
    """The page's own submission path: inherited unless the member typed a base."""
    from server import app as s
    from test_backlog15_acceptance import A, PROJECT as project, REPO
    from test_wb_turns import send
    repo = REPO["repo"]
    s.project_repositories.grant(s.db, project, repo, repo)
    p = pool
    p.register(A)
    first = send(p, "first", repo=repo, base_ref="main", push=True)
    p.take(A, first["id"])
    sha = "5" * 40
    p.request(f"/w/tasks/{first['id']}/complete", worker_id=A, status="succeeded", result=dict(
        commit_sha=sha, base_commit="4" * 40, push=dict(pushed=True, branch="ar/" + first["id"], commit_sha=sha)))
    # base_ref_from in a request is not believed.
    second = send(p, "second", **({"base_ref": "main"} if explicit else {"base_ref_from": "explicit"}))
    got = p.take(A, second["id"])
    assert got["base_ref"] == ("main" if explicit else sha)
    assert got.get("start_from") == (None if explicit else {"task": first["id"], "commit": sha})


def test_forwarded_additions_start_from_parent(lab):
    """An addition still unread when its order ends moves to an automatic order, which copies the parent's row."""
    r = lab
    root, sha = parent(r)
    db = r.s.db
    from server import task_append
    cols = {c["name"]: c for c in db.all("PRAGMA table_info(task_additions)")}
    row = dict(id="ap_synthetic", task_id=root, seq=1, state="pending")
    for name, c in cols.items():
        if name not in row and c["notnull"] and c["dflt_value"] is None:
            row[name] = 0 if "INT" in c["type"].upper() else "x"
    db.run(f"INSERT INTO task_additions({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values())
    task_append._forward(r.s, r.s.get_task(root), r.s.now())
    child = db.one("SELECT * FROM tasks WHERE continued_from=?", root)
    assert child["title"] == "接续未处理的追加" and child["base_ref"] == r.base
    db.run("DELETE FROM task_additions")   # delivering it needs a worker feature this lab does not model
    got = r.run()
    assert got["id"] == child["id"] and got["base_ref"] == r.seen[-1].head == sha
