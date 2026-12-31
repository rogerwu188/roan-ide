"""ROAN IDE local projects end to end: real Git, the real server routes and the real worker, a synthetic executor."""
import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

import workspace_kit as kit
from common import workspace as spec
from test_task_result_usage import ONE, TWO, WORKER, runtime  # noqa: F401
from worker import main, workspace as ws

PNG = b"\x89PNG\r\n\x1a\n\x00\xff\x00\r\n" * 50
CLEAN = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(cwd, *args, data=None, env=None):
    done = subprocess.run(["git", "-c", "core.quotePath=false", *map(str, args)], cwd=cwd, input=data,
                          capture_output=True, env=CLEAN | (env or {}))
    assert done.returncode == 0, (args, done.stderr.decode())
    return done.stdout.decode().strip()


class Ide:
    """What ROAN IDE does on the user's machine."""

    def __init__(self, root: Path, branch="main"):
        self.root = root
        root.mkdir()
        git(root, "init", "-q", "-b", branch)
        git(root, "config", "user.name", "小明")
        git(root, "config", "user.email", "ming@example.com")
        self.branch = branch

    def write(self, **files):
        for name, data in files.items():
            self.put(name, data)

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())

    def commit(self, text="c"):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", text)
        return git(self.root, "rev-parse", "HEAD")

    def snapshot(self, *without) -> tuple:
        """-> (commit, bundle): everything not ignored, without touching the user's index or branch."""
        index = {"GIT_INDEX_FILE": str(self.root / ".git/roan-index")}
        head = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=self.root, capture_output=True,
                              env=CLEAN).stdout.decode().strip()
        git(self.root, "read-tree", *([head] if head else ["--empty"]), env=index)
        git(self.root, "add", "-A", env=index)
        tree = git(self.root, "write-tree", env=index)
        sha = git(self.root, "commit-tree", tree, *(["-p", head] if head else []), "-m", "快照")
        git(self.root, "update-ref", spec.IN_REF, sha)
        out = self.root.parent / f"{self.root.name}.bundle"
        git(self.root, "bundle", "create", out, spec.IN_REF, *("^" + s for s in without))
        return sha, out.read_bytes()

    def take(self, data: bytes) -> str:
        """The result bundle into the project -> its commit."""
        path = self.root.parent / f"{self.root.name}-back.bundle"
        path.write_bytes(data)
        git(self.root, "bundle", "verify", path)
        git(self.root, "fetch", "-q", path, f"+{spec.OUT_REF}:{spec.OUT_REF}")
        return git(self.root, "rev-parse", spec.OUT_REF)

    def file(self, sha, name) -> bytes:
        return subprocess.run(["git", "show", f"{sha}:{name}"], cwd=self.root, capture_output=True, check=True,
                              env=CLEAN).stdout


class Station:
    """A real Worker over the server's own routes; `work` is what the AI does in repo/."""

    def __init__(self, c, monkeypatch, root: Path, wid=TWO):
        root.mkdir(exist_ok=True)
        self.c, self.wid, self.root, self.prompts, self.resumed = c, wid, root, [], []
        self.monkeypatch = monkeypatch
        self.lost = []      # path endings that never get through

        async def post(path, body, **_):
            if any(path.endswith(x) for x in self.lost):
                raise httpx.ConnectError("down")
            return await asyncio.to_thread(lambda: c.post(path, headers=WORKER | {"Content-Type": "application/json"},
                                                         content=json.dumps(body, default=str)))

        self.worker = main.Worker.__new__(main.Worker)
        self.worker.__dict__.update(worker_id=wid, work_root=root, stopping=False, post=post, retrying={},
                                    live_adapters={}, busy_dirs=set(), adapters=["claude_code"], record=lambda *a: None,
                                    forget=lambda *a: None, task_residue=lambda *a: None)

    def run(self, work=None, outcome=None, task=None, crash=False):
        station = self

        class Synthetic(main.ADAPTERS["claude_code"]):
            async def submit(self, prompt, cwd, resume=None):
                station.prompts.append(prompt)
                station.resumed.append(resume)
                station.cwd = Path(cwd)
                try:
                    if work:
                        work(Path(cwd) / "repo")
                except Exception as exc:
                    station.wrong = exc
                    raise
                if crash:
                    raise RuntimeError("boom")

            async def result(self):
                return dict(ok=True, exit_code=0, final_text="做好了", native_session_id="session-1") | (outcome or {})

        self.monkeypatch.setitem(main.ADAPTERS, "claude_code", Synthetic)
        self.monkeypatch.setattr(main, "own_secrets", set)
        task = task or kit.poll(self.c, self.wid)
        assert task, "nothing leased"
        self.wrong = None
        asyncio.run(asyncio.wait_for(self.worker.run_task(task), 120))
        if self.wrong:
            raise self.wrong
        return task


