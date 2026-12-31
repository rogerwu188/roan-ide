"""ROAN IDE local projects on the worker (docs/ide-workspace.md): bundle in, repo/ to work in, bundle back.

The bundle, its file names, its attributes and whatever the agent does to repo/.git are untrusted. Every Git command
that decides something runs in a repository of the worker's own, kept outside the task directory: no hooks, no filters,
no system or user configuration, no configuration of the project. Nothing is ever pushed.

    .state/workspace/<task>-<random>/   attachments/<n>   the bundles as uploaded
                                        base.git          their commits, checked
    <task directory>/repo/              the checkout, made anew for every turn, with objects of its own
"""
import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

from common import workspace as spec
from worker import attachments as att, children, git_safe, pace, prep

FEATURE = spec.FEATURE
COMMAND_SECONDS = 1800
SEND_SECONDS = 900          # the result: upload and report, retries included
LEFTOVER_DAYS = 7
PLACE = "workspace"
UNRETURNED = "repo-unreturned"
# Bytes in are bytes out, whatever .gitattributes says: no filter, no line end or encoding conversion.
ATTRIBUTES = "* -text -ident -filter -working-tree-encoding\n"
REF = re.compile(rb"(-?)([0-9a-f]{40})(?: (.*))?")
SLUG = re.compile(r"(?:ssh://)?git@([A-Za-z0-9.-]+)[:/](.+)")
NOTE = ("\n\n用户的本地项目已在工作目录的 repo/ 下检出（分支 {branch}，提交 {base}）。项目文件都在 repo/ 里读写和测试，"
        "用户要的文件直接写进 repo/，不要只放在 outputs/。不需要提交，也不要推送或添加远端，"
        "工位会把 repo/ 里的全部改动自动带回用户的项目。.gitignore 排除的文件不会带回。")  # i18n-skip
PARTIAL = "\n上次执行中断前的改动已还原在 repo/ 里，尚未提交，请检查后接着做。"  # i18n-skip


class Failed(Exception):
    """The project cannot be brought back. The text is for the user."""


def _invalid(key, **values):
    return prep.PrepError(spec.INVALID, spec.TEXTS[key].format(**values))


