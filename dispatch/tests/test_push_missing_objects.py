f"""Pushes from a shallow blob:none checkout that merged another branch, whose remote then moved on (t_{1:016x}).
Local Git and file:// remotes only."""
import asyncio
import hashlib
import subprocess
from types import SimpleNamespace

import pytest

from server import fail_reasons
from test_cont_quota_acceptance import PROJECT, rt  # noqa: F401
from test_push_backup import git, origin  # noqa: F401
from test_push_diverged import order, tip  # noqa: F401
from worker import attachments, main, prep, salvage

TID = f"t_{2:016x}"
SIZE = 3000


def save(repo, name, text):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", f"{name} {text[:12].strip()}")
    return prep.head(repo)


def version(n):
    return "".join(f"{n} {i} {hashlib.sha256(f'{n}/{i}'.encode()).hexdigest()}\n" for i in range(SIZE))


def oid(repo, spec):
    return git(repo, "rev-parse", spec)


def absent(repo):
    """What a checkout lacks, asked without the lazy download the task's own Git would do."""
    return {line[1:] for line in git(repo, "rev-list", "--objects", "--missing=print", "HEAD").splitlines()
            if line.startswith("?")}


@pytest.fixture
def merged(tmp_path, monkeypatch):
    """main <- the task's shallow blob:none checkout; `big` changed one file five times and was merged by the task;
    then both remote branches went on, so the remote lists no commit this machine has."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    source, remote, dest = tmp_path / "source", tmp_path / "remote.git", tmp_path / "work" / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(source))
    save(source, "README", "one\n")
    save(source, "app/main.py", "one\n")
    git(source, "checkout", "-qb", "big")
    for n in range(5):
        save(source, "data/big.txt", version(n))
    middle = [oid(source, f"big~{n}:data/big.txt") for n in (4, 3, 2, 1)]
    git(source, "checkout", "-q", "main")
    save(source, "app/main.py", "two\n")
    git(tmp_path, "clone", "-q", "--bare", str(source), str(remote))
    git(remote, "config", "uploadpack.allowFilter", "true")
    git(remote, "config", "uploadpack.allowAnySHA1InWant", "true")
    git(remote, "config", "receive.unpackLimit", "1")        # keep each received pack as it came
    dest.parent.mkdir()
    git(tmp_path, "clone", "-q", "--depth=1", "--no-single-branch", "--filter=blob:none", "--branch=main",
        remote.as_uri(), str(dest))
    start = prep.head(dest)
    git(dest, "checkout", "-qb", "ar/" + TID)
    save(dest, "app/work.py", "work\n")
    git(dest, "fetch", "-q", "--filter=blob:none", "--depth=200", "origin", "big")
    git(dest, "merge", "-q", "--no-edit", "-Xours", "--allow-unrelated-histories", "FETCH_HEAD")
    sha = save(dest, "app/work.py", "more work\n")
    assert set(middle) <= absent(dest), "fixture: the versions in between must not be here"
    for branch in ("big", "main"):
        git(source, "checkout", "-q", branch)
        save(source, f"later-{branch}", "the remote moved on\n")
        git(source, "push", "-q", str(remote), branch)
    before = set((remote / "objects/pack").glob("*.idx"))

    def received():
        return {line.split()[0] for idx in set((remote / "objects/pack").glob("*.idx")) - before
                for line in git(remote, "verify-pack", "-v", str(idx)).splitlines() if len(line.split()) > 3}

    return SimpleNamespace(source=source, remote=remote, dest=dest, start=start, sha=sha, middle=middle,
                           url=remote.as_uri(), received=received)


def lose(m, *, on_remote):
    """A commit going back to a version which was never downloaded: the push does have to send a tree naming it."""
    lost = m.middle[1] if on_remote else hashlib.sha1(b"nowhere").hexdigest()
    git(m.dest, "update-index", "--add", "--cacheinfo", f"100644,{lost},data/old.txt")
    (m.dest / "app/kept.py").write_text("kept\n")
    git(m.dest, "add", "app/kept.py")
    tree = git(m.dest, "write-tree", "--missing-ok")
    sha = git(m.dest, "commit-tree", tree, "-p", m.sha, "-m", "back to an old version")
    git(m.dest, "update-ref", "HEAD", sha)
    return lost, sha


def test_the_old_way_fails(merged):
    """What the platform did: a plain push from the borrowed objects."""
    m = merged
    with prep.publication(m.dest) as repo:
        rc, out = prep._git(["push", "--quiet", "--no-verify", m.url, f"{m.sha}:refs/heads/ar/{TID}"], cwd=repo)
    assert rc and "unable to read" in out and prep.push_cause(out) == "missing_objects"


def test_merged_history_is_not_sent_again(merged):
    m = merged
    result = prep.push(m.dest, m.url, "ar/" + TID, m.start, timeout=60)
    assert result == {"pushed": True, "branch": "ar/" + TID, "commit_sha": m.sha}, result
    git(m.remote, "fsck", "--connectivity-only", "--no-dangling")
    got = m.received()
    assert m.sha in got and not got & set(m.middle) and oid(m.source, "big~1:data/big.txt") not in got
    assert set(m.middle) <= absent(m.dest)      # and nothing was downloaded into the task's checkout


def test_periodic_push(merged, monkeypatch):
    m = merged
    monkeypatch.setattr(main, "PUSH_INTERVAL_SECONDS", 0.01)
    notes, target = [], {}

    async def run():
        done = asyncio.Event()

        async def emit(kind, payload):
            notes.append(payload)

        loop = asyncio.create_task(main.periodic_push(m.dest, m.url, "ar/" + TID, m.start, done, lambda: False,
                                                      tid=TID, emit=emit, target=target))
        for _ in range(600):
            if target or notes:
                break
            await asyncio.sleep(0.05)
        done.set()
        await asyncio.wait_for(loop, 60)

    asyncio.run(run())
    assert not notes and target == {"branch": "ar/" + TID}
    assert tip(m.remote, "ar/" + TID) == m.sha and not m.received() & set(m.middle)


def test_named_branch(merged):
    m = merged
    git(m.remote, "branch", "review/x", m.start)
    result = prep.push(m.dest, m.url, "review/x", m.start, allow_protected_push=False, protected_branches=["main"])
    assert result["pushed"], result
    assert tip(m.remote, "review/x") == m.sha and not m.received() & set(m.middle)


def test_rescue_branch(merged):
    m = merged
    result = prep.rescue(m.dest, m.url, TID)
    assert result == {"branch": f"ar/{TID}-rescue", "pushed": True, "commit_sha": m.sha}
    assert tip(m.remote, f"ar/{TID}-rescue") == m.sha and not m.received() & set(m.middle)


@pytest.mark.parametrize("source", ["remote", "mirror"])
def test_a_missing_object_is_fetched_once(merged, tmp_path, monkeypatch, source):
    m = merged
    lost, sha = lose(m, on_remote=True)
    fetched, original = [], prep._git_once

    def spy(args, *a, **k):
        if args[0] == "fetch" and "--stdin" in args:
            fetched.append(args)
        return original(args, *a, **k)

    monkeypatch.setattr(prep, "_git_once", spy)
    if source == "mirror":
        mirror = tmp_path / "mirror.git"
        git(tmp_path, "clone", "-q", "--bare", str(m.source), str(mirror))
        prep.lend_cache(m.dest, mirror)
    try:
        result = prep.push(m.dest, m.url, "ar/" + TID, m.start, timeout=60)
    finally:
        prep.lend_cache(m.dest, None)
    assert result["pushed"] and len(fetched) == (source == "remote"), result
    git(m.remote, "fsck", "--connectivity-only", "--no-dangling")
    assert oid(m.remote, f"{sha}:data/old.txt") == lost and not m.received() & (set(m.middle) - {lost})
    assert lost in absent(m.dest)


@pytest.mark.parametrize("ours", [False, True])
def test_nothing_to_negotiate_with(merged, monkeypatch, ours):
    """A server without protocol v2 answers no question about history: everything the push then sends is fetched.
    ours: only the negotiation inside git push fails, after our own had an answer."""
    m = merged
    original = prep._git_once

    def old_server(args, *a, **k):
        if "--negotiate-only" in args and not ours:
            return 128, "fatal: --negotiate-only requires protocol v2"
        k.pop("negotiate", None)
        return original(args, *a, **k)

    monkeypatch.setattr(prep, "_git_once", old_server)
    result = prep.push(m.dest, m.url, "ar/" + TID, m.start, timeout=60)
    assert result["pushed"], result
    git(m.remote, "fsck", "--connectivity-only", "--no-dangling")


def test_task_written_refs_and_config_do_not_count(merged, tmp_path):
    """Remote-tracking refs, FETCH_HEAD and config are the task's to write: no credential passes by them."""
    m = merged
    ran = tmp_path / "ran"
    save(m.dest, ".env", "SYNTHETIC=1\n")
    secret = prep.head(m.dest)
    git(m.dest, "rm", "-q", ".env")
    git(m.dest, "commit", "-qm", "removed")
    git(m.dest, "update-ref", "refs/remotes/origin/big", secret)
    (m.dest / ".git/FETCH_HEAD").write_text(f"{secret}\t\tbranch 'big' of {m.url}\n")
    for hook in ("pre-push", "reference-transaction"):
        (m.dest / ".git/hooks").mkdir(exist_ok=True)
        (m.dest / ".git/hooks" / hook).write_text(f"#!/bin/sh\ntouch '{ran}'\n")
        (m.dest / ".git/hooks" / hook).chmod(0o755)
    git(m.dest, "config", "remote.origin.uploadpack", f"touch '{ran}'; git-upload-pack")
    ran.unlink(missing_ok=True)
    result = prep.push(m.dest, m.url, "ar/" + TID, m.start, timeout=60)
    assert result["error"] == "PUSH_CREDENTIAL" and not tip(m.remote, "ar/" + TID)
    for export in (lambda p: prep.commit_bundle(m.dest, prep.head(m.dest), m.start, "ar/x", p, m.url),
                   lambda p: prep.commit_patch(m.dest, prep.head(m.dest), m.start, p, m.url)):
        with pytest.raises(prep.PrepError) as error:
            export(tmp_path / "out")
        assert error.value.code == "PUSH_CREDENTIAL" and not (tmp_path / "out").exists()
    assert not ran.exists()