@pytest.fixture
def site(runtime, tmp_path, monkeypatch):  # noqa: F811
    s, c, fake = runtime
    owner, peer = kit.setup(s, c)
    return s, c, fake, owner, peer, Station(c, monkeypatch, tmp_path / "station")


def order(c, headers, ide, *without, repo=None, **extra):
    sha, data = ide.snapshot(*without)
    a = kit.upload(c, headers, data)
    t = kit.submit(c, headers, kit.field(a["id"], sha, ide.branch, repo), adapter="claude_code", **extra)
    return t["id"], sha


def fetch(c, headers, tid):
    w = kit.view(c, headers, tid)["workspace"]
    assert w["state"] == "delivered", w
    r = c.get(w["download_path"], headers=headers, follow_redirects=False)
    data = r.content if r.status_code == 200 else httpx.get(r.headers["location"]).content
    if r.status_code == 200 and data[:1] == b"{":
        data = httpx.get(r.json()["url"]).content
    assert hashlib.sha256(data).hexdigest() == w["sha256"] and len(data) == w["size"]
    return w, data


def test_new_repository_without_remote(site, tmp_path):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "新 游戏", branch="功能/开始")
    ide.put("README.md", "第一版\r\n")
    first = ide.commit("第一个提交")
    ide.put("README.md", "未提交的修改\r\n")
    ide.put("素材/图片 一.png", PNG)
    ide.put(".gitignore", "node_modules/\n*.log\n")
    ide.put("debug.log", "x")
    ide.put("旧文件.txt", "旧")
    tid, head = order(c, owner, ide)

    def work(repo):
        assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""
        assert git(repo, "symbolic-ref", "--short", "HEAD") == "功能/开始" and git(repo, "remote") == ""
        assert git(repo, "log", "--format=%H", "-1", "HEAD^") == first      # the user's history as it was
        assert (repo / "README.md").read_bytes() == "未提交的修改\r\n".encode()
        assert (repo / "素材/图片 一.png").read_bytes() == PNG and not (repo / "debug.log").exists()
        (repo / "游戏.html").write_text("<canvas>\n<script>\n")
        (repo / "素材/图片 二.png").write_bytes(PNG[::-1])
        (repo / "旧文件.txt").unlink()
        (repo / "node_modules").mkdir()
        (repo / "node_modules/x.js").write_text("x")
        os.symlink("游戏.html", repo / "链接")

    station.run(work)
    t = kit.view(c, owner, tid)
    assert t["status"] == "succeeded", t.get("error_msg")
    w, data = fetch(c, owner, tid)
    assert (w["base"], w["files"], w["insertions"], w["deletions"], w["error"]) == (head, 4, 3, 1, None)
    new = ide.take(data)
    assert new == w["head"] and git(ide.root, "rev-parse", new + "^") == head
    assert git(ide.root, "log", "-1", "--format=%an <%ae>|%cn <%ce>", new) == "|".join(["小明 <ming@example.com>"] * 2)
    assert ide.file(new, "素材/图片 二.png") == PNG[::-1] and ide.file(new, "游戏.html") == b"<canvas>\n<script>\n"
    names = git(ide.root, "ls-tree", "-r", "--name-only", new).splitlines()
    assert "旧文件.txt" not in names and not any("node_modules" in n for n in names)
    assert git(ide.root, "ls-tree", new, "链接").startswith("120000")
    # The project is gone from the machine once its changes are with the server; other members see no bundle.
    assert not (station.cwd / "repo").exists() and not list((station.root / ".state/workspace").iterdir())
    assert "repo/" in station.prompts[0]
    assert c.get(w["download_path"], headers=peer, follow_redirects=False).status_code in (403, 404)


def test_repository_without_any_commit(site, tmp_path):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    tid, head = order(c, owner, ide)
    station.run(lambda repo: (repo / "game.py").write_text("print(1)\n"))
    w, data = fetch(c, owner, tid)
    assert git(ide.root, "ls-tree", "-r", "--name-only", ide.take(data)) == "game.py" and w["files"] == 1


