"""WB-HIST / WB-LOCAL-OUT: optional workbench history and local-repository outputs.

Real REST lease handlers and a real worker run_task, with synthetic members, storage, executors and temporary
directories only. Nothing here touches a real machine, storage bucket or repository.
"""
import asyncio
import hashlib
import io
import subprocess
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from worker import wb_history

from test_backlog15_acceptance import A, ALICE, B, BOB, CODE, OLD, pool as synthetic_pool  # noqa: F401
from test_wb_turns import pool, send, web  # noqa: F401

FULL = ["slots", "prep", "attachments", "wb_output_isolation", "wb_history"]
URL = "https://storage.invalid/"


def zipped(**files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


BROKEN_ZIP = b"PK\x03\x04 synthetic corrupt archive"


class Rig:
    """Synthetic storage, executors and one worker object per machine."""

    def __init__(self, p, tmp_path, monkeypatch):
        from server import app as s
        from worker import attachments as att
        from worker import main as worker
        self.p, self.s, self.tmp = p, s, tmp_path
        self.objects, self.gets, self.paths, self.slow = {}, [], [], set()
        self.workers, self.prompts, self.script = {}, [], []
        rig = self

        class Storage:
            def presign(self, method, key, ttl, *args):
                return URL + key

            def head_size(self, key):
                return len(rig.objects[URL + key])

        monkeypatch.setattr(s, "storage", lambda: Storage())
        # Single-part uploads in this synthetic storage, whatever an earlier test left in server.attach.
        monkeypatch.setattr(s.attach, "PART_SIZE", 32 * 1024 * 1024)
        monkeypatch.setattr(att, "_put", lambda url, data, mime: rig.objects.__setitem__(url, bytes(data)) or "e")

        class Slow:
            status_code = 200

            def __init__(self, data):
                self.data = data

            def iter_bytes(self, n):
                for i in range(0, len(self.data), 4):
                    time.sleep(0.2)
                    yield self.data[i:i + 4]

        @contextmanager
        def stream(method, url, **kw):
            rig.gets.append(url)
            if url in rig.slow:
                yield Slow(rig.objects[url])
            elif url not in rig.objects:
                yield httpx.Response(404)
            else:
                yield httpx.Response(200, content=rig.objects[url])

        monkeypatch.setattr(httpx, "stream", stream)

        class Agent:
            def __init__(self, emit):
                self.native_ids = set()
                self.diagnostic = ""

            async def submit(self, prompt, cwd, resume=None):
                rig.prompts.append((prompt, Path(cwd)))
                action = rig.script.pop(0) if rig.script else None
                if action:
                    action(Path(cwd))

            async def result(self):
                return dict(ok=True, native_session_id=OLD, final_text="done", exit_code=0)

        monkeypatch.setitem(worker.ADAPTERS, CODE, Agent)
        self.worker = worker

    def machine(self, wid, features=FULL):
        host, name = wid.split(":")
        self.p.request("/w/register", host=host, name=name, adapters=[CODE], features=features)
        self.p.online.add(wid)
        rig = self

        async def post(path, body):
            rig.paths.append(path)
            return rig.p.client.post(path, headers={"Authorization": "Bearer synthetic-worker"}, json=body)

        w = self.worker.Worker.__new__(self.worker.Worker)
        w.__dict__.update(work_root=self.tmp / host, worker_id=wid, live_adapters={}, stopping=False,
                          busy_dirs=set(), retrying={}, adapters=[CODE], procs=Mock(), post=post)
        self.workers[wid] = w
        return w

    def draft(self, name, data, actor=ALICE):
        f = self.p.request("/v1/attachments", headers=web(actor), name=name, size=len(data),
                           sha256=hashlib.sha256(data).hexdigest())
        self.objects[f["upload"]["url"]] = data
        self.p.request(f"/v1/attachments/{f['id']}/complete", headers=web(actor))
        return f

    def run(self, wid, tid, mutate=None):
        got = self.p.take(wid, tid)
        self.p.active.pop(tid)
        self.gets.clear()
        self.paths.clear()
        if mutate:
            got = mutate(got)
        asyncio.run(self.workers[wid].run_task(got))
        return got, self.p.request("/v1/tasks/" + tid, "GET")


@pytest.fixture
def rig(pool, tmp_path, monkeypatch):
    return Rig(pool, tmp_path, monkeypatch)


def write_outputs(**files):
    def act(cwd):
        (cwd / "outputs").mkdir(exist_ok=True)
        for name, data in files.items():
            (cwd / "outputs" / name).write_bytes(data)
    return act


def first_turn(rig, wid=A, actor=ALICE, big=5000):
    """Input zip (unpacked as before), outputs: a page, a corrupt zip and a package above the download budget."""
    brief = rig.draft("brief.zip", zipped(**{"a.txt": "alpha"}), actor)
    rig.script.append(write_outputs(**{"site.html": b"<html>site</html>", "broken.zip": BROKEN_ZIP,
                                       "big.bin": b"B" * big}))
    task = send(rig.p, "make site", actor=actor, attachments=[brief["id"]])
    got, view = rig.run(wid, task["id"])
    assert view["status"] == "succeeded", view
    assert got["wb_history"]["files"] == []      # the first turn already knows its cache scope
    cwd = rig.prompts[-1][1]
    assert (cwd / "attachments/brief/a.txt").read_text() == "alpha"
    return task, cwd


def history_root(cwd):
    """This turn's managed history directory (exactly one: earlier unchanged turns are released)."""
    dirs = [p for p in cwd.iterdir() if p.name.startswith(".ar-history-t_")]
    assert len(dirs) == 1, dirs
    return dirs[0]


def history_dir(cwd):
    return sorted(p.name for p in history_root(cwd).iterdir() if p.name != ".ar-history-owner.json")


def placed(cwd):
    """History files of this turn, or [] when nothing could be placed (no managed directory made)."""
    dirs = [p for p in cwd.iterdir() if p.name.startswith(".ar-history-t_")]
    assert len(dirs) <= 1, dirs
    return history_dir(cwd) if dirs else []


def test_same_machine_three_turns_reuse_without_download(rig, monkeypatch):
    monkeypatch.setattr(rig.s.wb_turns, "HISTORY_BYTES", 1000)
    rig.machine(A)
    root, cwd = first_turn(rig)
    scope_root = rig.tmp / "alpha" / ".wb-history-cache"
    for n, prompt in enumerate(("你输出的结果呢？", "网页地址呢")):
        got, view = rig.run(A, send(rig.p, prompt)["id"])
        assert view["status"] == "succeeded" and not view.get("workbench_warning"), view
        prompt_text, here = rig.prompts[-1]
        assert here == cwd and got["attachments"] == []
        # Every file comes from this machine's verified copies: nothing signed, nothing downloaded.
        assert not rig.gets and not any(p.endswith("/history") for p in rig.paths)
        assert len(got["wb_history"]["files"]) == 4
        names = history_dir(cwd)
        assert len(names) == 4 and any(x.endswith("broken.zip") for x in names)
        assert not any(history_root(cwd).glob("*/")), "history archives are never unpacked"
        assert "可选历史文件" in prompt_text and "未带入" not in prompt_text
        assert "big.bin" in prompt_text  # above the download budget, but already here and verified
        # The current turn's files stay as they were; history never lands in attachments/ or outputs/.
        assert sorted(p.name for p in (cwd / "attachments").iterdir()) == ["brief", "brief.zip"]
        assert not (cwd / "outputs").exists()
        caches = [f for d in scope_root.iterdir() for f in d.iterdir() if f.name != wb_history.LEDGER]
        assert len(caches) == 4, "one cache copy per content, whatever the number of turns"
    # A changed local copy is never trusted by name: only that file is signed and downloaded again.
    cached = next(f for d in scope_root.iterdir() for f in d.iterdir()
                  if f.name != wb_history.LEDGER and f.read_bytes() == b"<html>site</html>")
    cached.write_bytes(b"<html>tampered</html>")
    got, view = rig.run(A, send(rig.p, "again")["id"])
    assert view["status"] == "succeeded"
    assert len(rig.gets) == 1 and rig.paths.count(f"/w/tasks/{got['id']}/history") == 1
    page = next(p for p in (cwd / f".ar-history-{got['id']}").iterdir() if p.name.endswith("site.html"))
    assert page.read_bytes() == b"<html>site</html>"
    # History copies are independent of the cache: the earlier turn's copy kept its bytes, still proves to be
    # ours unchanged and was released, so exactly one managed directory is left.
    assert len([p for p in cwd.iterdir() if p.name.startswith(".ar-history-t_")]) == 1


def test_new_station_bounded_download_and_corrupt_zip(rig, monkeypatch):
    monkeypatch.setattr(rig.s.wb_turns, "HISTORY_BYTES", 1000)
    rig.machine(A)
    rig.machine(B)
    root, cwd_a = first_turn(rig)
    rig.p.block("offline")
    got, view = rig.run(B, send(rig.p, "你输出的结果呢？")["id"])
    assert view["status"] == "succeeded", view
    prompt, cwd = rig.prompts[-1]
    assert cwd != cwd_a and got["attachments"] == []
    # Three files within budget, signed once and downloaded once; the large package is left out with a warning.
    assert len(rig.gets) == 3 and rig.paths.count(f"/w/tasks/{got['id']}/history") == 1
    names = history_dir(cwd)
    assert len(names) == 3 and not any(x.endswith("big.bin") for x in names)
    assert any(x.endswith("broken.zip") for x in names) and not any(p.is_dir() for p in history_root(cwd).iterdir())
    assert "有 1 份可选历史文件未带入" in prompt
    assert "重新上传" in view["workbench_warning"]


def test_slow_history_and_signing_failure_only_warn(rig, monkeypatch):
    monkeypatch.setattr(rig.s.wb_turns, "HISTORY_SECONDS", 0.3)
    rig.machine(A)
    rig.machine(B)
    first_turn(rig, big=10)
    page = next(u for u, d in rig.objects.items() if d == b"<html>site</html>")
    rig.slow.add(page)
    rig.p.block("offline")
    started = time.monotonic()
    got, view = rig.run(B, send(rig.p, "where?")["id"])
    assert view["status"] == "succeeded" and time.monotonic() - started < 10
    # On a slow machine (seen on a Mac) every file can miss the 0.3 s budget: then no managed directory is
    # made at all. Either way the slow page never arrives and the turn still succeeds with a warning.
    assert not any(x.endswith("site.html") for x in placed(rig.prompts[-1][1]))
    assert "未带入" in rig.prompts[-1][0] and view["workbench_warning"]

    # Signing unavailable: still a warning, never a failure.
    def broken(*a, **k):
        raise rig.s.attach.StorageError("synthetic outage")
    monkeypatch.setattr(rig.s, "attach_view", broken)
    rig.slow.clear()
    rig.p.register(A)
    rig.machine("gamma:w")
    rig.p.request("/w/offline", worker_id=B)
    rig.p.online.discard(B)
    got, view = rig.run("gamma:w", send(rig.p, "and now?")["id"])
    assert view["status"] == "succeeded" and not rig.gets
    assert "未带入" in rig.prompts[-1][0] and view["workbench_warning"]


def test_everything_times_out_only_warns(rig, monkeypatch):
    """The Mac case made deterministic: no history file arrives within the budget."""
    monkeypatch.setattr(rig.s.wb_turns, "HISTORY_SECONDS", 0.3)
    rig.machine(A)
    rig.machine(B)
    first_turn(rig, big=10)
    rig.slow.update(u for u, d in rig.objects.items())
    rig.p.block("offline")
    started = time.monotonic()
    got, view = rig.run(B, send(rig.p, "where?")["id"])
    assert view["status"] == "succeeded" and time.monotonic() - started < 10
    cwd = rig.prompts[-1][1]
    assert placed(cwd) == [] and not any(p.name.startswith(".ar-history") for p in cwd.iterdir())
    assert "未带入" in rig.prompts[-1][0] and view["workbench_warning"]


def test_current_inputs_stay_mandatory(rig):
    rig.machine(A)
    first_turn(rig)
    same_name = rig.draft("site.html", b"<html>current</html>")
    got, view = rig.run(A, send(rig.p, "use this", attachments=[same_name["id"]])["id"])
    assert view["status"] == "succeeded"
    cwd = rig.prompts[-1][1]
    assert (cwd / "attachments/site.html").read_bytes() == b"<html>current</html>"
    assert [p.read_bytes() for p in history_root(cwd).glob("*site.html")] == [b"<html>site</html>"]
    # A wrong current input still fails the order before the agent runs, history or not.
    bad = rig.draft("next.txt", b"expected")
    rig.objects[next(u for u, d in rig.objects.items() if d == b"expected")] = b"tampered"
    runs = len(rig.prompts)
    got, view = rig.run(A, send(rig.p, "with file", attachments=[bad["id"]])["id"])
    assert view["status"] == "failed" and view["error_code"] == "ATTACHMENT_SHA256" and len(rig.prompts) == runs
    # And a current archive that cannot be unpacked still fails as before.
    corrupt = rig.draft("input.zip", BROKEN_ZIP)
    got, view = rig.run(A, send(rig.p, "unpack", attachments=[corrupt["id"]])["id"])
    assert view["status"] == "failed" and view["error_code"] == "ATTACHMENT_UNPACK"


def test_old_worker_and_old_server_shapes(rig):
    rig.machine(A)
    rig.machine(B, ["slots", "prep", "attachments", "wb_output_isolation"])  # before wb_history
    first_turn(rig)
    rig.p.block("offline")
    got, view = rig.run(B, send(rig.p, "where?")["id"])
    assert view["status"] == "succeeded"
    assert "wb_history" not in got and got["attachments"] == [] and not rig.gets
    assert "本工位版本不带入历史文件" in rig.prompts[-1][0]

    # An older server lists history among the attachments: a new worker treats it as optional, never unpacks it.
    broken = next(u for u, d in rig.objects.items() if d == BROKEN_ZIP)

    def legacy(task):
        item = dict(id="a_legacy", name="history-t_x-1-broken.zip", size=len(BROKEN_ZIP),
                    sha256=hashlib.sha256(BROKEN_ZIP).hexdigest(), mime="application/zip", url=broken)
        gone = dict(item, id="a_gone", name="history-t_x-2-gone.txt", url=URL + "missing")
        task.pop("wb_history", None)
        return task | {"workbench_continuation": True, "attachments": task["attachments"] + [item, gone],
                       "history_attachment_ids": ["a_legacy", "a_gone"]}
    got, view = rig.run(B, send(rig.p, "older server")["id"], legacy)
    assert view["status"] == "succeeded", view
    cwd = rig.prompts[-1][1]
    assert (cwd / "attachments/history-t_x-1-broken.zip").is_file()
    assert not (cwd / "attachments/history-t_x-1-broken").exists()
    assert view["workbench_warning"]


def test_cache_never_crosses_members(rig):
    rig.machine(A)
    first_turn(rig, actor=ALICE)
    first_turn(rig, actor=BOB)
    got_bob, view = rig.run(A, send(rig.p, "bob again", actor=BOB)["id"])
    got_alice, view = rig.run(A, send(rig.p, "alice again", actor=ALICE)["id"])
    assert got_bob["wb_history"]["scope"] != got_alice["wb_history"]["scope"]
    scopes = sorted(d.name for d in (rig.tmp / "alpha" / ".wb-history-cache").iterdir())
    assert scopes == sorted([got_bob["wb_history"]["scope"], got_alice["wb_history"]["scope"]])
    assert not rig.gets  # each member reused only their own session's copies


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@example.test", "HOME": str(cwd), "PATH": "/usr/bin:/bin"})


def test_local_repository_reports_only_this_orders_outputs(rig):
    """An older lease can name a local worktree. Its outputs/ must not be rotated."""
    repo = rig.tmp / "local-repo"
    (repo / "outputs").mkdir(parents=True)
    (repo / "outputs/readme.txt").write_text("tracked by the repository")
    (repo / "outputs/keep.txt").write_text("also tracked")
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "synthetic", cwd=repo)
    w = rig.machine(A)

    async def git_call(path, *args):
        r = await asyncio.to_thread(subprocess.run, ["git", "-C", str(path), *args], capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr
    w.git = git_call

    def first(cwd):
        (cwd / "outputs/page.html").write_text("new page")
        (cwd / "outputs/keep.txt").write_text("also tracked")       # rewritten, same bytes: not new
    rig.script.append(first)
    # The public API no longer accepts local paths. Exercise the worker with a legacy lease.
    task = send(rig.p, "make page")
    got, view = rig.run(A, task["id"], mutate=lambda t: dict(t, repo=str(repo), base_ref="main"))
    assert view["status"] == "succeeded", view
    assert got["wb_output_isolation"]
    files = [a["name"] for a in view.get("attachments") or rig.p.request(
        f"/v1/tasks/{task['id']}/attachments", "GET").get("attachments", []) if a["role"] == "output"]
    assert files == ["page.html"]
    assert "原有的文件不会随本单上报" in rig.prompts[-1][0]
    assert (repo / "outputs/readme.txt").read_text() == "tracked by the repository"

    # The same baseline rule on a directory that already holds an earlier turn's file.
    from worker import attachments as att
    folder = rig.tmp / "turns"
    (folder / "outputs").mkdir(parents=True)
    (folder / "outputs/old.html").write_text("earlier turn")
    (folder / "outputs/edit.html").write_text("v1")
    base = att.output_baseline(folder)
    time.sleep(0.01)
    (folder / "outputs/edit.html").write_text("v2")
    (folder / "outputs/fresh.html").write_text("this turn")
    sent = []

    async def post(path, body):
        sent.append(body.get("name"))
        return httpx.Response(500)

    async def failed(name, snap, transient, detail):
        pass
    asyncio.run(att.upload_outputs(folder, post, "t_1", "w", 1 << 20, None, failed, baseline=base))
    assert sorted(sent) == ["edit.html", "fresh.html"]
    assert (folder / "outputs/old.html").read_text() == "earlier turn"


def test_previous_outputs_cross_station_verified_and_unpacked(rig):
    for wid in (A, B):
        rig.machine(wid, FULL + ["previous_outputs"])

    def create(cwd):
        folder = cwd / "outputs/海岛/图"
        folder.mkdir(parents=True)
        (folder / "首页.html").write_bytes(b"reef")
        (cwd / "outputs/info.txt").write_text("hello")

    rig.script.append(create)
    root = send(rig.p, "make a folder")
    _, view = rig.run(A, root["id"])
    assert view["status"] == "succeeded"
    rig.p.block("offline")
    got, view = rig.run(B, send(rig.p, "continue")["id"])
    prompt, cwd = rig.prompts[-1]
    assert len(got["previous_outputs"]) == len(rig.gets) == 2
    assert "previous-outputs/" in prompt
    assert (cwd / "previous-outputs/海岛/图/首页.html").read_bytes() == b"reef"
    assert (cwd / "previous-outputs/info.txt").read_text() == "hello"
    assert not view["result"].get("outputs")
    assert view["status"] == "succeeded"
