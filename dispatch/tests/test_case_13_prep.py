"""a run task gets its code and files from the worker itself, before the agent starts.

- worker/prep.py: owner/name or URL -> one mirror per repository on the machine (cloned once, fetched per
  task) -> the task's own working copy in <task>/repo at base_ref, with its .git inside the task directory;
  commits there are pushed by the worker when the task says push (never forced, nothing new = nothing pushed);
  archives (tgz / zip) are unpacked beside themselves, entries that would leave the directory refused.
- Worker.run_task with a stand-in agent: the agent starts in the task directory with repo/ and the unpacked
  attachment already there; afterwards the render scratch is gone and attachments and the mirror stay.
- the agents' permissions: Claude Code gets a settings file for this one task (allow rules name the task
  directory; sandbox on; no web, no push, no credential files); Codex runs workspace-write in the task dir.
- the server: `push` is checked, stored and handed to the worker.
- the SIZE_MISMATCH fix: a storage front that compresses text answers HEAD without a length; the size is
  now asked for as stored (and from a ranged GET when HEAD has none); a 12 MB text file completes.

  .venv/bin/python tests/test_case_13_prep.py
"""
import asyncio
import hashlib
import io
import json
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from fake_s3 import FakeS3  # noqa: E402

ACCESS, SECRET = "AKTESTACCESS000000013", "sEcReT/TEST+std13-do-not-leak"
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from adapters import claude_code, codex  # noqa: E402
from test_case_1_sessions import KEY, std_server  # noqa: E402, F401
from server import app as appmod  # noqa: E402
from worker import main as wmain  # noqa: E402
from worker import prep  # noqa: E402

TOKEN = "shared-worker-token-for-std13"
WT = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture
def fake(std_server, monkeypatch):
    monkeypatch.setattr(appmod, "_storage", None)  # each fake listens on its own port
    store = FakeS3(ACCESS, SECRET)
    try:
        creds = std_server / "s3.env"
        creds.write_text(f"- AccessKey: {ACCESS}\n- SecretKey: {SECRET}\n")
        for key, value in {"S3_ENDPOINT": store.endpoint, "S3_CREDS": str(creds), "PROJECT": "testproj",
                           "WORK_ROOT": str(std_server / "work"), "PROBE_SECONDS": "0",
                           "WORKER_TOKEN": TOKEN, "SERVER_URL": "http://127.0.0.1:9"}.items():
            monkeypatch.setenv("AGENT_RUNTIME_" + key, value)
        yield store
        assert SECRET not in str(store.log)
    finally:
        store.close()
        store.server.server_close()


@pytest.fixture
def c(fake):
    with TestClient(appmod.app) as client:
        for repo in ("acme/widgets", "acme/gone"):
            appmod.project_repositories.grant(appmod.db, appmod.DEFAULT_PROJECT, repo, repo)
        yield client


def sh(*args, cwd=None, check=True) -> str:
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert not check or p.returncode == 0, (args, p.returncode, p.stdout, p.stderr)
    return p.stdout.strip()


