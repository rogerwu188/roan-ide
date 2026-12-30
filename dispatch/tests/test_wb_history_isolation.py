"""Regressions for the 6d4451839 review (synthetic temporary directories only):

1. History copies, cached files and originals never share an inode: editing one never changes another.
2. The cache is pruned only with evidence (this worker's ledger, file unchanged); an empty manifest removes
   nothing; unknown names, links and subdirectories (in this scope or in a stale one) are never removed.
3. outputs/: a same-size in-place rewrite that keeps the timestamp is still this order's file; the content
   scan runs off the event loop and same-content rewrites still never take one of the 20 slots.
"""
import asyncio
import hashlib
import os
import time

import httpx
import pytest

from worker import attachments as att
from worker import wb_history

SCOPE = "a" * 64
OLD_SCOPE = "c" * 64
T1, T2 = "t_" + "1" * 16, "t_" + "2" * 16


def sha(data):
    return hashlib.sha256(data).hexdigest()


def spec(*files):
    return {"scope": SCOPE, "files": [{"id": f"a_{i}", "name": n, "size": len(d), "sha256": sha(d),
                                       "task_id": "t_" + "9" * 16} for i, (n, d) in enumerate(files)],
            "bytes": 1 << 20, "seconds": 5}


def test_edits_never_cross_copies(tmp_path):
    root, work = tmp_path / "root", tmp_path / "work"
    root.mkdir()
    work.mkdir()
    original = work / "outputs.html"
    data = b"<html>original</html>"
    original.write_bytes(data)
    assert wb_history.remember(root, SCOPE, original, len(data), sha(data))
    s = spec(("site.html", data))
    cache, cached, need, skipped = wb_history.plan(root, s)
    assert need == [] and skipped == []
    cache_file = cached["a_0"]
    assert os.stat(cache_file).st_ino != os.stat(original).st_ino
    rows1 = wb_history.materialize(work, s, cached, T1)
    first = work / rows1[0]["path"]
    assert os.stat(first).st_ino not in (os.stat(cache_file).st_ino, os.stat(original).st_ino)
    first.write_bytes(b"<html>edited by the agent</html>")     # a writable history copy is edited
    assert original.read_bytes() == data and cache_file.read_bytes() == data
    # The edited directory no longer proves to be ours unchanged: kept; the next turn gets a clean copy.
    rows2 = wb_history.materialize(work, s, wb_history.plan(root, s)[1], T2)
    second = work / rows2[0]["path"]
    assert second.read_bytes() == data and first.read_bytes() == b"<html>edited by the agent</html>"
    second.write_bytes(b"x" * len(data))
    assert first.read_bytes() != second.read_bytes() and cache_file.read_bytes() == data
    original.write_bytes(b"<html>rewritten original</html>")
    assert cache_file.read_bytes() == data and wb_history.verified(cache_file, len(data), sha(data))


def _cache_with_unknowns(root):
    d = wb_history.cache_dir(root, SCOPE)
    ours = b"kept by this worker"
    src = root / "src"
    src.write_bytes(ours)
    assert wb_history.remember(root, SCOPE, src, len(ours), sha(ours))
    unknown = d / ("e" * 64)                   # a hex name, but never recorded as ours
    unknown.write_bytes(b"not ours")
    (d / "notes.txt").write_text("someone's note")
    sub = d / "sub"
    sub.mkdir()
    (sub / "deep.txt").write_text("nested")
    (d / "link").symlink_to(src)
    return d, ours, unknown


def test_empty_manifest_removes_nothing_in_cache(tmp_path):
    d, ours, unknown = _cache_with_unknowns(tmp_path)
    before = sorted(p.name for p in d.iterdir())
    wb_history.plan(tmp_path, {"scope": SCOPE, "files": [], "bytes": 0, "seconds": 0})
    assert sorted(p.name for p in d.iterdir()) == before


def test_prune_needs_ledger_and_unchanged_content(tmp_path):
    d, ours, unknown = _cache_with_unknowns(tmp_path)
    edited = b"recorded, then edited"
    src = tmp_path / "src2"
    src.write_bytes(edited)
    assert wb_history.remember(tmp_path, SCOPE, src, len(edited), sha(edited))
    (d / sha(edited)).write_bytes(b"changed afterwards")   # listed in the ledger but no longer unchanged
    wanted = b"what this turn wants"
    wb_history.plan(tmp_path, spec(("w.txt", wanted)))
    left = {p.name for p in d.iterdir()}
    assert sha(ours) not in left                          # ours, unchanged, no longer listed: removed
    assert {unknown.name, "notes.txt", "sub", "link", sha(edited), wb_history.LEDGER} <= left
    assert (d / "sub" / "deep.txt").read_text() == "nested"


