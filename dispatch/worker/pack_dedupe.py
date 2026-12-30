"""Offline reclamation of duplicate objects in finished, still borrowed checkouts."""
import hashlib
import os
import re
import stat
import subprocess

from worker import children, git_safe, mirror_history, prep, prep_cache, project_cleanup
from worker.clean_policy import Keep

SIDES = (".idx", ".pack", ".promisor", ".rev")
BUSY = ("worktrees", "commondir", "modules", "info/grafts", "refs/replace", "objects/pack/multi-pack-index",
        "rebase-apply", "rebase-merge", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
        "gc.pid", "objects/maintenance.lock", "ar-promisor-reclaim")


def _over(policy):
    """No time left, or an order has come: give way at once. Nothing is published until the very end."""
    return policy.overdue() or bool(getattr(policy, "wanted", None) and policy.wanted())


def _duplicates(policy, mirror, ids):
    """Read through a non-promisor reader. An index hit in a damaged cache isn't enough."""
    result = set()
    with (mirror_history.idle_commands(policy.left(300), lambda: not _over(policy)) as ctx,
          prep._blob_reader(mirror, None, ctx) as reader, prep._object_list(ids) as stream):
        with git_safe.command(reader, ["cat-file", "--batch"]) as (cmd, env):
            with children.child(cmd, env=env, stdin=stream, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL) as git:
                ctx.child = git
                for oid in ids:
                    if _over(policy):
                        raise Keep("running", "borrowed object check interrupted")
                    row = git.stdout.readline(128).split()
                    if row == [oid.encode(), b"missing"]:
                        continue
                    if len(row) != 3 or row[0] != oid.encode() or not row[2].isdigit():
                        raise Keep("git_error", "unreadable borrowed object")
                    digest = hashlib.sha1(row[1] + b" " + row[2] + b"\0")
                    left = int(row[2])
                    while left:
                        chunk = git.stdout.read(min(left, 1 << 20))
                        if not chunk or _over(policy):
                            raise Keep("git_error", "borrowed object check incomplete")
                        digest.update(chunk)
                        left -= len(chunk)
                    if git.stdout.read(1) != b"\n" or digest.hexdigest() != oid:
                        raise Keep("git_error", "damaged borrowed object")
                    result.add(oid)
                if git.wait(timeout=30):
                    raise Keep("git_error", "cannot verify borrowed objects")
    return result


def _files(policy, base):
    group = {}
    for file in base.parent.glob(base.name + ".*"):
        policy.check(file)
        st = file.lstat()
        if (file.suffix not in SIDES or file.stem != base.name or not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1 or st.st_uid != os.geteuid()):
            return {}
        group[file] = (st.st_ino, st.st_size, st.st_mtime_ns)
    return group if all(base.with_suffix(ext) in group for ext in (".pack", ".idx")) else {}


def _idle(policy, repo):
    dot = repo / ".git"
    policy.idle(repo.parent)
    policy.check(dot / "objects/pack")
    if (any(os.path.lexists(dot / name) for name in BUSY) or any(dot.glob("*.lock"))
            or any(dot.glob("refs/**/*.lock")) or any((dot / "objects/pack").glob("*.lock"))):
        raise Keep("running", "busy or shared checkout")


