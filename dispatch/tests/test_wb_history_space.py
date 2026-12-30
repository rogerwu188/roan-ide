"""WB-HIST disk room: cache writes, downloads and per-turn copies of cache hits are checked against the actual bytes
to write and the free space. Too little room only skips that optional copy with a note; the order goes on, and a
hard-linked (writable elsewhere) cache file is never reused. Offline: temp directories, synthetic downloads only.
"""
import errno
import hashlib
import os
import time
from contextlib import contextmanager

import httpx
import pytest

from worker import wb_history

from test_backlog15_acceptance import A, pool as synthetic_pool  # noqa: F401
from test_wb_history import first_turn, rig  # noqa: F401
from test_wb_turns import pool, send  # noqa: F401

SCOPE = "c" * 64
DATA = b"history bytes"
SHA = hashlib.sha256(DATA).hexdigest()


def entry(fid="a_1"):
    return {"id": fid, "task_id": "t_" + "1" * 16, "name": "page.html", "size": len(DATA), "sha256": SHA}


@pytest.fixture
def no_room(monkeypatch):
    monkeypatch.setattr(wb_history, "KEEP_FREE_BYTES", 1 << 62)


def leftovers(d):
    return sorted(p.name for p in d.iterdir() if p.name != wb_history.LEDGER)


def test_room_counts_the_bytes_to_write(tmp_path, monkeypatch):
    free = 10_000
    monkeypatch.setattr(wb_history.shutil, "disk_usage", lambda p: type("Usage", (), {"free": free})())
    monkeypatch.setattr(wb_history, "KEEP_FREE_BYTES", 1000)
    assert wb_history.room(tmp_path, 9000) and not wb_history.room(tmp_path, 9001)

    def broken(p):
        raise OSError(errno.EIO, "unknown")
    monkeypatch.setattr(wb_history.shutil, "disk_usage", broken)
    assert not wb_history.room(tmp_path, 1)   # unknown free space: the optional copy is not made


def test_download_skipped_without_room(tmp_path, monkeypatch, no_room):
    d = wb_history.cache_dir(tmp_path, SCOPE)
    calls = []

    @contextmanager
    def stream(*a, **kw):
        calls.append(a)
        yield httpx.Response(200, content=DATA)

    monkeypatch.setattr(httpx, "stream", stream)
    space = []
    got, failed = wb_history.download(d, [entry() | {"url": "https://storage.invalid/x"}], time.monotonic() + 5,
                                      space)
    assert got == {} and failed == ["a_1"] and space == ["a_1"] and not calls
    assert leftovers(d) == []


def test_download_disk_full_midway_leaves_nothing(tmp_path, monkeypatch):
    d = wb_history.cache_dir(tmp_path, SCOPE)

    class Full:
        status_code = 200

        def iter_bytes(self, n):
            yield DATA[:4]
            raise OSError(errno.ENOSPC, "No space left on device")

    @contextmanager
    def stream(*a, **kw):
        yield Full()

    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(wb_history, "KEEP_FREE_BYTES", 0)
    space = []
    got, failed = wb_history.download(d, [entry() | {"url": "https://storage.invalid/x"}], time.monotonic() + 5,
                                      space)
    assert got == {} and failed == ["a_1"] and space == ["a_1"]
    assert leftovers(d) == []      # the temporary file is gone, no partial cache entry


def test_remember_without_room_keeps_the_order_going(tmp_path, no_room):
    src = tmp_path / "work" / "page.html"
    src.parent.mkdir()
    src.write_bytes(DATA)
    space = []
    assert wb_history.remember(tmp_path, SCOPE, src, len(DATA), SHA, space) is False
    assert space and leftovers(tmp_path / wb_history.CACHE / SCOPE) == []
    assert src.read_bytes() == DATA


def test_place_disk_full_midway(tmp_path, monkeypatch):
    """ENOSPC while copying: nothing is kept, the temp file is removed, `space` is told, no exception escapes."""
    src = tmp_path / "src"
    src.write_bytes(DATA)
    target_dir = tmp_path / "t"
    target_dir.mkdir()
    real = os.fdopen

    class Writer:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

    def fdopen(fd, mode="r", *a, **kw):
        f = real(fd, mode, *a, **kw)
        return Writer(f) if "w" in mode else f

    monkeypatch.setattr(wb_history, "KEEP_FREE_BYTES", 0)
    monkeypatch.setattr(wb_history.os, "fdopen", fdopen)
    space = []
    ok = wb_history._place(src, target_dir / "copy", len(DATA), SHA, space)
    monkeypatch.undo()
    assert ok is False and space == ["copy"] and os.listdir(target_dir) == []


def test_materialize_cache_hit_without_room(tmp_path, no_room):
    d = wb_history.cache_dir(tmp_path, SCOPE)
    (d / SHA).write_bytes(DATA)
    work = tmp_path / "w"
    work.mkdir()
    space = []
    spec = {"scope": SCOPE, "files": [entry()], "bytes": 1000, "seconds": 5}
    rows = wb_history.materialize(work, spec, {"a_1": d / SHA}, "t_" + "2" * 16, space)
    assert rows == [] and space == ["a_1"]
    assert os.listdir(work) == []            # the managed directory made for it is released again
    assert (d / SHA).read_bytes() == DATA     # the cache copy is untouched
    assert wb_history.SPACE_NOTE in wb_history.note(rows, 1, len(space))


def test_hard_linked_cache_file_is_never_reused(tmp_path, monkeypatch):
    monkeypatch.setattr(wb_history, "KEEP_FREE_BYTES", 0)
    d = wb_history.cache_dir(tmp_path, SCOPE)
    outside = tmp_path / "outside.html"      # a writable name elsewhere (e.g. an old build's hard link)
    outside.write_bytes(DATA)
    os.link(outside, d / SHA)
    _, cached, need, _ = wb_history.plan(tmp_path, {"scope": SCOPE, "files": [entry()], "bytes": 1000, "seconds": 5})
    assert cached == {} and [f["id"] for f in need] == ["a_1"]
    src = tmp_path / "verified.html"
    src.write_bytes(DATA)
    assert wb_history.remember(tmp_path, SCOPE, src, len(DATA), SHA)
    assert os.lstat(d / SHA).st_nlink == 1 and os.lstat(outside).st_nlink == 1
    outside.write_bytes(b"edited elsewhere!")   # can no longer change the cache
    assert (d / SHA).read_bytes() == DATA


def test_low_space_history_never_fails_the_turn(rig, monkeypatch):
    """Real lease + real worker run_task: second turn on the same machine with no room for history copies.
    The turn succeeds; the prompt and the prep event say the optional copies were skipped."""
    rig.machine(A)
    first_turn(rig)
    monkeypatch.setattr(wb_history, "KEEP_FREE_BYTES", 1 << 62)
    got, view = rig.run(A, send(rig.p, "你输出的结果呢？")["id"])
    assert view["status"] == "succeeded", view
    prompt, cwd = rig.prompts[-1]
    assert wb_history.SPACE_NOTE in prompt
    assert not [p for p in cwd.iterdir() if p.name.startswith(".ar-history-t_")]
    rows = rig.s.db.all("SELECT payload FROM events WHERE task_id=? AND kind='prep'", got["id"])
    assert any("磁盘余量不足" in (r["payload"] or "") for r in rows)
