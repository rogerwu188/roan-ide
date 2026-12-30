"""Read-only checkout verification shared by finished tasks, slim and resume.

Only the worker-selected, locked mirror may fetch objects. Git in the task's
writable repository is used strictly as a local tree / index / ref reader.
"""
import hashlib
import os
import re
import stat
import sys
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from common import config
from worker import prep, salvage
from worker.clean_policy import Keep

LOCAL = {"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}
DOT = Path("repo/.git")


def require(ok, code="unsafe_repo", detail=None):
    """detail: which path, which rule. Without one the place of the check stands for the rule."""
    if not ok:
        if detail is None:
            frame = sys._getframe(1)
            detail = f"rule {Path(frame.f_code.co_filename).stem}.{frame.f_code.co_name}:{frame.f_lineno}"
        raise Keep(code, detail)


def local(repo, *args, stdin=None):
    return salvage.run(repo, *args, env=LOCAL, stdin=stdin)


def digest(path, *, blob=False, dir_fd=None):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), "rb") as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
        h = hashlib.sha1(f"blob {st.st_size}\0".encode()) if blob else hashlib.sha256()
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
        return h.hexdigest()


def settings(repo, name):
    """Enumerate both files independently, never expand an include or accept duplicate keys."""
    out = local(repo, "config", "--file", name, "--no-includes", "--null", "--list")
    result = {}
    for row in out.split("\0"):
        if row:
            key, sep, value = row.partition("\n")
            require(sep and key not in result)
            result[key] = value
    return result


CORE = {"core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
        "core.ignorecase", "core.precomposeunicode", "remote.origin.url"}
PARTIAL = {"remote.origin.promisor", "remote.origin.partialclonefilter"}


def cache_identity(mirror, url, scope, source, *, alias_checkout=None):
    require(prep._bare_cache(mirror) and mirror.resolve(strict=True) == mirror
            and not any(os.path.lexists(mirror / name) for name in ("info/grafts", "refs/replace", "config.worktree")))
    cfg = settings(mirror, "config")
    require(cfg.get("core.bare") == "true"
            and cfg.get("remote.origin.promisor", "true") == "true"
            and cfg.get("remote.origin.partialclonefilter", "blob:none") == "blob:none"
            and cfg.get("remote.origin.fetch", "") in ("", "+refs/heads/*:refs/remotes/origin/*"))
    require(prep._scope(mirror) == scope and prep._marker(mirror, "ar-prep-source") == source)
    # Filtered fetches by literal URL persist one pair per spelling, even
    # for origin's own URL. Only GitHub's standard spellings can share a
    # mirror. Validate every key before expanding any URLs.
    aliases = set()
    extra = cfg.keys() - CORE - PARTIAL - {"remote.origin.fetch"}
    if extra:
        origin = cfg.get("remote.origin.url")
        require(alias_checkout is not None and scope and source and prep._origin(alias_checkout) == url
                and prep._github(url) and prep._same_source(origin, url))
        for key in extra:
            match = re.fullmatch(r"remote\.(.+)\.(?:promisor|partialclonefilter)", key)
            require(match)
            alias = match[1]
            require(prep._same_source(origin, alias)
                    and cfg.get(f"remote.{alias}.promisor") == "true"
                    and cfg.get(f"remote.{alias}.partialclonefilter") == "blob:none")
            aliases.add(alias)
    prep._check_source(mirror, url, None)
    for alias in aliases - {url}:
        prep._check_source(mirror, alias, None)
    return mirror.stat().st_dev, mirror.stat().st_ino


class MirrorBusy(Exception):
    """Archive verification must retry outside the shared cloud thread pool."""


@contextmanager
def archive_lock(mirror):
    """Try both parts of prep._locked without waiting, even on an old mirror."""
    with ExitStack() as held:
        lock = prep._lock(mirror)
        if not lock.acquire(blocking=False):
            raise MirrorBusy
        held.callback(lock.release)
        try:
            # No prep context means nonblocking. Unlike cleanup we must also
            # serialize with the first writer to create the publication lock.
            held.enter_context(prep.mirror_file_lock(mirror, create=True))
        except BlockingIOError:
            raise MirrorBusy from None
        yield