@pytest.fixture
def repository(tmp_path) -> tuple[Path, Path, dict]:
    """A 'remote' repository (bare) with main, a second branch and a tag; and a clone to add commits with."""
    origin, src = tmp_path / "remote" / "acme" / "widgets.git", tmp_path / "src"
    origin.parent.mkdir(parents=True)
    sh("git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh("git", "init", "-q", "-b", "main", str(src))
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t")):
        sh("git", "config", k, v, cwd=src)
    sh("git", "remote", "add", "origin", str(origin), cwd=src)
    (src / "README.md").write_text("widgets first line\nsecond\n")
    (src / "lib").mkdir()
    (src / "lib" / "a.py").write_text("A = 1\n")
    sh("git", "add", "-A", cwd=src)
    sh("git", "commit", "-qm", "one", cwd=src)
    one = sh("git", "rev-parse", "HEAD", cwd=src)
    sh("git", "tag", "v1", cwd=src)
    sh("git", "checkout", "-q", "-b", "feature", cwd=src)
    (src / "lib" / "a.py").write_text("A = 2  # feature\n")
    sh("git", "commit", "-qam", "feature", cwd=src)
    feat = sh("git", "rev-parse", "HEAD", cwd=src)
    sh("git", "checkout", "-q", "main", cwd=src)
    sh("git", "push", "-q", "origin", "main", "feature", "v1", cwd=src)
    return origin, src, {"one": one, "feature": feat}


def test_prep_repo(tmp_path, repository) -> None:
    origin, src, shas = repository
    url = "file://" + str(origin)
    assert prep.clone_urls("example/roan") == ["https://github.com/example/roan.git", "git@github.com:example/roan.git"]
    assert prep.clone_urls("example/roan.git", "git@github.com:") == ["git@github.com:example/roan.git"]
    for u in (url, "https://example.com/a/b.git", "git@github.com:a/b.git", "ssh://git@host/a/b.git"):
        assert prep.clone_urls(u) == [u]
    for bad in ("", "just-a-name", "a/b/c", "../x/y", "a/b; rm -rf", "--upload-pack=x/y", "/no/such/dir"):
        try:
            prep.clone_urls(bad)
            raise AssertionError(bad)
        except prep.PrepError as e:
            assert e.code == "BAD_REPO"
    assert prep.is_local_path(str(src)) and not prep.is_local_path("acme/widgets") and not prep.is_local_path(url)

    work = tmp_path / "w1"
    mirror, got_url = prep.ensure_mirror(work, url)
    assert got_url == url and mirror.parent == work / ".mirrors" and (mirror / "HEAD").exists()
    assert prep.ensure_mirror(work, url)[0] == mirror                       # the second time: the same mirror
    # ---- default branch
    t1 = work / "t_1"
    info = prep.checkout(mirror, url, t1 / "repo", None, "ar/t_1")
    assert info == {"commit": sha_of(src, "main"), "branch": "ar/t_1", "base_ref": None}
    assert (t1 / "repo" / "README.md").read_text().startswith("widgets first line")
    assert (t1 / "repo" / ".git").is_dir()                                  # its own .git, inside the task dir
    # only what was asked for is in the mirror: main, not the other branch
    assert sh("git", "for-each-ref", "--format=%(refname)", cwd=mirror).split() == ["refs/heads/main"]
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=t1 / "repo") == "ar/t_1"
    # ---- a branch, a tag, a commit
    for ref, want, text in (("feature", shas["feature"], "A = 2  # feature\n"), ("v1", shas["one"], "A = 1\n"),
                            (shas["feature"], shas["feature"], "A = 2  # feature\n")):
        d = work / f"t_{ref[:6]}"
        assert prep.checkout(mirror, url, d / "repo", ref, "ar/x")["commit"] == want
        assert (d / "repo" / "lib" / "a.py").read_text() == text
    for ref, code in (("no-such-branch", "BASE_REF_NOT_FOUND"), ("--upload-pack=x", "BAD_BASE_REF"), ("a b", "BAD_BASE_REF")):
        try:
            prep.checkout(mirror, url, work / "t_bad" / "repo", ref, "ar/x")
            raise AssertionError(ref)
        except prep.PrepError as e:
            assert e.code == code, (ref, e.code)
        assert not (work / "t_bad" / "repo").exists()
    print("repo: owner/name or URL -> mirror (cloned once, then fetched) -> working copy in <task>/repo at the "
          "default branch / a branch / a tag / a commit, with its own .git; unknown ref refused")

    # ---- a commit made in the task's copy writes nothing outside the task directory; the worker pushes it
    before = {p: p.stat().st_mtime_ns for p in mirror.rglob("*") if p.is_file()}
    (t1 / "repo" / "README.md").write_text("changed by the agent\n")
    sh("git", "-C", "repo", "add", "README.md", cwd=t1)
    sh("git", "-C", "repo", "commit", "-qm", "agent commit", cwd=t1)
    assert {p: p.stat().st_mtime_ns for p in mirror.rglob("*") if p.is_file()} == before
    res = prep.push(t1 / "repo", url, "ar/t_1", info["commit"])
    assert res["pushed"] is True and res["commit_sha"] == sh("git", "rev-parse", "HEAD", cwd=t1 / "repo"), res
    assert sh("git", "rev-parse", "refs/heads/ar/t_1", cwd=origin) == res["commit_sha"]
    assert sha_of(origin, "main") == info["commit"]                          # main untouched
    # nothing new -> nothing pushed
    t2 = work / "t_2"
    info2 = prep.checkout(mirror, url, t2 / "repo", None, "ar/t_2")
    assert prep.push(t2 / "repo", url, "ar/t_2", info2["commit"]) == {"pushed": False, "branch": "ar/t_2", "reason": "no new commits"}
    assert subprocess.run(["git", "-C", str(origin), "rev-parse", "-q", "--verify", "refs/heads/ar/t_2"],
                          capture_output=True).returncode != 0
    # a push that is not a fast-forward is refused, not forced
    (t2 / "repo" / "x.txt").write_text("x\n")
    sh("git", "-C", "repo", "add", "x.txt", cwd=t2)
    sh("git", "-C", "repo", "commit", "-qm", "other", cwd=t2)
    res = prep.push(t2 / "repo", url, "ar/t_1", info2["commit"])
    assert res["pushed"] is False and res["error"] == "PUSH_FAILED", res
    assert prep.push(t2 / "repo", url, "-bad", info2["commit"])["error"] == "BAD_PUSH_BRANCH"
    # ---- the remote moves on: the next task sees it (the mirror is fetched before every task)
    (src / "NEW.md").write_text("new upstream file\n")
    sh("git", "add", "-A", cwd=src)
    sh("git", "commit", "-qm", "two", cwd=src)
    sh("git", "push", "-q", "origin", "main", cwd=src)
    t3 = work / "t_3"
    assert prep.checkout(mirror, url, t3 / "repo", "main", "ar/t_3")["commit"] == sha_of(src, "main")
    assert (t3 / "repo" / "NEW.md").exists()
    # a repository that is not there
    try:
        prep.ensure_mirror(work, "file://" + str(tmp_path / "remote" / "nope.git"))
        raise AssertionError("cloned nothing")
    except prep.PrepError as e:
        assert e.code == "REPO_CLONE_FAILED"
    assert prep._redact("fatal: https://user:ghp_secret@github.com/a/b.git not found") == "fatal: https://***@github.com/a/b.git not found"
    print("commit in the task's copy touches nothing in the mirror; the worker pushes it to the task's branch "
          "(not forced, nothing new = nothing pushed); a later task sees new upstream commits; tokens in URLs never shown")