class Job:
    def __init__(self, task: dict, work_root: Path, workdir: Path):
        field = task["workspace"]
        files = [*field["files"], *([field["partial"]] if field.get("partial") else [])]
        if (field.get("version") != spec.VERSION or not field["files"] or not spec.branch_ok(field.get("branch"))
                or not spec.is_sha(field.get("base")) or not all(
                    spec.is_sha(f.get("commit")) and f.get("ref") in (spec.IN_REF, spec.OUT_REF) for f in files)):
            raise _invalid("fields")
        self.tid, self.field, self.files = task["id"], field, files
        self.base, self.branch = field["base"], field["branch"]
        self.repo = Path(workdir) / prep.REPO_DIR
        self.home = Path(work_root) / ".state" / PLACE
        self.place = None
        self.ready = self.done = False
        self.author = ("ROAN IDE", "roan-ide@localhost")

    # ---- before the agent

    def downloads(self) -> list:
        return [{"id": f["id"], "name": f"{n}.bundle", "size": f["size"], "sha256": f["sha256"], "url": f["url"]}
                for n, f in enumerate(self.files)]

    def download(self) -> None:
        """In a download thread. Size and sha256 are checked there."""
        self.home.mkdir(parents=True, exist_ok=True)
        _sweep(self.home)
        self.place = Path(tempfile.mkdtemp(prefix=self.tid + "-", dir=self.home))
        try:
            att.download_inputs(self.downloads(), self.place)
        except att.AttachmentError as exc:
            if exc.code == "ATTACHMENT_SHA256":
                raise _invalid("checksum") from None
            raise

    def prepare(self, ctx) -> None:
        ctx.say("还原本地项目")
        store = self.store = self.place / "base.git"
        _init(store, bare=True)
        for n, f in enumerate(self.files):
            self._take(self.place / att.IN_DIR / f"{n}.bundle", f, n, ctx)
        if _git(store, "cat-file", "-e", self.base + "^{commit}", ctx=ctx)[0]:
            raise _invalid("no_commit")
        shutil.rmtree(self.place / att.IN_DIR, ignore_errors=True)
        self.author = _author(store, self.base, ctx)
        self._checkout(ctx)
        self.ready = True

    def _take(self, bundle, f, n, ctx):
        refs, needs = _header(bundle)
        if refs.get(f["ref"].encode()) != f["commit"]:
            raise _invalid("wrong_ref", ref=f["ref"], sha=f["commit"][:12])
        missing = [sha for sha in needs if _git(self.store, "cat-file", "-e", sha + "^{commit}", ctx=ctx)[0]]
        if missing:
            self._from_remote(missing, ctx)
        code, _, err = _git(self.store, "bundle", "verify", str(bundle), ctx=ctx)
        if code:
            _disk(err)
            raise _invalid("verify")
        code, _, err = _git(self.store, "fetch", "--no-tags", "--no-write-fetch-head", str(bundle),
                            f"+{f['ref']}:refs/roan/in/{n}", ctx=ctx, network="file")
        if code:
            _disk(err)
            raise _invalid("damaged")
        if _out(self.store, "rev-parse", f"refs/roan/in/{n}^{{commit}}", ctx=ctx) != f["commit"]:
            raise _invalid("not_commit")

    def _from_remote(self, missing, ctx):
        repo, access = self.field.get("repo"), self.field.get("repo_access")
        lacks = ", ".join(sha[:12] for sha in missing[:3])
        if not repo:
            raise prep.PrepError(spec.PREREQUISITE, spec.TEXTS["no_remote"].format(sha=lacks))
        ctx.say("取远端提交")
        why = "not_on_remote"
        for url in _urls(repo, access):
            network = "remote" if access == "project" else "anonymous"
            for refspecs in ([f"{sha}:refs/roan/need/{sha}" for sha in missing],
                             ["+refs/heads/*:refs/roan/remote/*"]):
                code, out = prep._git(["fetch", "--no-tags", "--no-write-fetch-head", "--progress", url, *refspecs],
                                      cwd=self.store, timeout=COMMAND_SECONDS, ctx=ctx, stage="取远端提交", network=network)
                prep._check_disk_error(out)
                if not any(_git(self.store, "cat-file", "-e", sha + "^{commit}", ctx=ctx)[0] for sha in missing):
                    return
                if code and prep.AUTH_RE.search(out or ""):
                    why = "no_access"
                    break
        raise prep.PrepError(spec.PREREQUISITE, spec.TEXTS[why].format(sha=lacks))

    def _checkout(self, ctx):
        repo = self.repo
        if os.path.lexists(repo):       # an earlier turn's changes that never got back: not ours to delete
            n = 1
            while os.path.lexists(repo.with_name(f"{UNRETURNED}-{n}")):
                n += 1
            repo.rename(repo.with_name(f"{UNRETURNED}-{n}"))
        repo.mkdir(mode=0o700)
        _init(repo)
        _lend(self.store / "objects", repo / ".git/objects")
        name, email = self.author
        steps = [("update-ref", "refs/heads/" + self.branch, self.base),
                 ("symbolic-ref", "HEAD", "refs/heads/" + self.branch),
                 ("config", "user.name", name), ("config", "user.email", email),
                 ("read-tree", "--reset", "-u", self.base)]
        if self.field.get("partial"):
            steps += [("read-tree", "-m", "-u", self.base, self.field["partial"]["commit"]), ("read-tree", self.base)]
        steps.append(("update-index", "-q", "--refresh"))
        for step in steps:
            code, _, err = _git(repo, *step, ctx=ctx)
            if code and step[0] != "update-index":
                _disk(err)
                raise _invalid("paths")

    def note(self) -> str:
        return (NOTE.format(branch=self.branch, base=self.base[:12])
                + (PARTIAL if self.field.get("partial") else ""))

    # ---- after the agent

    def pack(self) -> dict:
        """What repo/ holds now against `base`, whatever became of repo/.git -> the report; "path" when there is a file."""
        if self.repo.is_symlink() or not self.repo.is_dir():
            raise Failed(spec.TEXTS["gone"])
        out = self.place / "result.git"
        shutil.rmtree(out, ignore_errors=True)
        _init(out, bare=True)
        (out / "objects/info").mkdir(parents=True, exist_ok=True)
        (out / "objects/info/alternates").write_bytes(os.fsencode(self.store / "objects") + b"\n")
        unread = []
        tree = self._tree(out, self.repo, self.place / "index", self.base, [], unread)
        if tree == _must(out, "rev-parse", self.base + "^{tree}"):
            if unread:
                raise Failed(spec.TEXTS["unreadable"])
            return {"state": "unchanged"}
        name, email = self.author
        when = f"@{int(time.time())} +0000"
        ident = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
                 for key, value in (("NAME", name), ("EMAIL", email), ("DATE", when))}
        head = _must(out, "commit-tree", tree, "-p", self.base, "-m", f"ROAN IDE: {self.tid}", env=ident)
        files = insertions = deletions = 0
        for row in _raw(out, "diff-tree", "-r", "-z", "--numstat", "--no-renames", self.base, head).split(b"\0"):
            if row:
                more, less, _ = row.split(b"\t", 2)
                files += 1
                insertions += int(more) if more != b"-" else 0
                deletions += int(less) if less != b"-" else 0
        _must(out, "update-ref", spec.OUT_REF, head)
        path = self.place / spec.RESULT_NAME
        _must(out, "bundle", "create", str(path), spec.OUT_REF, "^" + self.base)
        return {"state": "delivered", "head": head, "files": files, "insertions": insertions, "deletions": deletions,
                "path": path, "unread": bool(unread)}

    def _tree(self, out, root, index, base, excludes, unread) -> str:
        """The tree of one directory. Repositories inside it are added as the files they hold, without their history."""
        env = {"GIT_DIR": str(out), "GIT_WORK_TREE": str(root), "GIT_INDEX_FILE": str(index)}
        with contextlib.suppress(FileNotFoundError):
            index.unlink()
        _must(out, "read-tree", base or "--empty", env=env)
        opts = ["-c", f"core.excludesFile={excludes[-1]}"] if excludes else []
        links = {row.split(b"\t", 1)[1] for row in _raw(out, "ls-files", "-s", "-z", env=env).split(b"\0")
                 if row.startswith(b"160000 ")}
        inner = _nested(root)
        if inner:       # an ignored one stays out like any ignored directory
            code, ignored, _ = _git(out, *opts, "check-ignore", "-z", "--stdin", env=env, stdin=b"\0".join(inner) + b"\0")
            ignored = set(ignored.split(b"\0")) if code in (0, 1) else set()
            tracked = {p for p in inner if p in ignored
                       and _raw(out, "ls-files", "-z", "--", _literal(p), env=env)}
            inner = [p for p in inner if p not in ignored or p in tracked]
        skip = [*inner, *links]
        spec_file = self.place / f"{index.name}.paths"
        spec_file.write_bytes(b"\0".join([b".", *(b":(exclude,top,literal)" + p for p in skip)]) + b"\0")
        code, _, err = _git(out, *opts, "add", "-A", "--ignore-errors", f"--pathspec-from-file={spec_file}",
                            "--pathspec-file-nul", env=env)
        if code:
            if re.search(rb"no space left|quota exceeded", err, re.I):
                raise Failed(spec.TEXTS["disk"])
            unread.append(True)
        for n, path in enumerate(p for p in inner if p not in links):
            own = root / ".gitignore"
            rules = [*excludes, own] if own.is_file() and not own.is_symlink() else excludes
            tree = self._tree(out, root / os.fsdecode(path), index.with_name(f"{index.name}-{n}"), None, rules, unread)
            _must(out, "rm", "-r", "-f", "-q", "--cached", "--ignore-unmatch", "--", _literal(path), env=env)
            if _raw(out, "ls-tree", tree):
                _must(out, "read-tree", b"--prefix=" + path + b"/", tree, env=env)
        return _must(out, "write-tree", env=env)

    def clear(self, repo=False) -> None:
        if self.place:
            shutil.rmtree(self.place, ignore_errors=True)
        if repo and not self.repo.is_symlink():
            shutil.rmtree(self.repo, onerror=_writable)