def test_bundle_has_only_the_orders_commits(merged, tmp_path):
    m = merged
    path = tmp_path / "out.bundle"
    (m.dest / "untracked.txt").write_text("local")
    assert prep.commit_bundle(m.dest, m.sha, m.start, "ar/" + TID, path, m.url) == 3
    git(m.remote, "fetch", "-q", str(path), "refs/heads/ar/" + TID)
    assert "untracked.txt" not in git(m.remote, "ls-tree", "-r", "--name-only", m.sha)
    offline = tmp_path / "offline.bundle"
    assert prep.commit_bundle(m.dest, m.sha, m.start, "ar/" + TID, offline, "file:///nowhere.git") == 3
    git(m.remote, "bundle", "verify", str(offline))


def test_unrecoverable_object_is_named_and_the_rest_is_a_patch(merged, tmp_path):
    m = merged
    lost, sha = lose(m, on_remote=False)
    result = prep.push(m.dest, m.url, "ar/" + TID, m.start, timeout=60)
    assert result["error"] == "PUSH_FAILED" and result["cause"] == "missing_objects" and lost in result["detail"]
    assert "没有补到" in prep.push_reason(result) and not tip(m.remote, "ar/" + TID)
    with pytest.raises(prep.PrepError) as error:
        prep.commit_bundle(m.dest, sha, m.start, "ar/" + TID, tmp_path / "x.bundle", m.url)
    assert error.value.code == "OBJECTS_MISSING"
    patch = tmp_path / "x.patch"
    assert prep.commit_patch(m.dest, sha, m.start, patch, m.url) == (3, 2)     # the merge, and one file of the last
    assert "data/old.txt" in patch.read_text().split("Not complete:")[1]
    again = tmp_path / "again"
    git(tmp_path, "clone", "-q", str(m.source), str(again))
    git(again, "checkout", "-q", m.start)
    git(again, "am", "-q", str(patch))
    assert (again / "app/work.py").read_text() == "more work\n" and (again / "app/kept.py").read_text() == "kept\n"