def cache_for(root, proof, repo, *, filtered_alias=False):
    """Never discover a mirror by following alternates, or try another project's trust modes."""
    slug, record = proof["repo"], proof["checkout"]
    base = config.get("AGENT_RUNTIME_GIT_BASE") or ""
    urls = prep.clone_urls(slug, base)
    primary = prep._primary(root, slug, base)
    scope = prep.cache_scope(dict(project=proof["project"], trusted=record["trusted"]), record["mode"], "") \
        if "metadata" in record else ""
    candidates = [prep._existing_path(primary, slug, urls)]
    if scope:
        candidates.append(prep._scope_path(primary, scope))
    for candidate in candidates:
        mirror, url = prep.cached_mirror(candidate, urls)
        if not url or not prep.managed_checkout(repo, mirror, url):
            continue
        require(re.fullmatch(r"(?:https://|ssh://(?:git@)?|git@)[A-Za-z0-9.-]+[:/][A-Za-z0-9_./-]+", url)
                or (salvage.LOCAL_REMOTES and url.startswith("file:///")), "no_remote")
        source = record.get("source", "")
        require(not record["sparse"] or (scope and source))
        # Git writes the promisor and filter separately during a fetch. Read
        # both under the same mirror lock used by preparation and refresh.
        with archive_lock(mirror) if filtered_alias else nullcontext():
            identity = cache_identity(mirror, url, scope, source, alias_checkout=repo if filtered_alias else None)
        return mirror, url, scope, source, identity
    raise Keep("no_remote")


def check_cache(cache):
    mirror, url, scope, source, identity = cache
    require(cache_identity(mirror, url, scope, source) == identity, "no_remote")


def checkout_only(record):
    if "only" not in record:
        return ()
    only = prep.validate_paths(record["only"], only=True)
    require(only and record["sparse"] is True and list(only) == record["only"])
    return only


def archive_metadata(repo, seal, pushed):
    """A depth-limited fetch can add .git/shallow to an initially complete checkout.

    Only an independent final push can cover a new history boundary. Preserve the seal on every
    other input, and reject a cut through any unpublished work. Never use this for eviction.
    """
    if prep.checkout_metadata(repo) == seal:
        return True
    if (not re.fullmatch("[0-9a-f]{40}", pushed or "")
            or prep.checkout_metadata(repo, without_shallow=True) != seal):
        return False
    path = repo / ".git/shallow"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= 4096 * 41)
        cuts = f.read(4096 * 41 + 1).decode("ascii").splitlines()
    if not cuts or any(not re.fullmatch("[0-9a-f]{40}", cut) for cut in cuts):
        return False
    if set(cuts) != salvage.present(repo, cuts):
        return False
    private = local(repo, "rev-list", "--all", "--reflog", "HEAD", *cuts, "--not", pushed)
    return set(cuts).isdisjoint(private.splitlines())


def check_metadata(repo, mirror, url, record, *, archive_push=None):
    require(prep.managed_checkout(repo, mirror, url))
    paths = prep.validate_paths(record["paths"])
    only = checkout_only(record)
    require(list(paths) == record["paths"] and type(record["sparse"]) is bool)
    if "metadata" in record:
        require(archive_metadata(repo, record["metadata"], archive_push))
    dot = repo / ".git"
    for n in ("commondir", "modules", "worktrees", "info/grafts", "refs/replace", "info/attributes"):
        if n == "worktrees" and (dot / n).is_dir() and not (dot / n).is_symlink() and not os.listdir(dot / n):
            continue     # what is left once the last linked worktree is gone
        require(not os.path.lexists(dot / n), detail=f"repo/.git/{n}: must not exist")
    cfg = settings(repo, ".git/config")
    allowed = CORE | {"user.name", "user.email", "remote.origin.fetch"}
    if cfg.get("core.fsmonitor") in ("true", "false"):   # the built-in monitor; a path would be a program to run
        allowed = allowed | {"core.fsmonitor"}
    odd = sorted(cfg.keys() - allowed - PARTIAL - {"extensions.worktreeconfig"})
    require(not odd, detail=f"repo/.git/config: {', '.join(odd)[:200]} not known")
    require(cfg.get("core.bare") == "false" and cfg.get("core.filemode") == "true"
            and cfg.get("remote.origin.fetch") == "+refs/heads/*:refs/remotes/origin/*")
    if record["sparse"]:
        require(cfg.keys() <= allowed | PARTIAL | {"extensions.worktreeconfig"}
                and cfg.get("extensions.worktreeconfig") == "true"
                and cfg.get("remote.origin.promisor") == "true"
                and cfg.get("remote.origin.partialclonefilter") == "blob:none")
        wt = settings(repo, ".git/config.worktree")
        require(wt.keys() <= {"core.sparsecheckout", "core.sparsecheckoutcone", "index.sparse"}
                and wt.get("core.sparsecheckout") == "true" and wt.get("core.sparsecheckoutcone", "false") == "false"
                and wt.get("index.sparse", "false") == "false")
        expected = "\n".join(prep.sparse_rules(paths, only)) + "\n"
        require((dot / "info/sparse-checkout").read_bytes() == expected.encode())
    else:
        # Historical full checkouts had neither key. New ones borrow filtered history.
        require(cfg.keys() <= allowed | PARTIAL and (not cfg.keys() & PARTIAL or
                (cfg.get("remote.origin.promisor") == "true"
                 and cfg.get("remote.origin.partialclonefilter") == "blob:none"))
                and not os.path.lexists(dot / "info/sparse-checkout")
                and not os.path.lexists(dot / "config.worktree"))
    return paths, only