# ---- Git, without anything of the project's or the machine's configuration

def _git(path, *args, env=None, stdin=None, ctx=None, network=False, timeout=COMMAND_SECONDS):
    """-> (exit code, output, errors) as bytes."""
    if ctx:
        ctx.check()
        timeout = min(timeout, ctx.left() or timeout)
    try:
        with git_safe.command(path, args, env=git_safe.environment(network=network)) as (cmd, own):
            done = children.run(pace.gently(cmd), timeout, env=own | (env or {}), stdin=subprocess.DEVNULL) \
                if stdin is None else _fed(pace.gently(cmd), timeout, own | (env or {}), stdin)
    except subprocess.TimeoutExpired:
        if ctx:
            ctx.check()
        return 124, b"", b"timed out"
    except git_safe.UnsafeConfig as exc:
        return 128, b"", str(exc).encode()
    return done


def _fed(cmd, timeout, env, data):
    with tempfile.TemporaryFile() as file:
        file.write(data)
        file.seek(0)
        return children.run(cmd, timeout, env=env, stdin=file)


def _out(path, *args, **kwargs) -> str:
    code, out, _ = _git(path, *args, **kwargs)
    return "" if code else out.decode(errors="replace").strip()


def _raw(path, *args, env=None) -> bytes:
    code, out, err = _git(path, *args, env=env)
    if code:
        if re.search(rb"no space left|quota exceeded", err, re.I):
            raise Failed(spec.TEXTS["disk"])
        raise Failed(spec.TEXTS["pack"])
    return out


