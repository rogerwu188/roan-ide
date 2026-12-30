"""Output files in parallel parts: the limits per order and per machine, a cut line, the main site away, memory."""
import asyncio
import hashlib
import os
import subprocess
import sys
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

from upload_store import Site, Store
from worker import attachments as att
from worker import finishing, upload_lanes

PART = 256 << 10


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_UPLOAD_LANES_DIR", str(tmp_path / "lanes"))
    monkeypatch.setattr(upload_lanes, "WAIT_S", 0.01)
    s = Store()
    yield s
    s.close()


@pytest.fixture
def quick(monkeypatch):
    async def sleep(seconds):
        await asyncio.sleep(min(seconds, 0.05))
    monkeypatch.setattr(att, "retry_sleep", sleep)


def order(root, name, **files):
    out = root / name / "outputs"
    out.mkdir(parents=True)
    for n, data in files.items():
        (out / n).write_bytes(data)
    return out.parent


def expected(data, aid="a0"):
    return {f"/{aid}/{i + 1}": [(len(data[o:o + PART]), hashlib.sha256(data[o:o + PART]).hexdigest())]
            for i, o in enumerate(range(0, len(data), PART))}


def send(site, work, **kw):
    return att.upload_outputs(work, site.post, "t_1", "w", 1 << 30, **kw)


def test_four_parts_of_one_file_at_a_time_files_in_turn(store, tmp_path):
    store.first_wave = threading.Barrier(4)
    store.rate = 2 << 20
    a, b = os.urandom(10 * PART + 5), os.urandom(5 * PART)
    site, said = Site(store, PART), []
    done = asyncio.run(send(site, order(tmp_path, "one", a=a, b=b, c=b"small"), progress=lambda *x: said.append(x)))
    assert [d["name"] for d in done] == ["a", "b", "c"]
    assert store.most == 4
    assert store.stored == {**expected(a), **expected(b, "a1"), "/a2": [(5, hashlib.sha256(b"small").hexdigest())]}
    assert [p["n"] for p in site.done["a0"]] == list(range(1, 12))
    assert site.done["a0"][3]["etag"] == '"/a0/4"'
    owner = [p.split("/")[1] for p in store.asked]
    assert owner == sorted(owner)                       # one file after the other
    total = len(a) + len(b) + 5
    assert {x[2] for x in said} == {3} and {x[4] for x in said} == {total}
    assert [x[3] for x in said] == sorted(x[3] for x in said) and said[-1] == ("c", 3, 3, total, total)
    assert ("b", 2, 3, len(a), total) in said


def test_six_on_the_machine_over_orders_and_processes(store, tmp_path):
    store.first_wave = threading.Barrier(6)
    store.rate = 1 << 20
    data = os.urandom(6 * PART)
    works = [order(tmp_path, f"o{i}", f=data) for i in range(3)]

    async def together():
        await asyncio.gather(*(send(Site(store, PART), w) for w in works))
    asyncio.run(together())
    assert store.most == 6

    # another worker process holds five lanes: one is left; it dies: all are free again
    held = subprocess.Popen([sys.executable, "-c", "from worker import upload_lanes as u; import sys\n"
                             "k=[u.take(lambda: False) for _ in range(5)]; print('ok', flush=True); sys.stdin.read()"],
                            cwd=Path(__file__).parents[1], stdout=subprocess.PIPE, stdin=subprocess.PIPE)
    try:
        assert held.stdout.readline() == b"ok\n"
        store.most = 0
        asyncio.run(send(Site(store, PART), order(tmp_path, "beside", f=data)))
        assert store.most == 1
    finally:
        held.stdin.close()
        held.wait(timeout=15)
        held.stdout.close()
    store.most = 0
    store.asked.clear()
    store.first_wave = threading.Barrier(4)
    asyncio.run(send(Site(store, PART), order(tmp_path, "after", f=data)))
    assert store.most == 4