def sha_of(repo: Path, ref: str) -> str:
    return sh("git", "rev-parse", ref, cwd=repo)


def tgz(files: dict, extra=None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
        for ti in extra or []:
            tar.addfile(ti)
    return buf.getvalue()


def test_prep_unpack(tmp_path) -> None:
    d = tmp_path / "unpack" / "attachments"
    d.mkdir(parents=True)
    (d / "pack.tgz").write_bytes(tgz({"pack/readme.txt": b"tgz first line\nmore\n", "pack/sub/b.bin": b"\x00\x01"}))
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("docs/a.md", "zip first line\n")
        z.writestr("top.txt", "top\n")
    (d / "bundle.zip").write_bytes(zbuf.getvalue())
    (d / "notes.txt").write_text("not an archive\n")
    (d / "data.tar.gz").write_bytes(tgz({"x.csv": b"a,b\n"}))
    got = [{"name": n, "size": (d / n).stat().st_size, "path": f"attachments/{n}"}
           for n in ("pack.tgz", "bundle.zip", "notes.txt", "data.tar.gz")]
    done = prep.unpack_archives(got, d.parent)
    assert [g["unpacked"] for g in done] == ["attachments/pack", "attachments/bundle", "attachments/data"]
    assert (d / "pack" / "pack" / "readme.txt").read_text().startswith("tgz first line")
    assert (d / "bundle" / "docs" / "a.md").read_text() == "zip first line\n" and (d / "data" / "x.csv").exists()
    assert (d / "pack.tgz").exists() and (d / "notes.txt").exists() and done[0]["files"] == 2
    note = prep.unpack_note(done)
    assert "attachments/pack.tgz 已解包到 attachments/pack/" in note and "不需要再解压" in note
    # ---- entries that would leave the directory: refused, nothing left behind; links: skipped
    link = tarfile.TarInfo("pack/link")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    for name, data in (("evil1.tgz", tgz({"../outside.txt": b"x"})), ("evil2.tgz", tgz({"/abs/outside.txt": b"x"})),
                       ("broken.tgz", b"this is not a tar file")):
        (d / name).write_bytes(data)
        try:
            prep.unpack_archives([{"name": name, "size": len(data), "path": f"attachments/{name}"}], d.parent)
            raise AssertionError(name)
        except prep.PrepError as e:
            assert e.code == "ATTACHMENT_UNPACK", e.code
        assert not (d / name[:-4]).exists() and not (d.parent.parent / "outside.txt").exists()
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("../zip-outside.txt", "x")
    (d / "evil.zip").write_bytes(zbuf.getvalue())
    try:
        prep.unpack_archives([{"name": "evil.zip", "size": 1, "path": "attachments/evil.zip"}], d.parent)
        raise AssertionError("zip traversal")
    except prep.PrepError:
        pass
    (d / "links.tgz").write_bytes(tgz({"pack/ok.txt": b"ok\n"}, extra=[link]))
    done = prep.unpack_archives([{"name": "links.tgz", "size": 1, "path": "attachments/links.tgz"}], d.parent)
    assert (d / "links" / "pack" / "ok.txt").exists() and not (d / "links" / "pack" / "link").exists() and done[0]["files"] == 1
    # a second archive with the same stem gets its own directory
    (d / "pack.zip").write_bytes((d / "bundle.zip").read_bytes())
    assert prep.unpack_archives([{"name": "pack.zip", "size": 1, "path": "attachments/pack.zip"}], d.parent)[0]["unpacked"] == "attachments/pack-1"
    print("archives: tgz / tar.gz / zip unpacked beside themselves (the archive stays); ../ and absolute entries "
          "and broken archives refused with nothing left behind; links skipped; same stem -> its own directory")


def test_prep_unpack_permissions(tmp_path) -> None:
    d = tmp_path / "unpack-mode" / "attachments"
    d.mkdir(parents=True)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        for name, mode in (("zip/run.sh", stat.S_IFREG | 0o4777), ("zip/plain.txt", stat.S_IFREG | 0o666)):
            item = zipfile.ZipInfo(name)
            item.external_attr = mode << 16
            z.writestr(item, "x")
    (d / "pack.zip").write_bytes(zbuf.getvalue())
    tb = io.BytesIO()
    with tarfile.open(fileobj=tb, mode="w:gz") as tar:
        for name, mode in (("run.sh", 0o6755), ("plain.txt", 0o666)):
            item = tarfile.TarInfo(name)
            item.mode, item.size = mode, 1
            tar.addfile(item, io.BytesIO(b"x"))
    (d / "pack.tgz").write_bytes(tb.getvalue())
    got = [{"name": n, "size": (d / n).stat().st_size, "path": f"attachments/{n}"}
           for n in ("pack.zip", "pack.tgz")]
    prep.unpack_archives(got, d.parent)
    for path, expected in ((d / "pack" / "zip" / "run.sh", 0o700), (d / "pack" / "zip" / "plain.txt", 0o600),
                           (d / "pack-1" / "run.sh", 0o700), (d / "pack-1" / "plain.txt", 0o600)):
        assert stat.S_IMODE(path.stat().st_mode) == expected, (path, oct(path.stat().st_mode))


def test_permissions(tmp_path, monkeypatch) -> None:
    wd = tmp_path / "perm" / "t_abc"
    wd.mkdir(parents=True)
    s = claude_code.task_settings(str(wd))
    allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
    root = "/" + str(wd.resolve())
    assert f"Read({root}/**)" in allow and f"Edit({root}/**)" in allow
    assert not [r for r in allow if r in ("Read", "Edit", "Write", "Bash", "WebFetch", "WebSearch")]   # nothing unscoped
    assert not [r for r in allow if r.startswith(("Read(", "Edit(", "Write(")) and str(wd.resolve()) not in r]
    for verb in ("status", "diff", "add", "commit"):
        assert f"Bash(git -C repo {verb}:*)" in allow
    assert not [r for r in allow if "push" in r or "clone" in r or "fetch" in r or "curl" in r]
    for r in ("WebFetch", "WebSearch", "Bash(git push:*)", "Bash(git -C repo push:*)", "Read(~/.ssh/**)",
              "Read(~/.config/agent-runtime/**)"):
        assert r in deny, r
    assert s["sandbox"] == {"enabled": True, "autoAllowBashIfSandboxed": False, "allowUnsandboxedCommands": False}
    a = claude_code.ClaudeCodeAdapter(None)
    cmd = a.command(str(wd), None)
    assert "--dangerously-skip-permissions" not in cmd and "bypassPermissions" not in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits" and not [c for c in cmd if c.startswith("--allowedTools")]
    f = Path(cmd[cmd.index("--settings") + 1])
    assert f.exists() and wd not in f.parents and json.loads(f.read_text()) == s          # beside the task dir, not in it
    a.final = {"result": "ok", "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "curl x"}}]}
    assert a.final_result()["denied"] == ["Bash"] and not f.exists()
    monkeypatch.setattr(codex, "profiles_supported", lambda _: False)  # legacy workspace-write
    c = codex.CodexAdapter(None).command(str(wd), None)
    assert c[c.index("--sandbox") + 1] == "workspace-write" and c[c.index("--cd") + 1] == str(wd)
    assert "sandbox_workspace_write.network_access=false" in c and not [x for x in c if "bypass" in x or "danger" in x]
    print("permissions: Claude Code settings made for the one task (read / edit only under its directory, git "
          "status/diff/add/commit in repo/, test commands, sandbox on; web, push and credential files denied; "
          "no bypass flag); Codex workspace-write in the task directory, network off")


def upload(c, name: str, data: bytes, mime: str) -> dict:
    body = {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "mime": mime}
    r = c.post("/v1/attachments", headers=KEY, json=body)
    assert r.status_code == 201, r.text
    a = r.json()
    up, parts = a["upload"], None
    if up.get("multipart"):
        parts = []
        for n in range(1, up["parts"] + 1):
            u = c.post(f"/v1/attachments/{a['id']}/parts", headers=KEY, json={"numbers": [n]}).json()["urls"][str(n)]
            pr = httpx.put(u, content=data[(n - 1) * up["part_size"]: n * up["part_size"]], timeout=120)
            assert pr.status_code == 200
            parts.append({"n": n, "etag": pr.headers["etag"]})
    else:
        assert httpx.put(up["url"], content=data, headers=up["headers"], timeout=120).status_code == 200
    r = c.post(f"/v1/attachments/{a['id']}/complete", headers=KEY, json={"parts": parts})
    return a | {"complete": r}


def test_size_check(c, fake) -> None:
    from server import attach
    s3 = appmod.storage()
    text = ("第一行 first line\n" + "0123456789 abcdefghij\n" * 12000).encode()          # ~264 KB of text
    a = upload(c, "big.txt", text, "text/plain")
    assert a["complete"].status_code == 200, a["complete"].text
    key = appmod.db.one("SELECT key FROM attachments WHERE id=?", a["id"])["key"]
    # ---- the front compresses text when the client offers gzip: HEAD then carries no Content-Length
    fake.compress = True
    r = s3.request("HEAD", key, extra={"accept-encoding": "gzip"})
    assert r.status_code == 200 and "content-length" not in r.headers                         # what the old code met
    assert s3.head_size(key) == len(text)                                                     # asked for as stored
    b = upload(c, "big2.txt", text, "text/plain")
    assert b["complete"].status_code == 200 and b["complete"].json()["status"] == "ready", b["complete"].text
    # ---- HEAD never says the length: one byte is asked for and the total read from Content-Range
    fake.compress, fake.no_head_length = False, True
    assert s3.head_size(key) == len(text)
    d = upload(c, "big3.txt", text, "text/plain")
    assert d["complete"].status_code == 200, d["complete"].text
    assert s3.head_size(key + ".missing") is None
    fake.no_head_length = False
    # ---- a wrong size is still caught, and a file that was never put is NOT_UPLOADED
    body = {"name": "short.txt", "size": 100, "sha256": "0" * 64, "mime": "text/plain"}
    x = c.post("/v1/attachments", headers=KEY, json=body).json()
    r = c.post(f"/v1/attachments/{x['id']}/complete", headers=KEY, json={})
    assert r.status_code == 409 and r.json()["error_code"] == "NOT_UPLOADED", r.text
    httpx.put(x["upload"]["url"], content=b"only ten b", headers=x["upload"]["headers"])
    r = c.post(f"/v1/attachments/{x['id']}/complete", headers=KEY, json={})
    assert r.status_code == 409 and r.json()["error_code"] == "SIZE_MISMATCH" and "10 bytes" in r.json()["error_msg"], r.text
    # ---- >= 10 MB: one PUT (text, compressing front) and in parts
    fake.compress = True
    big = (b"0123456789abcdef" * 65536) * 12                                                 # 12 MB
    e = upload(c, "twelve-mb.txt", big, "text/plain")
    assert e["complete"].status_code == 200 and not e["upload"].get("multipart"), e["complete"].text
    old = attach.PART_SIZE
    attach.PART_SIZE = 5 * 1024 * 1024
    try:
        f = upload(c, "twelve-mb-parts.log", big, "text/plain")
        assert f["complete"].status_code == 200 and f["upload"]["multipart"] and f["upload"]["parts"] == 3, f["complete"].text
    finally:
        attach.PART_SIZE = old
    fake.compress = False
    print("SIZE_MISMATCH fix: a 264 KB text file behind a compressing front completes (size asked for as stored; "
          "from Content-Range when HEAD has no length); wrong size / never uploaded still caught; 12 MB completes "
          "in one PUT and in 3 parts")


def test_server_push(c) -> None:
    def post(**body):
        return c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "adapter": "standin"} | body)
    for body, code in (({"push": True}, "BAD_PUSH"), ({"push": "main", "repo": ""}, "BAD_PUSH"),
                       ({"push": "bad name", "repo": "acme/widgets"}, "BAD_PUSH"),
                       ({"push": "../x", "repo": "acme/widgets"}, "BAD_PUSH"),
                       ({"push": True, "kind": "inbox", "target": "C1", "adapter": None}, "BAD_PUSH")):
        r = post(**body)
        assert r.status_code == 400 and r.json()["error_code"] == code, (body, r.text)
    # Only an order without a repository may go to this legacy worker.
    c.post("/w/register", headers=WT, json={"name": "old", "host": "ho", "adapters": ["standin"], "features": ["attachments"]})
    t_new = post(repo="acme/widgets", priority=9).json()["id"]
    assert post(repo="/srv/checkouts/widgets").json()["error_code"] == "BAD_REPO"
    t_old = post(priority=1).json()["id"]
    got = c.post("/w/lease?wait=0", headers=WT, json={"worker_id": "ho:old"}).json()["task"]
    assert got and got["id"] == t_old, got
    assert c.post("/w/lease?wait=0", headers=WT, json={"worker_id": "ho:old"}).json()["task"] is None
    c.post(f"/w/tasks/{t_old}/complete", headers=WT, json={"worker_id": "ho:old", "status": "succeeded", "result": {}})
    c.post(f"/v1/tasks/{t_new}/cancel", headers=KEY)
    c.post("/w/offline", headers=WT, json={"worker_id": "ho:old"})
    registered = c.post("/w/register", headers=WT, json={"name": "p", "host": "hp", "adapters": ["standin"],
                                                        "features": ["attachments", "prep"]})
    assert registered.json()["worker_id"] == "hp:p"
    # Lease one order at a time so no priority ordering can hide push=False.
    for want in (False, True, "fix/typo"):
        order = post(repo="acme/widgets", base_ref="main", push=want)
        assert order.status_code == 201, order.text
        t = c.post("/w/lease?wait=0", headers=WT, json={"worker_id": "hp:p"}).json()["task"]
        assert t and t["id"] == order.json()["id"]
        assert t["repo"] == "acme/widgets" and t["base_ref"] == "main"
        if want is False:
            assert "push" not in t
        else:
            assert t["push"] == want
        c.post(f"/w/tasks/{t['id']}/complete", headers=WT,
               json={"worker_id": "hp:p", "status": "succeeded", "result": {}}).raise_for_status()
    print("server: push needs a run task with repo; true or a branch name; stored and handed to the worker; a worker "
          "without the prep feature gets no owner/name task")