# What Git itself leaves in .git besides the checkout's own files (2026-12-23, 示例工位: 51 of 60 sparse checkouts refused,
# most for the monitor's empty cookies directory alone). Nothing here is anybody's work: the file-system monitor's
# socket and cookies, the other half of a split index, derived commit graphs, notes about the last fetch / reset.
MONITOR, SOCKET = DOT / "fsmonitor--daemon", DOT / "fsmonitor--daemon.ipc"
COOKIE = re.compile(r"[0-9]+-[0-9]+")
GRAPH = re.compile(r"objects/info/(?:commit-graph|packs|commit-graphs/(?:commit-graph-chain|graph-[0-9a-f]{40}\.graph))")
STALE_LOCK_S = 12 * 3600        # Git's own limit: it takes no notice of an older gc.pid


def stale_lock(name, st, now=None):
    """repo/.git/gc.pid or objects/maintenance.lock of a run that was killed: nobody removes it any more."""
    return (name in (DOT / "gc.pid", DOT / "objects/maintenance.lock") and stat.S_ISREG(st.st_mode)
            and st.st_size <= 512 and st.st_mtime < (now or time.time()) - STALE_LOCK_S)


def git_own(name, entry):
    """A structure Git is known to make by itself, of the exact kind it makes (snapshot: no symlink, no mount,
    one link, our own). None: not one of them; False: the name of one, but not what Git leaves there."""
    mode, size = entry[2], entry[3]
    if name in (MONITOR, MONITOR / "cookies", DOT / "objects/info/commit-graphs", DOT / "worktrees"):
        return stat.S_ISDIR(mode)            # worktrees: check_metadata has seen that it is empty
    if name == SOCKET:
        return stat.S_ISSOCK(mode)
    if name.is_relative_to(MONITOR):
        return (name.parent == MONITOR / "cookies" and stat.S_ISREG(mode) and size == 0
                and bool(COOKIE.fullmatch(name.name)))
    relative = name.relative_to(DOT).as_posix()
    if (re.fullmatch(r"sharedindex\.[0-9a-f]{40}", relative) or GRAPH.fullmatch(relative)
            or relative in ("FETCH_HEAD", "packed-refs", "gc.pid", "objects/maintenance.lock")):
        return stat.S_ISREG(mode)            # refs in packed-refs are compared, locks were judged by snapshot
    if relative.startswith(("refs/", "logs/refs/")) and stat.S_ISDIR(mode):
        return True                          # a ref's directory outlives the ref; files in it are judged one by one
    return None


def check_admin_files(files, ref, objects, repo=None):
    """--template= creates no hooks or auxiliary admin data. Never discard arbitrary files inside .git."""
    known = {"HEAD", "index", "shallow", "config", "config.worktree", "info/sparse-checkout",
             "COMMIT_EDITMSG", "objects/info/alternates", ref, "logs/HEAD", "logs/" + ref}
    allowed = {DOT / name for name in known}
    dirs = {parent for name in allowed for parent in name.parents} | {DOT / "objects/pack", DOT / "refs/tags"}
    for name, entry in files.items():
        if not name.is_relative_to(DOT):
            continue
        own = git_own(name, entry)
        if own:
            continue
        require(own is None, detail=f"{name.as_posix()}: not what Git's own file of this name looks like")
        if name == DOT / "ORIG_HEAD" and repo is not None:
            require(stat.S_ISREG(entry[2]) and entry[3] <= 41, detail=f"{name.as_posix()}: not a commit id")
            require((repo / ".git/ORIG_HEAD").read_text().strip() in objects, "unpushed_kept",
                    f"{name.as_posix()}: a commit outside the pushed history")
        elif stat.S_ISDIR(entry[2]):
            require(name in dirs or re.fullmatch(r"objects/[a-f0-9]{2}", name.relative_to(DOT).as_posix()),
                    detail=f"{name.as_posix()}/: a directory not known to be Git's own")
        elif name.is_relative_to(DOT / "objects") and name != DOT / "objects/info/alternates":
            require(len(name.parts) == 5 and re.fullmatch("[a-f0-9]{2}", name.parts[3])
                    and "".join(name.parts[3:]) in objects, "unpushed_kept",
                    f"{name.as_posix()}: an object outside the pushed history")
        else:
            require(name in allowed, detail=f"{name.as_posix()}: a file not known to be Git's own")


