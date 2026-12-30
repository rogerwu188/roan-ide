"""Read only a synthetic repository. Never use the scheduler's real repository credentials."""
from pathlib import Path

import pytest

from test_cont_quota_acceptance import rt  # noqa: F401
from test_merge_inbox import setup, message, run, assign, inbox
from test_push_backup import git, origin, commit  # noqa: F401
from server import merge_reconcile as check


@pytest.mark.parametrize("result,expected", [
    ((0, "a" * 40 + "\n"), "clean"),
    ((1, "a" * 40 + "\nfile\n"), "conflict"),
    ((1, "a" * 40 + "\n"), None),
    ((128, ""), None),
    (None, None),
])
def test_merge_tree_requires_a_valid_result(tmp_path, monkeypatch, result, expected):
    def run(root, *args, **kwargs):
        assert "merge-tree" in args and kwargs["with_status"]
        return result

    monkeypatch.setattr(check.base_refs, "_git", run)
    assert check._preview_status(tmp_path, "b" * 40, "c" * 40) == expected


def test_preview_without_write_tree(origin, monkeypatch):
    """Exercise the old Git path even on hosts with a newer Git."""
    lines = "one\ntwo\nthree\nfour\nfive\n"
    commit(origin, "report", lines)
    git(origin, "switch", "-qc", "topic")
    source = commit(origin, "report", lines.replace("one", "ONE"))
    git(origin, "switch", "-q", "main")
    tip = commit(origin, "report", lines.replace("five", "FIVE"))
    m = dict(repo="demo/repo", branch="topic", commit_sha=source)
    original = check.base_refs._git
    folders = []
    fail = False

    def run(root, *args, **kwargs):
        if "merge-tree" in args:
            return 129, ""
        if "merge-recursive" in args:
            folder = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--work-tree=")))
            folders.append(folder)
            assert not list(folder.iterdir())
            if fail:
                return 1, ""  # no unmerged entries in the index
        return original(root, *args, **kwargs)

    monkeypatch.setattr(check, "remote", lambda _: str(origin))
    monkeypatch.setattr(check.base_refs, "_git", run)
    assert check.preview(m, "main") == {"status": "clean", "main_commit": tip}
    tip = commit(origin, "report", lines.replace("one", "1"))
    assert check.preview(m, "main") == {"status": "conflict", "main_commit": tip}
    fail = True
    assert check.preview(m, "main") == {"status": "unknown"}
    assert len(folders) == 3 and all(not folder.exists() for folder in folders)
    assert git(origin, "rev-parse", "HEAD") == tip and not git(origin, "status", "--porcelain")


@pytest.mark.parametrize("branch,status", [("main", "unknown"), ("topic", "changed")])
def test_preview_discards_stale_result(origin, monkeypatch, branch, status):
    git(origin, "switch", "-qc", "topic")
    source = commit(origin, "feature", "initial")
    git(origin, "switch", "-q", branch)

    def during_merge(*args):
        commit(origin, "later", "new tip")
        return "clean"

    monkeypatch.setattr(check, "remote", lambda _: str(origin))
    monkeypatch.setattr(check, "_preview_status", during_merge)
    m = dict(repo="demo/repo", branch="topic", commit_sha=source)
    assert check.preview(m, "main") == {"status": status}


def test_mainline_and_equivalence(rt, origin, monkeypatch):
    s, c, people = setup(rt)
    key = people["bob"][1]
    monkeypatch.setattr(check, "remote", lambda _: str(origin))
    base = git(origin, "rev-parse", "HEAD")
    first = commit(origin, "direct", "done")
    git(origin, "switch", "-qc", "branch")
    branch = commit(origin, "second", "merged by normal merge")
    git(origin, "switch", "-q", "main")
    git(origin, "merge", "--no-ff", "--no-edit", branch)
    merge = git(origin, "rev-parse", "HEAD")
    git(origin, "switch", "-qc", "squash")
    commit(origin, "third", "squashed change one")
    squashed = commit(origin, "fourth", "squashed change two")
    extra = commit(origin, "extra", "not included")
    git(origin, "switch", "-q", "main")
    git(origin, "merge", "--squash", squashed)
    squash = commit(origin, "other", "unrelated work")
    tip = commit(origin, "later", "not the integration commit")
    tids = [run(c, key, base=b, head=h) for b, h in
            [(base, first), (first, branch), (merge, squashed), (merge, extra)]]
    mid = message(c, key, tids[2])["id"]
    refs = git(origin, "show-ref")
    assert check.reconcile(s) == 3 and check.reconcile(s) == 0
    assert git(origin, "rev-parse", "HEAD") == tip and git(origin, "show-ref") == refs
    assert git(origin, "status", "--porcelain") == ""
    assert [s.merge_queue.task_merge(tid)["merged_commit"] for tid in tids] == [first, merge, squash, None]
    assert s.get_task(mid)["status"] == "succeeded"
    assert s.merge_queue.task_merge(tids[3])["state"] == "pending"


def test_claim_while_scanning(rt, monkeypatch):
    s, c, people = setup(rt)
    key, ai = people["bob"][1], assign(c)
    tid = run(c, key)
    message(c, key, tid)
    notice, = inbox(c, ai)

    def race(url, main, rows):
        assert c.post(f"/v1/tasks/{notice['id']}/ack", headers=ai).is_success
        return {tid: "a" * 40}

    monkeypatch.setattr(check, "inspect_remote", race)
    assert check.reconcile(s) == 0 and s.merge_queue.task_merge(tid)["state"] == "pending"


def test_cherry_pick_keeps_other_edits_in_same_file(origin):
    lines = "one\n2\n3\n4\n5\n6\n7\n8\n9\nten\n"
    base = commit(origin, "report", lines)
    git(origin, "switch", "-qc", "feature")
    source = commit(origin, "report", lines.replace("one", "ONE"))
    git(origin, "switch", "-q", "main")
    commit(origin, "report", lines.replace("ten", "TEN"))
    rows = [dict(line_id="report", commit_sha=source, base_commit=base)]
    assert check.inspect_remote(str(origin), "main", rows) == {}
    git(origin, "cherry-pick", source)
    applied = git(origin, "rev-parse", "HEAD")
    tip = commit(origin, "report", lines.replace("ten", "TEN").replace("one", "ONE").replace("8", "eight"))
    assert check.inspect_remote(str(origin), "main", rows) == {"report": applied}
    assert git(origin, "rev-parse", "HEAD") == tip


def test_between_the_full_passes_only_a_moved_main_is_read(rt, origin, monkeypatch):
    s, c, people = setup(rt)
    monkeypatch.setattr(check, "remote", lambda _: str(origin))
    monkeypatch.setattr(check, "_tips", {})
    base = git(origin, "rev-parse", "HEAD")
    git(origin, "switch", "-qc", "topic")
    source = commit(origin, "feature", "new")
    git(origin, "switch", "-q", "main")
    tid = run(c, people["bob"][1], base=base, head=source)
    looks, look = [], check.inspect_remote
    monkeypatch.setattr(check, "inspect_remote", lambda *args: looks.append(1) or look(*args))
    assert [check.reconcile(s, True) for _ in range(3)] == [0, 0, 0] and len(looks) == 1
    git(origin, "merge", "-q", "--no-ff", "--no-edit", source)
    assert check.reconcile(s, True) == 1 and len(looks) == 2
    assert s.merge_queue.task_merge(tid)["merged_commit"] == git(origin, "rev-parse", "HEAD")