@pytest.mark.parametrize("out,cause", [
    ("fatal: unable to read f32660460fc1ccec3523a4952a110ece6f1f3017\nerror: remote unpack failed: index-pack failed",
     "missing_objects"),
    ("fatal: unable to read 4034010460fc1ccec3523a4952a110ece6f1f401", "missing_objects"),
    ("remote: Permission to o/r.git denied to x.\nfatal: unable to access 'https://h/': The requested URL returned "
     "error: 403", "no_permission"),
    ("ERROR: Repository not found.\nfatal: Could not read from remote repository.", "no_permission"),
    (" ! [remote rejected] a -> b (pre-receive hook declined)", "remote_rejected"),
    (" ! [rejected] a -> b (fetch first)", "remote_rejected"),
    (" ! [remote rejected] a -> b (cannot lock ref)", "remote_rejected"),
    ("fatal: unable to access 'https://h/': Could not resolve host: h", "network"),
    ("send-pack: unexpected disconnect\nfatal: the remote end hung up unexpectedly", "network"),
    ("git push timed out", "network"),
    ("something else", "other"),
])
def test_causes_are_told_apart(out, cause):
    assert prep.push_cause(out) == cause
    view = fail_reasons.view(dict(status="failed", error_code="DELIVERY_PUSH_FAILED", result={
        "push": {"pushed": False, "error": "PUSH_FAILED", "cause": cause}}))
    assert ("仓库推送权限" in view["next"]) is (cause == "no_permission")