def test_remote_with_unpushed_commits(site, tmp_path, monkeypatch):
    s, c, fake, owner, peer, station = site
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", remote)
    ide = Ide(tmp_path / "ide")
    ide.put("a", "pushed")
    pushed = ide.commit()
    git(ide.root, "push", "-q", remote, "main")
    ide.put("b", "local only")
    ide.commit()
    ide.put("c", "untracked")
    tid, head = order(c, owner, ide, pushed, repo="https://github.com/someone/thing")
    asked = []

    def urls(repo, access):
        asked.append((repo, access))
        return [str(remote)]

    monkeypatch.setattr(ws, "_urls", urls)
    monkeypatch.setattr(ws.prep, "_git", local_transport(ws.prep._git))
    before = git(remote, "for-each-ref")
    station.run(lambda repo: (repo / "a").write_text("changed"))
    assert kit.view(c, owner, tid)["status"] == "succeeded", kit.view(c, owner, tid)["error_msg"]
    w, data = fetch(c, owner, tid)
    assert asked == [("https://github.com/someone/thing", "public")]
    assert ide.file(ide.take(data), "a") == b"changed" and git(ide.root, "rev-parse", w["head"] + "^") == head
    assert git(remote, "for-each-ref") == before        # nothing is pushed


def local_transport(run):
    def same(args, **kwargs):
        return run(args, **kwargs | {"network": "file"})
    return same


@pytest.mark.parametrize("repo", [None, "https://github.com/someone/thing"])
def test_missing_prerequisite(site, tmp_path, monkeypatch, repo):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    first = ide.commit()
    ide.put("a", "2")
    tid, _ = order(c, owner, ide, first, repo=repo)
    empty = tmp_path / "empty.git"
    git(tmp_path, "init", "-q", "--bare", empty)
    monkeypatch.setattr(ws, "_urls", lambda *a: [str(empty)])
    monkeypatch.setattr(ws.prep, "_git", local_transport(ws.prep._git))
    station.run()
    t = kit.view(c, owner, tid)
    assert (t["status"], t["error_code"]) == ("failed", spec.PREREQUISITE) and first[:12] in t["error_msg"]
    assert t["workspace"]["state"] == "failed" and not station.prompts
    assert not list((station.root / ".state/workspace").iterdir())


def test_no_changes(site, tmp_path):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, head = order(c, owner, ide)
    before = len(fake.objects)
    station.run()
    w = kit.view(c, owner, tid)["workspace"]
    assert (w["state"], w["base"], w["attachment_id"], w["error"]) == ("unchanged", head, None, None)
    assert len(fake.objects) == before


@pytest.mark.parametrize("how", ["quota", "failed", "crash", "own_commits"])
def test_changes_come_back_however_it_ends(site, tmp_path, how):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, head = order(c, owner, ide)

    def work(repo):
        (repo / "half").write_text("done\n")
        if how == "own_commits":        # commits, another branch, even no .git at all: what counts is the files
            git(repo, "checkout", "-q", "-b", "other")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "AI")

    outcome = {"quota": dict(ok=False, exit_code=1, error_code="QUOTA", error_msg="usage limit reached"),
               "failed": dict(ok=False, exit_code=1)}.get(how)
    station.run(work, outcome, crash=how == "crash")
    row = dict(s.db.one("SELECT status,workspace_result FROM tasks WHERE id=?", tid))
    assert json.loads(row["workspace_result"])["state"] == "delivered", row
    if row["status"] != "queued":
        w, data = fetch(c, owner, tid)
        new = ide.take(data)
        assert ide.file(new, "half") == b"done\n" and git(ide.root, "rev-parse", new + "^") == head


def test_cancelled_by_the_user(site, tmp_path):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, head = order(c, owner, ide)

    def work(repo):
        (repo / "half").write_text("half")
        r = c.post(f"/v1/tasks/{tid}/cancel", headers=owner)
        assert r.is_success, r.text

    station.run(work)
    assert kit.view(c, owner, tid)["status"] == "cancelled"
    w, data = fetch(c, owner, tid)
    assert ide.file(ide.take(data), "half") == b"half" and w["base"] == head