def audit(repo, mirror, url, sha, branch, record, files):
    """Require a complete stage-zero index and byte-for-byte equality of the selected working tree."""
    paths, only = check_metadata(repo, mirror, url, record)
    ref = "refs/heads/" + branch
    require(local(repo, "symbolic-ref", "HEAD") == ref)
    require(local(repo, "rev-parse", "--verify", "HEAD") == sha
            and local(repo, "for-each-ref", "--format=%(refname)") == ref
            and not local(repo, "rev-list", "--max-count=1", "--reflog", "--not", sha), "unpushed_kept")
    # Ignore absent promisor blobs in history. Every local object must still
    # be reachable, including commits whose branches and reflogs were dropped.
    objects = set(local(repo, "rev-list", "--objects", "--no-object-names", "--missing=print", sha).splitlines())
    require(sha in objects)
    if record["sparse"]:
        check_admin_files(files, ref, objects, repo)
    else:
        # Old full checkouts used Git's default templates, preserved in the slim directory.
        for name, entry in files.items():
            if name.is_relative_to(DOT / "objects") and stat.S_ISREG(entry[2]) and name != DOT / "objects/info/alternates":
                require(git_own(name, entry) or len(name.parts) == 5 and "".join(name.parts[3:]) in objects,
                        "unpushed_kept", f"{name.as_posix()}: an object outside the pushed history")
    wanted = prep._selection(repo, sha, paths, None, full=not record["sparse"], only=only)
    tree = {}
    for row in local(repo, "ls-tree", "-rz", "--full-tree", sha).split("\0"):
        if row:
            meta, name = row.split("\t", 1)
            mode, kind, oid = meta.split()
            require(kind == "blob" and mode in ("100644", "100755") and name not in tree)
            tree[name] = (mode, oid)
    # Disable Git's automatic clearing of skip-worktree on a materialized file.
    index = local(repo, "-c", "core.sparseCheckout=false", "ls-files", "-v", "--stage", "-z")
    seen = set()
    for row in index.split("\0"):
        if row:
            meta, name = row.split("\t", 1)
            flag, mode, oid, stage = meta.split()
            require(stage == "0" and flag == ("H" if name in wanted else "S") and name not in seen
                    and tree.get(name) == (mode, oid), "dirty")
            seen.add(name)
    require(seen == tree.keys() and wanted, "dirty")
    selected = {Path("repo") / name for name in wanted}
    expected = selected | {d for name in selected for d in name.parents if d != Path(".")}
    actual = {p for p in files if p.is_relative_to("repo") and not p.is_relative_to(DOT)}
    odd = min(actual ^ expected, default=None)
    require(odd is None, "dirty", f"{odd}: " + ("missing" if odd in expected else "not part of the commit"))
    for name, oid in wanted.items():
        mode, expected_oid = tree[name]
        bits = files[Path("repo") / name][2]
        require(oid == expected_oid and stat.S_ISREG(bits)
                and stat.S_IMODE(bits) in ((0o644, 0o664) if mode == "100644" else (0o755, 0o775))
                and digest(repo / name, blob=True) == oid, "dirty", f"repo/{name}: changed")
    return wanted


def check_blobs(mirror, sha, record, wanted):
    """No lazy download, even on Git releases predating --no-lazy-fetch."""
    require(prep._selection(mirror, sha, record["paths"], None, full=not record["sparse"],
                            only=checkout_only(record)) == wanted)
    ids = set(wanted.values())
    have = local(mirror, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                 stdin="".join(oid + "\n" for oid in ids))
    require(set(have.splitlines()) == {oid + " blob" for oid in ids}, "no_remote")
