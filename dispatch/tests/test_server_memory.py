"""What the server process keeps after a burst (2026-12-28: 285 -> 504 MB in 90 minutes)."""
import threading

import pytest

from server import app as s, heap


def test_idle_readers_are_bounded(tmp_path):
    db = s.DB(str(tmp_path / "x.db"))
    try:
        n, seen, errors = 10, [], []
        barrier = threading.Barrier(n)

        def read():
            try:
                with db.conn.reading() as conn:
                    barrier.wait(20)       # all at once: each has a connection of its own
                    seen.append((id(conn), conn.execute("SELECT 1").fetchone()[0]))
                    barrier.wait(20)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=read) for _ in range(n)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        assert not errors and len(set(seen)) == n
        assert 1 <= len(db.conn._readers) <= s.READERS_KEPT
        with db.conn.reading() as conn:
            assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] >= 0
    finally:
        db.conn.close()


@pytest.fixture
def libc(monkeypatch):
    calls = []

    class Libc:
        def malloc_trim(self, pad):
            calls.append(pad)

        def mallopt(self, *args):
            calls.append(args)

    monkeypatch.setattr(heap, "_libc", Libc)
    monkeypatch.setattr(heap, "kept", None)
    return calls


def test_trims_only_after_growth(libc, monkeypatch):
    sizes = iter([300, 200, 220, 190, 221, 222, 195])
    monkeypatch.setattr(heap, "used", lambda: next(sizes))
    heap.give_back()                 # 300 -> 200
    assert libc == [0] and heap.kept == 200
    heap.give_back()                 # 220: not enough
    heap.give_back()                 # 190: the new base
    heap.give_back()                 # 221
    assert libc == [0] and heap.kept == 190
    heap.give_back()                 # 222 -> 195
    assert libc == [0, 0] and heap.kept == 195


def test_other_systems(monkeypatch):
    monkeypatch.setattr(heap, "_libc", lambda: None)
    monkeypatch.setattr(heap, "kept", None)
    heap.few_arenas()
    heap.give_back()
    monkeypatch.setattr(heap, "used", lambda: None)
    heap.give_back()