def _must(path, *args, env=None) -> str:
    return _raw(path, *args, env=env).decode(errors="replace").strip()


def _disk(err: bytes) -> None:
    prep._check_disk_error(err.decode(errors="replace"))


def _literal(path: bytes) -> bytes:
    return b":(top,literal)" + path


def _init(path: Path, bare=False) -> None:
    path.mkdir(parents=True, exist_ok=True)
    code, _, err = _git(path, "init", "-q", *(["--bare"] if bare else []))
    if code:
        _disk(err)
        raise prep.PrepError("PREP_FAILED", spec.TEXTS["no_directory"])
    info = (path if bare else path / ".git") / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text(ATTRIBUTES)


def _header(bundle: Path) -> tuple[dict, list]:
    """-> ({ref: commit}, [prerequisite, ...]) of a complete SHA-1 bundle."""
    refs, needs = {}, []
    with bundle.open("rb") as f:
        first = f.readline(64)
        if first not in (b"# v2 git bundle\n", b"# v3 git bundle\n"):
            raise _invalid("not_bundle")
        while (line := f.readline(8192)) != b"\n":
            if line.startswith(b"@") and first.startswith(b"# v3"):
                if line.strip() != b"@object-format=sha1":
                    raise _invalid("partial_clone")
                continue
            m = REF.fullmatch(line[:-1]) if line.endswith(b"\n") else None
            if not m or len(refs) + len(needs) > 100000:
                raise _invalid("header")
            if m[1]:
                needs.append(m[2].decode())
            elif m[3]:
                refs[m[3]] = m[2].decode()
    return refs, needs


def _urls(repo: str, access) -> list:
    """Without the project's own permission there is only what anybody can read over https."""
    try:
        urls = [u for u in prep.clone_urls(repo) if u.startswith(("https://", "ssh://")) or SLUG.fullmatch(u)]
    except prep.PrepError:
        return []
    if access == "project":
        return urls
    public = [u if u.startswith("https://") else f"https://{m[1]}/{m[2]}" for u in urls
              if u.startswith("https://") or (m := SLUG.fullmatch(u))]
    return list(dict.fromkeys(public))


def _author(store, sha, ctx) -> tuple:
    code, out, _ = _git(store, "log", "-1", "--format=%an%x00%ae", sha, ctx=ctx)
    name, _, email = os.fsdecode(out).rstrip("\n").partition("\0") if not code else ("", "", "")
    clean = [re.sub(r"[<>\x00-\x1f]", "", v).strip(" .,:;\"'\\") for v in (name, email)]
    return clean[0] or clean[1] or "ROAN IDE", clean[1] or "roan-ide@localhost"


def _lend(source: Path, dest: Path) -> None:
    """Objects of its own for the checkout. Git never writes into an object file, so a hard link does."""
    for folder, _, names in os.walk(source):
        rel = Path(folder).relative_to(source)
        if rel.parts[:1] == ("info",):
            continue
        (dest / rel).mkdir(exist_ok=True)
        for name in names:
            target = dest / rel / name
            if not target.exists():
                try:
                    os.link(Path(folder, name), target)
                except OSError:
                    shutil.copy2(Path(folder, name), target)


def _nested(root: Path) -> list:
    """Repositories inside the project, outermost only, as paths relative to it."""
    found, top = [], os.fsencode(root)
    for folder, dirs, files in os.walk(top):
        if folder != top and (b".git" in dirs or b".git" in files):
            found.append(os.path.relpath(folder, top))
            dirs.clear()
        elif b".git" in dirs:
            dirs.remove(b".git")
    return sorted(found)


def _writable(function, path, _):
    """rmtree: a directory the agent made read-only."""
    with contextlib.suppress(OSError):
        os.chmod(os.path.dirname(path), 0o700)
        if not os.path.islink(path):
            os.chmod(path, 0o700)
        function(path)


