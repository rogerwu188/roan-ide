"""Regressions for the f9fc4a5e1 review:

1. outputs/: which files belong to this order (new, or changed in content) is settled before the 20-file cap,
   so same-content rewrites never push a new file out; files past the cap are reported as not delivered and
   the local originals are kept.
2. history: each turn has its own managed `.ar-history-<turn>` directory with an ownership marker. An empty
   manifest changes nothing; a user's `.ar-history`, links, foreign or edited directories are never removed or
   overwritten; uncommitted work in a checkout stays as it was.

Synthetic temporary directories only.
"""
import asyncio
import hashlib
import json
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from worker import attachments as att
from worker import resguard, wb_history

from test_backlog15_acceptance import pool as synthetic_pool  # noqa: F401
from test_wb_history import rig, write_outputs  # noqa: F401
from test_wb_turns import pool, send  # noqa: F401

SCOPE = "a" * 64
OTHER_SCOPE = "b" * 64
T1, T2, T3 = "t_" + "1" * 16, "t_" + "2" * 16, "t_" + "3" * 16


def _uploader(folder, baseline, overflow=None):
    sent, events = [], []

    async def post(path, body):
        if path.endswith("/attachments"):
            sent.append(body["name"])
            n = len(sent)
            return httpx.Response(201, json={"id": f"a_{n}", "name": body["name"],
                                             "upload": {"url": f"https://storage.invalid/{n}"}})
        return httpx.Response(200, json={})

    async def emit(kind, payload):
        events.append(payload)

    async def failed(name, snap, transient, detail):
        raise AssertionError(detail)

    done = asyncio.run(att.upload_outputs(folder, post, "t_1", "w", 1 << 20, emit, failed,
                                          baseline=baseline, overflow=overflow))
    return done, sent, events


@pytest.fixture
def no_put(monkeypatch):
    monkeypatch.setattr(att, "_put", lambda url, data, mime: "e")


def test_same_content_rewrites_never_take_a_slot(tmp_path, no_put):
    out = tmp_path / "outputs"
    out.mkdir()
    for i in range(20):
        (out / f"a{i:02d}.html").write_text(f"earlier {i}")
    (out / "z-edit.html").write_text("v1")
    base = att.output_baseline(tmp_path)
    time.sleep(0.01)
    for i in range(20):   # the agent rewrites every earlier file with the very same bytes (new inode/mtime)
        p = out / f"a{i:02d}.html"
        p.unlink()
        p.write_text(f"earlier {i}")
    (out / "z-edit.html").unlink()
    (out / "z-edit.html").write_text("v2")      # same size, different content: this order's file
    (out / "zz-new.html").write_text("the 21st file, sorted last")
    overflow = []
    done, sent, events = _uploader(tmp_path, base, overflow)
    assert sent == ["z-edit.html", "zz-new.html"] and [d["file"] for d in done] == sent
    assert overflow == [] and not any(e.get("skipped") for e in events)


def test_past_the_cap_goes_into_one_zip(tmp_path, no_put):
    out = tmp_path / "outputs"
    out.mkdir()
    for i in range(23):
        (out / f"f{i:02d}.txt").write_text(f"product {i}")
    overflow = []
    done, sent, events = _uploader(tmp_path, {}, overflow)
    assert len(done) == att.MAX_OUTPUTS + 1 == 21 and done[-1]["name"] == "其余产物-3件.zip" and not done[-1]["file"]
    assert overflow == [] and not any(e.get("skipped") for e in events) and events[-1]["packed"] == 3
    assert all((out / f"f{i:02d}.txt").read_text() == f"product {i}" for i in range(23))   # originals untouched
    assert sorted(x.name for x in out.iterdir()) == [f"f{i:02d}.txt" for i in range(23)]   # the zip is not put there


def _spec(*files):
    return {"scope": SCOPE, "files": list(files), "bytes": 1 << 20, "seconds": 10}


def _cached(tmp_path, name, data, fid):
    cache = tmp_path / "cache"
    cache.mkdir(exist_ok=True)
    sha = hashlib.sha256(data).hexdigest()
    (cache / sha).write_bytes(data)
    return {"id": fid, "name": name, "size": len(data), "sha256": sha, "task_id": "t_prev"}, cache / sha


def _tree(root):
    return sorted((str(p.relative_to(root)), p.is_symlink() or p.is_dir() or p.read_bytes())
                  for p in root.rglob("*"))


def test_empty_manifest_changes_nothing(tmp_path):
    work = tmp_path / "work"
    (work / ".ar-history").mkdir(parents=True)
    (work / ".ar-history/user-notes.md").write_text("the user's own directory")
    f, src = _cached(tmp_path, "a.txt", b"alpha", "a_1")
    wb_history.materialize(work, _spec(f), {"a_1": src}, T1)
    before = _tree(work)
    assert wb_history.materialize(work, _spec(), {}, T2) == []
    assert wb_history.materialize(work, _spec(f), {}, T3) == []
    assert _tree(work) == before
    assert (work / ".ar-history/user-notes.md").read_text() == "the user's own directory"