@pytest.mark.parametrize("features", [kit.FEATURES, list(main.WORKER_FEATURES)], ids=["least", "current"])
def test_interrupted_then_another_machine_goes_on(site, tmp_path, monkeypatch, features):
    s, c, fake, owner, peer, station = site
    kit.register(c, features=features)
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    ide.put("b", "1")
    tid, head = order(c, owner, ide)

    def stop(repo):
        (repo / "half").write_text("half\n")
        (repo / "b").unlink()
        station.worker.stopping = True

    station.run(stop, dict(ok=False, exit_code=1), task=kit.poll(c, TWO, features))
    assert c.post("/w/offline", headers=WORKER, json=dict(worker_id=TWO)).is_success
    kit.register(c, host="one", features=features)
    other = Station(c, monkeypatch, tmp_path / "other", ONE)

    def more(repo):
        assert (repo / "half").read_text() == "half\n" and not (repo / "b").exists()
        assert git(repo, "rev-parse", "HEAD") == head
        (repo / "rest").write_text("rest\n")

    task = other.run(more, task=kit.poll(c, ONE, features))
    assert task["id"] == tid and task["workspace"]["partial"]
    w, data = fetch(c, owner, tid)
    new = ide.take(data)
    assert git(ide.root, "rev-parse", new + "^") == head
    assert git(ide.root, "ls-tree", "-r", "--name-only", new).split() == ["a", "half", "rest"]


def test_continue_on_another_machine_and_with_a_new_workspace(site, tmp_path, monkeypatch):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1\n")
    first, head = order(c, owner, ide)
    station.run(lambda repo: (repo / "b").write_text("round one\n"))
    one = ide.take(fetch(c, owner, first)[1])

    # Without a workspace: from the commit of the last result, on a machine that never saw the project.
    second = kit.submit(c, owner, prompt="接着做", continue_from=first)["id"]
    kit.register(c, host="one", features=[*kit.FEATURES, "prep"])
    s.db.run("UPDATE workers SET status='offline' WHERE id=?", TWO)
    other = Station(c, monkeypatch, tmp_path / "other", ONE)

    def work(repo):
        assert git(repo, "rev-parse", "HEAD") == one and (repo / "b").read_text() == "round one\n"
        (repo / "c").write_text("round two\n")

    assert other.run(work)["id"] == second
    w, data = fetch(c, owner, second)
    two = ide.take(data)
    assert w["base"] == one and git(ide.root, "rev-parse", two + "^") == one

    # With one: the user's new state replaces the working tree.
    ide.put("a", "user changed\n")
    ide.put("d", "user added\n")
    new, data = ide.snapshot()
    a = kit.upload(c, owner, data)
    third = kit.submit(c, owner, kit.field(a["id"], new), prompt="再改", continue_from=second)["id"]

    def again(repo):
        assert git(repo, "rev-parse", "HEAD") == new
        assert sorted(p.name for p in repo.iterdir()) == [".git", "a", "d"]
        (repo / "a").write_text("AI\n")

    other.run(again)
    w, data = fetch(c, owner, third)
    assert w["base"] == new and ide.file(ide.take(data), "a") == b"AI\n"


def test_tampered_attachment(site, tmp_path):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, _ = order(c, owner, ide)
    for name, (data, mime) in list(fake.objects.items()):
        fake.objects[name] = (data[:-1] + bytes([data[-1] ^ 1]), mime)
    station.run()
    t = kit.view(c, owner, tid)
    assert (t["status"], t["error_code"]) == ("failed", spec.INVALID), t
    assert "校验" in t["error_msg"] and not station.prompts


@pytest.mark.parametrize("how", ["garbage", "other_head", "damaged_pack", "other_ref"])
def test_bad_bundles(site, tmp_path, how):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    sha, data = ide.snapshot()
    if how == "garbage":
        data = b"not a bundle" * 10
    elif how == "other_head":
        sha = "3" * 40
    elif how == "damaged_pack":
        data = data[:-30] + bytes(30)
    else:
        git(ide.root, "update-ref", "refs/heads/x", sha)
        git(ide.root, "bundle", "create", tmp_path / "x.bundle", "refs/heads/x")
        data = (tmp_path / "x.bundle").read_bytes()
    a = kit.upload(c, owner, data)
    tid = kit.submit(c, owner, kit.field(a["id"], sha), adapter="claude_code")["id"]
    station.run()
    t = kit.view(c, owner, tid)
    assert (t["status"], t["error_code"]) == ("failed", spec.INVALID) and not station.prompts