def test_worker_run(c, tmp_path, repository, monkeypatch) -> None:
    """Worker.run_task end to end with a stand-in agent: what the agent finds when it starts."""
    origin, src, _ = repository
    work = tmp_path / "work"
    work.mkdir()  # work_paths treats missing directories as unavailable mounts
    monkeypatch.setenv("AGENT_RUNTIME_GIT_BASE", (tmp_path / "remote").as_uri() + "/")
    url = "acme/widgets"
    found = {}

    class StandIn:
        name = "standin"

        def __init__(self, emit):
            self.native_ids, self.proc = set(), None

        async def submit(self, prompt, cwd, resume=None):
            d = Path(cwd)
            found["cwd"], found["prompt"] = d, prompt
            found["repo_line"] = (d / "repo" / "README.md").read_text().splitlines()[0]
            found["pack_line"] = (d / "attachments" / "pack" / "pack" / "readme.txt").read_text().splitlines()[0]
            found["listing"] = sorted(p.name for p in d.iterdir())
            found["branch"] = sh("git", "-C", "repo", "rev-parse", "--abbrev-ref", "HEAD", cwd=d)
            if found.get("commit"):                      # the agent edits and commits; it does not push
                (d / "repo" / "AGENT.md").write_text("made by the agent\n")
                sh("git", "-C", "repo", "add", "AGENT.md", cwd=d)
                sh("git", "-C", "repo", "commit", "-qm", "agent work", cwd=d)

        async def result(self):
            return {"ok": True, "final_text": found["repo_line"] + " / " + found["pack_line"], "exit_code": 0}

        async def cancel(self):
            pass

    monkeypatch.setitem(wmain.ADAPTERS, "standin", StandIn)
    c.post("/w/register", headers=WT, json={"name": "run", "host": "hr", "adapters": ["standin"], "features": ["attachments", "prep"]})
    wk = wmain.Worker()
    wk.worker_id, wk.adapters = "hr:run", ["standin"]

    async def wpost(path, json, **kw):
        return c.post(path, headers=WT, json=json)
    wk.post = wpost

    def run(**body) -> dict:
        r = c.post("/v1/tasks", headers=KEY, json={"prompt": "回显首行", "adapter": "standin", "worker_id": "hr:run"} | body)
        assert r.status_code in (200, 201), r.text
        task = c.post("/w/lease?wait=0", headers=WT, json={"worker_id": "hr:run"}).json()["task"]
        assert task and task["id"] == r.json()["id"], task
        asyncio.run(wk.run_task(task))
        return c.get(f"/v1/tasks/{task['id']}", headers=KEY).json()

    a = upload(c, "pack.tgz", tgz({"pack/readme.txt": "附件首行 pack first line\nmore\n".encode()}), "application/gzip")
    assert a["complete"].status_code == 200
    t = run(repo=url, base_ref="main", attachments=[a["id"]])
    assert t["status"] == "succeeded", t
    assert found["cwd"] == work / t["id"] and found["repo_line"] == "widgets first line"
    assert found["pack_line"] == "附件首行 pack first line" and found["branch"] == "ar/" + t["id"]
    assert t["prep_timing"]["launched"] and {"下载附件", "解包附件", "启动执行器"} <= t["prep_timing"]["steps_ms"].keys()
    assert found["listing"] == [".ar-render", "attachments", "repo"], found["listing"]
    assert "代码仓库已检出到工作目录的 repo/" in found["prompt"] and "已解包到 attachments/pack/" in found["prompt"]
    assert "不要 push" in found["prompt"]
    res = c.get(f"/v1/tasks/{t['id']}/result", headers=KEY).json()
    res = res.get("result") or res
    assert res["branch"] == "ar/" + t["id"] and res["commit_sha"] == res["base_commit"] == sha_of(src, "main"), res
    assert "push" not in res
    # Independent checkout cleanup protects files beside repo/ (session_slim.remove_finished).
    assert (work / t["id"] / "attachments/pack.tgz").is_file()
    assert not (work / t["id"] / ".ar-render").exists()
    mirrors = list((work / ".mirrors").glob("*.git"))
    assert len(mirrors) == 1 and (mirrors[0] / "HEAD").exists()             # ... the mirror stays
    kinds = [e["kind"] for e in c.get(f"/v1/tasks/{t['id']}/events/recent", headers=KEY).json().get("events", [])]
    print("worker: the agent starts in <work root>/<task id> with repo/ at base_ref and the archive unpacked; told "
          "so in the prompt; afterwards scratch is removed, attachments and the mirror kept", f"(events: {len(kinds)})")

    # ---- push: the agent commits, the worker pushes to the task's branch
    found["commit"] = True
    a2 = upload(c, "pack.tgz", tgz({"pack/readme.txt": b"second\n"}), "application/gzip")
    t = run(repo=url, push=True, attachments=[a2["id"]])
    res = c.get(f"/v1/tasks/{t['id']}/result", headers=KEY).json()
    res = res.get("result") or res
    assert t["status"] == "succeeded" and res["push"]["pushed"] is True and res["push"]["branch"] == "ar/" + t["id"], res
    assert sha_of(origin, "refs/heads/ar/" + t["id"]) == res["commit_sha"] != res["base_commit"]
    assert "系统会把你的提交推到远端分支 ar/" + t["id"] in found["prompt"]
    assert len(list((work / ".mirrors").glob("*.git"))) == 1                    # the same mirror, fetched again
    # push to a named branch
    t = run(repo=url, push="agent/result", attachments=[upload(c, "pack.tgz", tgz({"pack/readme.txt": b"3\n"}), "application/gzip")["id"]])
    res = c.get(f"/v1/tasks/{t['id']}/result", headers=KEY).json()
    res = res.get("result") or res
    assert res["push"]["pushed"] is True and sha_of(origin, "refs/heads/agent/result") == res["commit_sha"]
    found["commit"] = False
    # ---- failures are the task's, with a code, and the agent is never started
    found.pop("cwd")
    for body, code in (({"repo": url, "base_ref": "no-such"}, "BASE_REF_NOT_FOUND"),
                       ({"repo": "acme/gone"}, "REPO_CLONE_FAILED"),
                       ({"repo": url, "attachments": [upload(c, "bad.tgz", b"not a tar", "application/gzip")["id"]]}, "ATTACHMENT_UNPACK")):
        t = run(**body)
        assert t["status"] == "failed" and t["error_code"] == code, (code, t["error_code"], t.get("error_msg"))
        assert "cwd" not in found and not t["prep_timing"]["launched"]
        if code == "ATTACHMENT_UNPACK":
            assert (work / t["id"] / "attachments/bad.tgz").is_file()
        else:
            assert not (work / t["id"]).exists()
    print("push: true -> the worker pushes the agent's commit to ar/<task id>; a name -> to that branch; unknown "
          "base_ref / repository / broken archive -> the task fails with a code before any agent starts")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