@pytest.mark.parametrize("missing", [False, True])
def test_failed_push_leaves_a_download_and_the_reason(order, monkeypatch, tmp_path, missing):  # noqa: F811
    o, stored, shas = order, {}, []

    class Store:
        def presign(self, method, key, ttl, query=None):
            return "mem://" + key

        def head_size(self, key):
            return len(stored[key])

    monkeypatch.setattr(o.s, "storage", Store)
    monkeypatch.setattr(o.s, "attachment_key", lambda tid, aid, name: f"{tid}/{aid}/{name}")
    monkeypatch.setattr(attachments, "_put", lambda url, data, mime: stored.__setitem__(url[len("mem://"):], bytes(data)))
    if not missing:
        hook = o.remote / "hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)

    async def work(repo, own):
        save(repo, "file", "first\n")
        if missing:
            git(repo, "update-index", "--add", "--cacheinfo", f"100644,{'ab' * 20},gone.txt")
            tree = git(repo, "write-tree", "--missing-ok")
            git(repo, "update-ref", "HEAD", git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "gone"))
        else:
            save(repo, "file", "second\n")
        (repo / "untracked").write_text("local")
        shas.append(prep.head(repo))

    tid, row = o.run(work)
    assert row["error_code"] == "DELIVERY_PUSH_FAILED", row.get("error_msg")
    receipt = o.s.receipts.history(o.s.db, tid)[-1]
    backup = receipt["push_backup"]
    (data,) = stored.values()
    assert backup["status"] == "uploaded" and backup["sha256"] == hashlib.sha256(data).hexdigest()
    assert backup["name"] in receipt["error_msg"] and backup["sha256"] in receipt["error_msg"]
    listed = next(t for t in o.c.get("/v1/tasks?limit=5", headers=o.key).json()["tasks"]
                  if t["id"] == tid)
    assert listed["failure"] == row["failure"] and "push_cause" not in listed
    assert "仓库推送权限" not in row["failure"]["next"]
    if missing:
        assert backup["name"].endswith(".patch") and (backup["commits"], backup["left_out"]) == (1, 1)
        assert "推送所需文件缺失" in receipt["error_msg"] and b"untracked" not in data
    else:
        assert backup["name"].endswith(".bundle") and backup["commits"] == 2
        assert "远端拒绝了推送" in receipt["error_msg"]
        bundle = tmp_path / "got.bundle"
        bundle.write_bytes(data)
        git(o.remote, "fetch", "-q", str(bundle), f"refs/heads/ar/{PROJECT}-{tid}")
        assert oid(o.remote, "FETCH_HEAD") == shas[0]