def _sweep(home: Path) -> None:
    """What a killed worker left behind."""
    limit = time.time() - LEFTOVER_DAYS * 86400
    with contextlib.suppress(OSError):
        for entry in list(home.iterdir()):
            if entry.lstat().st_mtime < limit:
                shutil.rmtree(entry, ignore_errors=True)


# ---- the way back

def _mb(size) -> str:
    return f"{size / (1 << 20):.1f}".removesuffix(".0")


def lease_of(worker, task) -> dict:
    return {"worker_id": worker.worker_id, "attempt": task.get("attempt"), "leased_at": task.get("leased_at")}


async def _ask(post, path, body, ends) -> dict:
    """One request, repeated while the network or the server is not there."""
    pause = 1
    while True:
        try:
            r = await post(path, body)
            if r.status_code < 300:
                return r.json()
            if r.status_code < 500 and r.status_code not in (408, 429):
                try:
                    told = r.json()
                except ValueError:
                    told = {}
                told = told.get("detail") if isinstance(told.get("detail"), dict) else told
                if told.get("error_code") == "TOO_LARGE":
                    raise Failed(spec.TEXTS["too_large"].format(size=_mb(body["size"]), limit=_mb(told.get("max_bytes") or 0)))
                raise Failed(spec.TEXTS["refused"].format(code=told.get("error_code") or r.status_code))
        except (httpx.HTTPError, TimeoutError, asyncio.TimeoutError):
            pass
        if time.monotonic() + pause > ends:
            raise Failed(spec.TEXTS["network"])
        await asyncio.sleep(pause)
        pause = min(pause * 2, 30)


async def _send(post, tid, own, path: Path, ends) -> str:
    root = f"/w/tasks/{tid}/workspace"
    size, digest = path.stat().st_size, await asyncio.to_thread(att.sha256_file, path)

    def piece(offset, length):
        with path.open("rb") as stream:
            stream.seek(offset)
            return stream.read(length)

    async def put(link, offset, length, mime):
        pause = 1
        while True:
            try:
                return await asyncio.to_thread(lambda: att._put(link, piece(offset, length), mime))
            except att.AttachmentError as exc:
                if not exc.transient or time.monotonic() + pause > ends:
                    raise Failed(spec.TEXTS["storage"]) from None
            await asyncio.sleep(pause)
            pause = min(pause * 2, 30)

    row = await _ask(post, root, own | {"name": spec.RESULT_NAME, "size": size, "sha256": digest, "mime": spec.MIME}, ends)
    plan, parts = row.get("upload"), None
    if plan and plan.get("multipart"):
        parts = []
        for n in range(1, plan["parts"] + 1):
            urls = (await _ask(post, f"{root}/{row['id']}/parts", own | {"numbers": [n]}, ends))["urls"]
            parts.append({"n": n, "etag": await put(urls[str(n)], (n - 1) * plan["part_size"], plan["part_size"], None)})
    elif plan:
        await put(plan["url"], 0, size, spec.MIME)
    if plan:
        row = await _ask(post, f"{root}/{row['id']}/complete", own | {"parts": parts}, ends)
    if row.get("status") != "ready" or row.get("sha256") != digest:
        raise Failed(spec.TEXTS["mismatch"])
    return row["id"]


async def give_back(worker, task, job: Job, log=lambda text: None) -> dict:
    """Once per lease, before the task's completion is reported. repo/ goes only when its changes are with the server.
    -> what was reported, "kept" when repo/ is still the only copy."""
    if job.done:
        return {}
    job.done = True
    own, ends = lease_of(worker, task), time.monotonic() + SEND_SECONDS
    try:
        found = await asyncio.to_thread(job.pack)
        path = found.pop("path", None)
        if found.pop("unread", False):
            log(f"task {job.tid} workspace: some files could not be read")
        if path:
            found["attachment_id"] = await _send(worker.post, job.tid, own, path, ends)
    except Exception as exc:
        text = str(exc) if isinstance(exc, Failed) else spec.TEXTS["pack"]
        log(f"task {job.tid} workspace not returned: {type(exc).__name__}: {text}")
        found = {"state": "failed", "error": text}
    try:
        await _ask(worker.post, f"/w/tasks/{job.tid}/workspace/report", own | found, max(ends, time.monotonic() + 60))
        kept = found["state"] == "failed"
    except Exception as exc:
        log(f"task {job.tid} workspace report refused: {exc if isinstance(exc, Failed) else type(exc).__name__}")
        kept = found["state"] != "unchanged"
    await asyncio.to_thread(job.clear, not kept)
    return found | {"kept": kept}