def test_turns_use_their_own_managed_directory(tmp_path):
    work = tmp_path / "work"
    (work / ".ar-history").mkdir(parents=True)
    (work / ".ar-history/keep.txt").write_text("legacy or user content")
    f, src = _cached(tmp_path, "a.txt", b"alpha", "a_1")
    rows = wb_history.materialize(work, _spec(f), {"a_1": src}, T1)
    assert rows[0]["path"].startswith(f".ar-history-{T1}/") and (work / rows[0]["path"]).read_bytes() == b"alpha"
    marker = json.loads((work / f".ar-history-{T1}" / wb_history.MARKER).read_text())
    assert marker["scope"] == SCOPE and marker["turn"] == T1
    rows = wb_history.materialize(work, _spec(f), {"a_1": src}, T2)
    # The unchanged earlier turn is released; the user's directory is never touched.
    assert not (work / f".ar-history-{T1}").exists() and (work / rows[0]["path"]).read_bytes() == b"alpha"
    assert (work / ".ar-history/keep.txt").read_text() == "legacy or user content"


def test_unclear_ownership_is_never_removed_or_overwritten(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    f, src = _cached(tmp_path, "a.txt", b"alpha", "a_1")
    # An earlier managed directory the agent edited, one with an extra file, a foreign scope, and a link.
    edited = work / f".ar-history-{T1}"
    wb_history.materialize(work, _spec(f), {"a_1": src}, T1)
    next(p for p in edited.iterdir() if p.name != wb_history.MARKER).write_text("edited by the agent")
    other = work / (".ar-history-t_" + "4" * 16)
    other.mkdir()
    (other / wb_history.MARKER).write_text(json.dumps({"scope": OTHER_SCOPE, "turn": "t_" + "4" * 16, "files": {}}))
    unmarked = work / (".ar-history-t_" + "5" * 16)
    unmarked.mkdir()
    (unmarked / "mine.txt").write_text("no marker")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("not ours")
    (work / (".ar-history-t_" + "6" * 16)).symlink_to(outside, target_is_directory=True)
    wb_history.materialize(work, _spec(f), {"a_1": src}, T2)
    assert edited.is_dir() and any(p.read_text() == "edited by the agent" for p in edited.iterdir())
    assert other.is_dir() and (unmarked / "mine.txt").read_text() == "no marker"
    assert (outside / "precious.txt").read_text() == "not ours"
    assert sorted(p.name for p in outside.iterdir()) == ["precious.txt"]
    # This turn's own name taken by a link or a foreign directory: a warning, nothing written there.
    (work / f".ar-history-{T3}").symlink_to(outside, target_is_directory=True)
    with pytest.raises(wb_history.Unavailable):
        wb_history.materialize(work, _spec(f), {"a_1": src}, T3)
    assert sorted(p.name for p in outside.iterdir()) == ["precious.txt"]
    with pytest.raises(wb_history.Unavailable):
        wb_history.materialize(work, _spec(f), {"a_1": src}, "t_" + "5" * 16)
    assert sorted(p.name for p in unmarked.iterdir()) == ["mine.txt"]


def test_same_turn_retry_replaces_only_its_own_files(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    f, src = _cached(tmp_path, "a.txt", b"alpha", "a_1")
    wb_history.materialize(work, _spec(f), {"a_1": src}, T1)
    rows = wb_history.materialize(work, _spec(f), {"a_1": src}, T1)
    assert [r["path"] for r in rows] == [f".ar-history-{T1}/t_prev-a.txt"]


def test_checkout_keeps_uncommitted_state(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()

    def git(*args):
        return subprocess.run(["git", "-c", "user.email=test@example.invalid", "-c", "user.name=test", *args],
                              cwd=work, check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    (work / ".ar-history").mkdir()
    (work / ".ar-history/tracked.md").write_text("committed by the user")
    git("add", "-A")
    git("commit", "-qm", "user content")
    (work / ".ar-history/tracked.md").write_text("uncommitted edit")
    (work / "draft.txt").write_text("untracked work")
    status = git("status", "--porcelain")
    f, src = _cached(tmp_path, "a.txt", b"alpha", "a_1")
    assert wb_history.materialize(work, _spec(), {}, T1) == []
    assert git("status", "--porcelain") == status
    rows = wb_history.materialize(work, _spec(f), {"a_1": src}, T2)
    assert rows and resguard.exclude_from_git(work, wb_history.EXCLUDE)
    assert git("status", "--porcelain") == status          # history stays out of `git add -A`
    assert (work / ".ar-history/tracked.md").read_text() == "uncommitted edit"
    assert (work / "draft.txt").read_text() == "untracked work"


def test_worker_packs_the_rest(rig):
    """A real run_task with synthetic storage: 22 products -> 20 uploaded one by one and
    the two others in one zip; the next turn starts with a clean outputs/."""
    rig.machine("alpha:w")
    rig.script.append(write_outputs(**{f"p{i:02d}.html": f"page {i}".encode() for i in range(22)}))
    task = send(rig.p, "make many pages")
    got, view = rig.run("alpha:w", task["id"])
    cwd = rig.prompts[-1][1]
    assert view["status"] == "succeeded", view
    result = view.get("result") or {}
    assert "outputs_incomplete" not in result and result["outputs_note"]["packed"] == 2
    assert len(result["outputs"]) == 21
    assert (cwd / "outputs/p20.html").read_bytes() == b"page 20" and (cwd / "outputs/p21.html").exists()

    # The next turn starts with a clean outputs/; the files that never went up are kept on this machine.
    rig.script.append(write_outputs(**{"next.html": b"next turn"}))
    got, view = rig.run("alpha:w", send(rig.p, "add one more")["id"])
    result = view.get("result") or {}
    assert view["status"] == "succeeded" and result.get("outputs") == ["next.html"], result
    assert "outputs_incomplete" not in result
    assert rig.prompts[-1][1] != cwd
    kept = list(cwd.glob("outputs/p2[01].html"))
    assert sorted(p.read_bytes() for p in kept) == [b"page 20", b"page 21"]