def test_stale_scopes_only_lose_proven_files(tmp_path):
    base = tmp_path / wb_history.CACHE
    base.mkdir(mode=0o700)
    old = time.time() - wb_history.STALE_S - 3600

    def stale(name, ledger=True, extra=False):
        d = base / name
        d.mkdir()
        if ledger:
            data = b"old content " + name.encode()
            (tmp_path / "s").write_bytes(data)
            assert wb_history.remember(tmp_path, name, tmp_path / "s", len(data), sha(data))
        if extra:
            (d / "keep").mkdir()
            (d / "keep" / "x").write_text("unknown")
        for p in [d, *d.iterdir()]:
            os.utime(p, (old, old), follow_symlinks=False)
        return d

    proven = stale("d" * 64)
    mixed = stale("e" * 64, extra=True)
    unmarked = stale("f" * 64, ledger=False, extra=True)
    named = stale("not-a-scope", ledger=False, extra=True)
    fresh_ledger = stale("1" * 64)
    os.utime(fresh_ledger / wb_history.LEDGER)          # touched recently: not stale
    wb_history.plan(tmp_path, spec(("w.txt", b"w")))
    assert not proven.exists()
    assert mixed.is_dir() and (mixed / "keep" / "x").read_text() == "unknown"
    assert [p.name for p in mixed.iterdir() if wb_history.HEX64.fullmatch(p.name)] == []
    assert (unmarked / "keep" / "x").exists() and (named / "keep" / "x").exists()
    assert len([p for p in fresh_ledger.iterdir() if p.name != wb_history.LEDGER]) == 1


def _upload(folder, baseline):
    sent = []

    async def post(path, body):
        if path.endswith("/attachments"):
            sent.append(body["name"])
            return httpx.Response(201, json={"id": f"a_{len(sent)}", "name": body["name"],
                                             "upload": {"url": "https://storage.invalid/x"}})
        return httpx.Response(200, json={})

    async def failed(name, snap, transient, detail):
        raise AssertionError(detail)

    done = asyncio.run(att.upload_outputs(folder, post, "t_1", "w", 1 << 20, None, failed, baseline=baseline))
    return done, sent


@pytest.fixture
def no_put(monkeypatch):
    monkeypatch.setattr(att, "_put", lambda url, data, mime: "e")


def test_in_place_rewrite_keeping_timestamp_is_delivered(tmp_path, no_put):
    out = tmp_path / "outputs"
    out.mkdir()
    for i in range(20):
        (out / f"a{i:02d}.html").write_text(f"earlier {i}")
    (out / "report.html").write_text("version 1")
    base = att.output_baseline(tmp_path)
    for i in range(20):   # same bytes written in place, timestamp put back: not this order's
        p = out / f"a{i:02d}.html"
        st = p.stat()
        with open(p, "r+b") as f:
            f.write(f"earlier {i}".encode())
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    p = out / "report.html"
    st = p.stat()
    with open(p, "r+b") as f:              # same inode, same size, new content, old timestamp
        f.write(b"version 2")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = p.stat()
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == base["report.html"][:3]
    done, sent = _upload(tmp_path, base)
    assert sent == ["report.html"] and [d["file"] for d in done] == sent


def test_content_scan_does_not_block_the_loop(tmp_path, no_put, monkeypatch):
    out = tmp_path / "outputs"
    out.mkdir()
    for i in range(4):
        (out / f"f{i}.bin").write_bytes(b"same %d" % i)
    base = att.output_baseline(tmp_path)
    real = hashlib.sha256

    class Slow:
        def __init__(self, *a):
            self.h = real(*a)

        def update(self, data):
            time.sleep(0.15)           # a large file on a slow disk
            self.h.update(data)

        def hexdigest(self):
            return self.h.hexdigest()

    monkeypatch.setattr(att.hashlib, "sha256", Slow)
    gaps = []

    async def heartbeat(stop):
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    async def post(path, body):
        raise AssertionError("nothing new to upload")

    async def main():
        stop = asyncio.Event()
        beat = asyncio.create_task(heartbeat(stop))
        done = await att.upload_outputs(tmp_path, post, "t_1", "w", 1 << 20, None, None, baseline=base)
        stop.set()
        await beat
        return done

    assert asyncio.run(main()) == []
    assert len(gaps) > 10 and max(gaps) < 0.12, max(gaps)