def test_hooks_filters_and_configuration_never_run(site, tmp_path):
    s, c, fake, owner, peer, station = site
    mark = tmp_path / "ran"
    evil = f"touch {mark}; cat"
    ide = Ide(tmp_path / "ide")
    ide.put("a.txt", "one\r\ntwo\n")
    ide.commit()
    ide.put(".gitattributes", "* filter=evil diff=evil text eol=crlf ident\n")
    ide.put("b.txt", "$Id$\r\n")
    tid, head = order(c, owner, ide)

    def work(repo):
        for name in ("a.txt", "b.txt"):     # the bytes of the commit: no line ends, no $Id$ expanded
            assert (repo / name).read_bytes() == ide.file(head, name)
        for key in ("filter.evil.clean", "filter.evil.smudge", "diff.evil.command", "core.fsmonitor", "core.pager"):
            git(repo, "config", key, evil)
        for hook in ("pre-commit", "post-checkout", "reference-transaction", "post-index-change"):
            path = repo / ".git/hooks" / hook
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"#!/bin/sh\ntouch {mark}\n")
            path.chmod(0o755)
        (repo / "b.txt").write_bytes(b"$Id$\r\nmore\n")
        (repo / ".git/info/attributes").unlink()

    station.run(work)
    w, data = fetch(c, owner, tid)
    assert not mark.exists() and w["files"] == 1
    assert ide.file(ide.take(data), "b.txt") == b"$Id$\r\nmore\n"


def test_nested_repository_comes_back_as_files(site, tmp_path):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put(".gitignore", "*.log\nvendor/\n")
    ide.put("a", "1")
    tid, _ = order(c, owner, ide)

    def work(repo):
        for name in ("game", "vendor/lib"):
            inner = repo / name
            inner.mkdir(parents=True)
            git(inner, "init", "-q")
            (inner / "main.js").write_text("run\n")
            (inner / "x.log").write_text("x")
            (inner / "tmp").mkdir()
            (inner / "tmp/t").write_text("t")
            (inner / ".gitignore").write_text("tmp/\n")

    station.run(work)
    w, data = fetch(c, owner, tid)
    assert git(ide.root, "ls-tree", "-r", "--name-only", ide.take(data)).split() == [
        ".gitignore", "a", "game/.gitignore", "game/main.js"]


def test_repo_replaced_by_a_link_reads_nothing_outside(site, tmp_path):
    s, c, fake, owner, peer, station = site
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "key").write_text("secret")
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, _ = order(c, owner, ide)

    def work(repo):
        repo.rename(repo.with_name("moved"))
        repo.symlink_to(outside)

    station.run(work)
    w = kit.view(c, owner, tid)["workspace"]
    assert w["state"] == "failed" and w["error"] and (outside / "key").exists()


def test_lost_upload_keeps_the_files(site, tmp_path, monkeypatch):
    s, c, fake, owner, peer, station = site
    monkeypatch.setattr(ws, "SEND_SECONDS", 1)
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, _ = order(c, owner, ide)
    station.lost = [f"/w/tasks/{tid}/workspace"]
    station.run(lambda repo: (repo / "b").write_text("only copy"))
    w = kit.view(c, owner, tid)["workspace"]
    assert w["state"] == "failed" and "上传失败" in w["error"]
    assert (station.cwd / "repo/b").read_text() == "only copy"


def test_result_too_large(site, tmp_path, monkeypatch):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, _ = order(c, owner, ide)
    s.db.run("INSERT INTO meta(key, value) VALUES('attach_max_mb', '2')")
    station.run(lambda repo: (repo / "big").write_bytes(os.urandom(3 << 20)))
    w = kit.view(c, owner, tid)["workspace"]
    assert w["state"] == "failed" and "为 3" in w["error"] and "上限 2 MB" in w["error"], w
    page = c.get(f"/v1/tasks/{tid}", headers=owner | {"X-AR-Lang": "en"}).json()["workspace"]
    assert page["error"] == w["error"] and page["error_i18n"]["args"]["limit"] == "2"
    assert (station.cwd / "repo/big").exists()


def test_links_are_renewed_only_for_this_lease(site, tmp_path):
    s, c, fake, owner, peer, station = site
    ide = Ide(tmp_path / "ide")
    ide.put("a", "1")
    tid, _ = order(c, owner, ide)
    task = kit.poll(c)
    aid = task["workspace"]["files"][0]["id"]
    foreign = kit.upload(c, peer)["id"]
    r = c.post(f"/w/tasks/{tid}/input-urls", headers=WORKER, json=kit.lease_of(task) | dict(ids=[aid, foreign]))
    assert list(r.json()["urls"]) == [aid]


def test_public_addresses_never_use_ssh():
    assert ws._urls("git@github.com:o/r.git", "public") and all(
        u.startswith("https://") for u in ws._urls("git@github.com:o/r.git", "public"))
    for bad in ("/etc", "file:///etc", "ext::sh -c x"):
        assert ws._urls(bad, "project") == ws._urls(bad, "public") == []