def test_full_lane_set_can_be_cancelled_and_reused(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_UPLOAD_LANES_DIR", str(tmp_path / "lanes"))
    held = [upload_lanes.take(lambda: False) for _ in range(6)]
    until = time.monotonic() + 0.3
    with pytest.raises(upload_lanes.Stopped):
        upload_lanes.take(lambda: time.monotonic() > until)
    held.pop().close()
    held.append(upload_lanes.take(lambda: False))
    for lane in held:
        lane.close()
        lane.close()


def test_broken_lock_directory_retries_without_bypassing_machine_limit(store, tmp_path, monkeypatch):
    blocked = tmp_path / "lanes"
    blocked.write_text("unavailable")
    delays = []

    async def restore(seconds):
        assert not store.asked
        delays.append(seconds)
        blocked.unlink()

    monkeypatch.setattr(att, "retry_sleep", restore)
    site = Site(store, PART)
    result = asyncio.run(send(site, order(tmp_path, "lock", f=b"bytes")))
    assert delays == [1] and len(result) == 1 and store.asked == ["/a0"]
    assert len(site.files) == 1


def test_cut_line_and_site_away_go_on_where_they_were(store, tmp_path, quick):
    store.rate = 4 << 20
    data = os.urandom(12 * PART)
    store.refuse = {"/a0/2": ["cut", 503], "/a0/5": ["cut"]}
    away = []

    def down():                                         # 502 for a while once the first parts are up
        if len(store.stored) >= 4 and not away:
            away.append(time.monotonic() + 1)
        return 502 if away and time.monotonic() < away[0] else None
    site, said = Site(store, PART, down), []
    work = order(tmp_path, "one", f=data)
    done = asyncio.run(send(site, work, progress=lambda *x: said.append(x)))
    assert [d["name"] for d in done] == ["f"] and site.refused > 1
    assert store.stored == expected(data)               # every part arrived exactly once
    assert len(store.asked) == 12 + 3 and len(site.files) == 1 and len(site.done["a0"]) == 12
    assert said[-1][3] == len(data)


def test_main_site_unreachable_for_45_seconds_mid_file(store, tmp_path, monkeypatch):
    # Advance the retry clock, not the worker or any real service.
    clock = [0]
    async def advance(seconds):
        clock[0] += seconds
        await asyncio.sleep(0)
    monkeypatch.setattr(att, "retry_clock", lambda: clock[0])
    monkeypatch.setattr(att, "retry_sleep", advance)
    data = os.urandom(PART * 9)
    down = lambda: 502 if store.stored and clock[0] < 45 else None
    site = Site(store, PART, down)
    result = asyncio.run(send(site, order(tmp_path, "away", f=data)))
    assert len(result) == 1 and clock[0] >= 45 and site.refused > 1
    assert len(site.files) == 1 and store.stored == expected(data)
    assert len(site.done["a0"]) == 9 and len(store.asked) == 9


def test_a_refused_part_ends_the_file_and_the_others(store, tmp_path, quick):
    store.rate = 1 << 20
    store.refuse = {"/a0/1": [403]}
    failures = []

    async def failed(name, snap, transient, detail):
        failures.append((name, transient, detail))
    data = os.urandom(40 * PART)
    t0 = time.monotonic()
    done = asyncio.run(send(Site(store, PART), order(tmp_path, "one", f=data, g=b"next"), failed=failed))
    assert failures == [("f", False, "storage answered 403")] and [d["name"] for d in done] == ["g"]
    assert time.monotonic() - t0 < 4 and len(store.asked) < 12


def test_memory_stays_small_with_real_part_size(store, tmp_path):
    from server import attach
    work = tmp_path / "big"
    (work / "outputs").mkdir(parents=True)
    with (work / "outputs" / "f").open("wb") as f:
        f.truncate(5 * attach.PART_SIZE)
    tracemalloc.start()
    try:
        asyncio.run(send(Site(store, attach.PART_SIZE), work))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(store.stored) == 5 and store.arrived == 5 * attach.PART_SIZE
    print(f"peak {peak / 2**20:.1f} MiB")
    assert peak < 24 << 20                              # one part alone is 32 MiB


def test_reports_only_changes_and_keeps_trying(monkeypatch):
    monkeypatch.setattr(finishing, "REPORT_S", 0.2)
    monkeypatch.setattr(finishing, "LOOK_S", 0.01)
    posts, answers = [], [200, 0, 200]

    async def post(payload):
        posts.append((time.monotonic(), payload))
        code = answers.pop(0) if answers else 200
        if not code:
            raise OSError("away")
        return code

    async def main():
        f = finishing.Finishing(post)
        task = asyncio.create_task(f.run())
        await asyncio.sleep(0.05)
        assert not posts                                # the executor is still at work
        f.begin("the answer")
        f.push()
        await asyncio.sleep(0.05)
        for k in range(30):
            f.upload("x", 1, 1, k, 100)
            await asyncio.sleep(0.01)
        f.upload("x", 1, 1, 12, 100)                    # a part is sent again: not less than before
        await asyncio.sleep(0.8)
        task.cancel()
    asyncio.run(main())
    first, *rest = [p for _, p in posts]
    assert first["stage"] == "push" and first["final_text"] == "the answer"
    assert all("final_text" not in p and p["stage"] == "upload" for p in rest)
    assert rest[-1]["done"] == 29 and len(posts) <= 5   # nothing more once the number stands still
    assert all(b - a >= 0.19 for (a, _), (b, _) in zip(posts, posts[1:]))
    assert finishing.REPORT_S == 0.2