def reclaim(policy, repo):
    """Use only the existing alternate. Never copy a task object into the shared store."""
    from worker import cleanup
    dot = repo / ".git"
    pack_dir = dot / "objects/pack"
    if (policy.dry_run or _over(policy) or repo.is_symlink() or dot.is_symlink()
            or not (dot / "objects/info/alternates").is_file() or not any(pack_dir.glob("pack-*.idx"))
            or os.path.lexists(dot / "ar-dedupe") or (repo.parent / ".ar-session-slim").exists()):
        return
    _idle(policy, repo)
    policy.trusted(repo)
    store = project_cleanup.checkout_store(policy.work, repo)
    if not store:
        return
    mirror, url = store
    policy.check(mirror / "objects")
    if (mirror / "gc.pid").exists() or (mirror / "objects/maintenance.lock").exists():
        return
    generation = prep_cache.generation(mirror)
    if not generation:
        return
    packs = {}
    for idx in pack_dir.glob("pack-*.idx"):
        if _over(policy):
            return
        base = idx.with_suffix("")
        if re.fullmatch(r"pack-[a-f0-9]{40}", base.name) and (group := _files(policy, base)):
            packs[base] = group, cleanup._idx_oids(idx, 20)
    if not packs:
        return
    duplicate = _duplicates(policy, mirror, sorted(set().union(*(oids for _, oids in packs.values()))))
    todo = {base: (group, ids) for base, (group, ids) in packs.items() if ids & duplicate}
    if not todo:
        return

    def git(*args, data=None):
        if _over(policy):
            raise Keep("running", "deduplication interrupted")
        return project_cleanup.git(repo, *args, local_only=True, stdin=data, timeout=policy.left(300),
                                   stop=getattr(policy, "wanted", None))

    # Keep non-duplicates, including unreachable objects. Never mark a local commit as promised.
    retained = {True: set(), False: set()}
    for base, (group, ids) in todo.items():
        if _over(policy):
            raise Keep("running", "an order has come")
        git("verify-pack", str(base.with_suffix(".idx")))
        retained[base.with_suffix(".promisor") in group].update(ids - duplicate)
    retained[True] -= retained[False]
    _idle(policy, repo)
    stage = dot / "ar-dedupe"
    stage.mkdir(mode=0o700)
    identity = stage.stat()
    moved, published = [], []
    freed = 0
    try:
        for promised, keep in retained.items():
            if not keep:
                continue
            digest = git("pack-objects", "-q", str(stage / "pack"), data="".join(o + "\n" for o in sorted(keep)))
            if not re.fullmatch("[a-f0-9]{40}", digest):
                raise Keep("git_error", "unexpected pack name")
            new = stage / ("pack-" + digest)
            if cleanup._idx_oids(new.with_suffix(".idx"), 20) != keep or any(pack_dir.glob(new.name + ".*")):
                raise Keep("git_error", "pack contents changed or already present")
            git("verify-pack", str(new.with_suffix(".idx")))
            if promised:
                new.with_suffix(".promisor").touch()
            for ext in reversed(SIDES):   # publish index last
                src = new.with_suffix(ext)
                if src.exists():
                    os.link(src, pack_dir / src.name)
                    published.append(src)
                    freed -= src.stat().st_size
        _idle(policy, repo)
        with mirror_history._try_lock(mirror):
            if not os.path.samestat(identity, stage.lstat()):
                raise Keep("running", "staging area changed")
            if (_over(policy) or generation != prep_cache.generation(mirror)
                    or not prep.managed_checkout(repo, mirror, url)
                    or any(group != _files(policy, base) for base, (group, _) in todo.items())):
                raise Keep("running", "pack or borrower changed")
            for group, _ in todo.values():
                for src, (_, size, _) in group.items():
                    os.rename(src, stage / src.name)
                    moved.append(src)
                    freed += size
            ids = sorted(set().union(*(oids for _, oids in todo.values())))
            if (git("cat-file", "--batch-check=%(objectname)", data="".join(o + "\n" for o in ids)).splitlines() != ids
                    or generation != prep_cache.generation(mirror) or not prep.managed_checkout(repo, mirror, url)):
                raise Keep("git_error", "objects no longer readable")
    except BaseException:
        if not os.path.samestat(identity, stage.lstat()):
            raise
        # Restore all old files first. If even rollback fails, leave the
        # staging directory intact for recovery and block subsequent sweeps.
        for src in moved:
            os.rename(stage / src.name, src)
        for src in published:
            dest = pack_dir / src.name
            if src.samefile(dest):
                dest.unlink()
        for file in stage.iterdir():
            if re.fullmatch(r"pack-[0-9a-f]{40}", file.stem) and file.suffix in SIDES:
                file.unlink()
        stage.rmdir()
        raise
    for file in [*published, *(stage / src.name for src in moved)]:
        file.unlink()
    stage.rmdir()
    return len(todo), max(freed, 0)
