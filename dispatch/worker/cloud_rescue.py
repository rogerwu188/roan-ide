"""Rescue committed, staged and working versions without writing to the source repository."""
import os
import re
import select
import subprocess
import time
from pathlib import Path

from adapters.base import own_secrets
from worker import children, git_lookup, git_safe, pace, salvage
from worker.clean_policy import Keep, PRIVATE


def check_objects(scratch, heads, known, *, check_names=False):
    """Inspect the outgoing range, including intermediate versions and innocuous filenames."""
    if salvage.committed_secret(scratch, heads, known, strict=True):
        raise Keep("protected")
    revisions = "\n".join([*heads, *("^" + c for c in known)]) + "\n"
    objects = salvage.run(scratch, "rev-list", "--objects", "--no-object-names", "--stdin", stdin=revisions)
    scan_objects(scratch, salvage.run(scratch, "cat-file", "--batch-check", stdin=objects + "\n"),
                 raw=check_names)


def scan_blob(scratch, oid, length):
    """Stream a large blob without ever retaining a whole media file in the cleaner."""
    from adapters.base import scan_patterns
    keys, overlap = scan_patterns()
    tail = b""
    end = time.monotonic() + pace.left(60)
    with git_safe.command(scratch, ["cat-file", "blob", oid]) as (cmd, env), children.child(
            pace.gently(cmd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            while True:
                pace.tick()
                if time.monotonic() >= end:
                    raise Keep("unverifiable")
                if not select.select([proc.stdout], [], [], 1)[0]:
                    continue
                block = os.read(proc.stdout.fileno(), 1 << 20)
                if not block:
                    break
                length -= len(block)
                data = tail + block
                if PRIVATE.search(data) or any(value in data for value in keys):
                    raise Keep("protected")
                tail = data[-overlap:]
            if proc.wait(timeout=pace.left(5)) or length:
                raise Keep("unverifiable")
        except BaseException:
            if proc.poll() is None:
                children.end(proc)
            raise


def scan_objects(scratch, sizes, *, raw=False):
    """Check object bytes in bounded batches, including objects absent from the working copy."""
    from worker import dedicated_guard
    secrets = [s.encode() for s in own_secrets() if s]
    batch, size = [], 0

    def scan():
        data = os.fsencode(salvage.run(scratch, "cat-file", "--batch", stdin="\n".join(batch) + "\n"))
        if raw:
            # A bare object dump may contain unreachable trees. Check each tree entry's name too.
            for name in re.findall(rb"(?:100644|100755|120000|160000|40000) ([^\0]+)\0", data):
                if dedicated_guard.secret(os.fsdecode(name)):
                    raise Keep("protected")
        if (PRIVATE.search(data) or any(key in data for key in secrets)
                or b"version https://git-lfs.github.com/spec/v1" in data):
            # LFS pointers alone are not a backup of the file.
            raise Keep("protected")

    for line in sizes.splitlines():
        oid, kind, length = line.split()
        pace.tick()
        if kind == "blob" and int(length) > 32 << 20:
            scan_blob(scratch, oid, int(length))
            continue
        if kind not in ("blob", "tree", "commit", "tag") or int(length) > 32 << 20:
            raise Keep("unverifiable")
        if batch and (size + int(length) > 8 << 20 or len(batch) >= 512):
            scan()
            batch, size = [], 0
        batch.append(oid)
        size += int(length)
    if batch:
        scan()
    elif not sizes:
        raise Keep("unverifiable")


def missing(scratch, wanted, known):
    if not wanted:
        return []
    revisions = "\n".join([*wanted, *("^" + c for c in known)]) + "\n"
    lines = salvage.run(scratch, "rev-list", "--parents", "--stdin", stdin=revisions).splitlines()
    parents = {oid for line in lines for oid in line.split()[1:]}
    heads = sorted(line.split()[0] for line in lines if line.split()[0] not in parents)
    if (lines and not heads) or any(not re.fullmatch("[0-9a-f]{40}", h) for h in heads):
        raise Keep("unverifiable")
    return heads


def publish(scratch, policy, name, slug, url, heads, bases=()):
    """Use only the worker's destination. Every independent line of history must be verified.
    bases: commits this very remote has just handed out, though none of its branches ends there any more."""
    from worker import cleanup
    cached = policy.remote_heads.get(slug)
    if isinstance(cached, Keep):
        raise Keep("push_failed")
    if isinstance(cached, cleanup.RemoteHeads) and cached.url == url:
        remote = cached.refs
    else:
        try:
            remote = salvage.remote_tips(scratch, url, "remote")
        except salvage.GitError:
            policy.remote_heads[slug] = Keep("unverifiable")
            raise
        policy.remote_heads[slug] = cleanup.RemoteHeads(url, remote)
    advertised = salvage.present(scratch, set(remote.values()))
    if not missing(scratch, heads, advertised):
        return
    # Without the bases every commit since the beginning looks unsent as soon as the branch they came from has
    # moved on, and the contents of the old ones were never fetched.
    known = advertised | set(bases)
    pending = missing(scratch, heads, known)
    if not pending:     # nothing beyond the bases, but no branch holds them
        raise Keep("push_failed")
    check_objects(scratch, pending, known)
    for sha in pending:
        ref = f"refs/heads/ar/{name}-rescue"
        if ref in remote:
            ref += "-" + sha[:12]
        if ref in remote:
            raise Keep("push_failed")
        try:
            salvage.run(scratch, "push", "--quiet", "--no-verify", url, f"{sha}:{ref}",
                        network="remote", env=salvage.NEGOTIATE, timeout=salvage.PUSH_TIMEOUT)
            # A write invalidates the snapshot. Its mandatory readback becomes this round's new proof.
            remote = salvage.remote_tips(scratch, url, "remote")
            policy.remote_heads[slug] = cleanup.RemoteHeads(url, remote)
        except salvage.GitError:
            raise Keep("push_failed") from None
        if remote.get(ref) != sha:
            raise Keep("push_failed")
    # Recheck all heads together. A branch may have changed since its individual readback.
    if missing(scratch, heads, salvage.present(scratch, set(remote.values()))):
        raise Keep("push_failed")
    policy.log(f"cleanup: {name} 已在远端核实 {len(pending)} 个救援分支")


def commit(scratch, tree, parent, message, *, dates=None):
    return salvage.run(scratch, "-c", "user.name=agent-runtime", "-c", "user.email=agent-runtime@localhost",
                       "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message, env=dates)


def versions(repo, scratch, changes, secrets, parent, *, dates=None):
    """An independent index keeps both a staged version and a later edit of the same file."""
    env = {"GIT_INDEX_FILE": str(scratch / "changes.index")}
    salvage.run(scratch, "read-tree", *([parent] if parent else ["--empty"]), env=env)
    tip = parent
    for staged in (True, False):
        records = []
        for name, (index, work) in changes.items():
            value = index if staged else work
            if value is None:
                continue
            if value == "-":
                records.append("0 " + "0" * 40 + "\t" + name)
                continue
            if staged:
                mode, oid = value
            else:
                file = repo / name
                if file in secrets:
                    continue
                if not file.is_file() or file.resolve() != file:
                    raise Keep("unsafe_path")
                mode = "100755" if file.lstat().st_mode & 0o111 else "100644"
                oid = salvage.run(scratch, "hash-object", "-w", "--no-filters", "--", str(file))
            records.append(f"{mode} {oid}\t{name}")
        if not records:
            continue
        salvage.run(scratch, "update-index", "-z", "--index-info", env=env, stdin="\0".join(records) + "\0")
        tree = salvage.run(scratch, "write-tree", "--missing-ok", env=env)
        if not tip or tree != salvage.run(scratch, "rev-parse", tip + "^{tree}"):
            tip = commit(scratch, tree, tip, "agent-runtime: rescue " + ("index" if staged else "worktree"), dates=dates)
    return tip


def bundle(scratch, heads, known, file):
    """Only objects beyond verified remote history go into the durable retry file."""
    for i, head in enumerate(heads):
        salvage.run(scratch, "update-ref", f"refs/heads/recovery/{i}", head)
    exclude = "".join("^" + k + "\n" for k in known)
    salvage.run(scratch, "-c", "pack.window=0", "-c", "pack.threads=1", "bundle", "create", "--quiet",
                str(file), "--branches", "--stdin", stdin=exclude)
    file.chmod(0o600)
    salvage.run(scratch, "bundle", "verify", "--quiet", str(file))
    if {s.split()[0] for s in salvage.run(scratch, "bundle", "list-heads", str(file)).splitlines()} != set(heads):
        raise Keep("unverifiable")
    with file.open("rb") as stream:
        os.fsync(stream.fileno())
        if not stream.readline().startswith(b"# v"):
            raise Keep("unverifiable")
        prerequisites = []
        for line in stream:
            if not line.startswith(b"-"):
                break
            prerequisites.append(line[1:41].decode("ascii"))
    return prerequisites


def own_tips(repo, dot, tips, own, keep=None):
    """Without the commits that only came from the remote: branches somebody has since deleted or rewritten there.
    This directory has no copy of them (they are in the shared cache, which stays) and in a partial clone their files
    were never here, so no attempt to save them could succeed. keep: the commit a continuation starts from."""
    others = set(tips) - set(own) - {keep}
    return set(tips) - git_lookup.received(dot / "objects", others)


def inspect_history(policy, repo, slug):
    """Prove history against the advertised refs without fetching, staging or pushing."""
    from worker import cleanup, cloud_cleanup, prep
    checkout = (repo / ".git").is_dir()
    local = cloud_cleanup.local_commits(repo) if checkout else set()
    try:
        verified = cleanup.remote_heads(policy, slug) if checkout and slug and not prep.is_local_path(slug) else set()
    except Keep:
        verified = set()
    if not verified:
        return local, set()
    # With these the result already names all refs and reflogs: missing_commits need not list them again.
    local.update(own_tips(repo, repo / ".git", salvage.tips(repo), local, keep=salvage.head(repo)))
    # A branch that has moved on still proves the older commits below its present tip. That tip is often in the shared
    # cache, not among what this task ever named. The advertisement is from now; the cache only supplies the ancestry.
    return local, salvage.here(repo, verified, sure=local)


def edges(scratch, heads, known):
    """The few known commits the range really ends at. They exclude the same commits as thousands of remote tips,
    while Git otherwise reads the whole tree of every one of those before it packs a single commit."""
    if len(known) <= 1:
        return list(known)
    out = salvage.run(scratch, "rev-list", "--boundary", "--stdin",
                      stdin="\n".join([*heads, *("^" + k for k in known)]) + "\n")
    return [line[1:] for line in out.splitlines() if line.startswith("-")]


def watch_space(limits, policy, directory):
    """Bound each temporary tree on its own volume, including the space already used by prior steps."""
    limits.watch(directory)
    # The sweep's initial free space is not an additional scratch allocation.
    # Keep the normal per-rescue cap, 10% share and an actual 512 MiB safety margin.
    limits.limit = min(limits.limit, max(0, limits.free - (512 << 20)))
    limits.fits(1)


def save(worker, policy, path, repo, slug, changes, secrets, slot):
    """Return the verified restart commit, or a checked incremental bundle for a retry."""
    from worker import cloud_cleanup, cloud_space, prep
    checkout = (repo / ".git").is_dir()
    local, known = inspect_history(policy, repo, slug)
    if known and not changes and not cloud_cleanup.missing_commits(repo, known, include_refs=False, local=local):
        return salvage.head(repo), None
    with salvage.budget() as limits, salvage.rescue_directory() as tmp:
        watch_space(limits, policy, Path(tmp))
        scratch = Path(tmp) / "rescue.git"
        if checkout:
            salvage.borrowed(repo, scratch)
            tip = salvage.head(repo)
            if not known:
                local.update(own_tips(repo, repo / ".git", salvage.tips(repo), local, keep=tip))
        else:
            salvage.run(scratch.parent, "init", "--bare", "--quiet", str(scratch))
            if not changes:
                return None, None
            tip = None
        if changes:
            tip = versions(repo, scratch, changes, secrets, tip)
        wanted = local | ({tip} if tip else set())
        heads = missing(scratch, wanted, known)
        if not heads:
            return tip, None
        url = (worker.repo_remote(slug, repo) if slug and not prep.is_local_path(slug)
               and hasattr(worker, "repo_remote") else None)
        if getattr(policy, "background_recovery", False):
            url = None  # build a verified retry bundle, leave publication to the worker
        reason = "no_remote"
        if url:
            try:
                publish(scratch, policy, path.name, slug, url, heads)
                return tip, None
            except (Keep, salvage.GitError, OSError) as exc:
                reason = getattr(exc, "code", "push_failed")
                # Only a verified readback can retire a partially published head.
                snapshot = policy.remote_heads.get(slug)
                if getattr(snapshot, "url", None) == url:
                    known = salvage.present(scratch, snapshot)
                    heads = missing(scratch, heads, known)
                    if not heads:
                        return tip, None
        known = edges(scratch, heads, known)
        scanned = False
        if reason != "protected":
            try:
                check_objects(scratch, heads, known)
                scanned = True
            except Keep as exc:
                if exc.code == "protected":
                    reason = exc.code
            except salvage.GitError:
                if not url:
                    raise
        file = slot(reason == "protected") / "code.bundle"
        # Bound the on-disk pack while Git is writing it. The handoff also checks actual
        # allocated blocks against what this particular task can release.
        watch_space(limits, policy, file.parent)
        bases = bundle(scratch, heads, known, file)
        limits.check()
        return None, dict(reason=reason, heads=heads, bases=bases, tip=tip, sha=cloud_space._sha256_file(file),
                          scanned=scanned)


def intact(packet, code):
    from worker import cloud_space
    file = packet / "code.bundle"
    if file.is_symlink() or not file.is_file() or cloud_space._sha256_file(file) != code["sha"]:
        raise Keep("unverifiable")
    return file


def unpack(tmp, file, code, url):
    """-> (neutral repository, heads). The history the bundle builds on comes from the remote, without contents."""
    scratch = Path(tmp) / "rescue.git"
    salvage.run(scratch.parent, "init", "--bare", "--quiet", str(scratch))
    for base in code["bases"]:
        if not re.fullmatch("[0-9a-f]{40}", base):
            raise Keep("unverifiable")
        salvage.run(scratch, "fetch", "--filter=blob:none", "--no-tags", "--no-write-fetch-head",
                    url, base, network="remote")
    salvage.run(scratch, "bundle", "verify", "--quiet", str(file))
    result = salvage.run(scratch, "bundle", "unbundle", str(file))
    heads = {s.split()[0] for s in result.splitlines()}
    if not heads or heads != set(code["heads"]):
        raise Keep("unverifiable")
    return scratch, heads


def inspect(worker, policy, packet, data):
    """Before the bundle leaves as a file: every object in it passed the credential check. Keep otherwise."""
    from worker import prep
    code = data["code"]
    if code["reason"] == "protected":
        raise Keep("protected")
    file = intact(packet, code)
    if code.get("scanned"):
        return
    slug = data.get("repo")
    url = worker.repo_remote(slug, None) if slug and not prep.is_local_path(slug) else None
    if code["bases"] and not url:
        raise Keep("no_remote")
    with salvage.budget() as limits, salvage.rescue_directory() as tmp:
        watch_space(limits, policy, Path(tmp))
        scratch, heads = unpack(tmp, file, code, url)
        known = set(code["bases"])
        check_objects(scratch, missing(scratch, heads, known), known)
    code["scanned"] = True


def retry(worker, policy, packet, data, slug):
    """Reconstitute an incremental retry in a neutral repository and recheck before sending."""
    from worker import prep
    code = data["code"]
    if (not slug or prep.is_local_path(slug) or data.get("repo") not in (None, slug)
            or code["reason"] == "protected"):
        raise Keep(code["reason"])
    file = intact(packet, code)
    url = worker.repo_remote(slug, None)
    if not url:
        raise Keep("no_remote")
    with salvage.budget() as limits, salvage.rescue_directory() as tmp:
        watch_space(limits, policy, Path(tmp))
        scratch, heads = unpack(tmp, file, code, url)
        publish(scratch, policy, Path(data["source"]).name, slug, url, heads, code["bases"])


# This allowlist applies only to uncommitted files. Rewriting a commit to
# filter its paths would change its identity and lose the original history.
TEXT_SUFFIXES = frozenset("""
    .c .h .cc .cpp .cxx .hh .hpp .hxx .m .mm .swift .cs .fs .fsx .vb .java .kt .kts .scala .groovy
    .go .rs .zig .d .py .pyi .pyw .rb .php .lua .r .jl .pl .pm .ex .exs .erl .hrl .hs .ml .mli .clj
    .tsx .ts .jsx .js .mjs .cjs .mts .cts .vue .svelte .astro .dart .html .htm .css .scss .sass .less
    .hbs .ejs .jinja .jinja2 .sh .bash .zsh .fish .ps1 .bat .cmd .awk .sql .graphql .proto .asm .s
    .glsl .vert .frag .wgsl .hlsl .gd .gds .tscn .tres .tf .tfvars .cmake .mk .gradle .bazel .bzl
    .conf .config .cfg .ini .toml .yaml .yml .json .jsonc .json5 .xml .plist .properties .lock .rc
    .service .socket .timer .desktop .rules .editorconfig .xcconfig .csproj .sln .mod .sum
""".split())
TEXT_NAMES = frozenset("""
    makefile gnumakefile dockerfile containerfile procfile gemfile rakefile justfile jenkinsfile
    cmakelists.txt requirements.txt pipfile podfile .gitignore .gitattributes .gitmodules .dockerignore
    .editorconfig .prettierrc .eslintrc .babelrc .npmignore .python-version .nvmrc .tool-versions
    .clang-format .clang-tidy .yarnrc build workspace
""".split())
PROCESS_DIRS = frozenset("""
    frames render renders intermediate
    temp tmp logs cache caches .tmp .logs .pytest_cache .coverage .gradle .build .output .venv
    packages-cache deps dependencies site-packages bower_components
""".split())
# A single uncommitted file is bounded independently of the size of the checkout.
TEXT_LIMIT = 8 << 20


def disposable_dir(rel):
    from worker import evict
    return any(part.lower() in PROCESS_DIRS or part.lower() in evict.BUILT for part in rel.parts)


def source_path(rel):
    name = rel.name.lower()
    from worker import artifacts
    return (not disposable_dir(rel.parent) and not artifacts.process(rel)
            and not name.endswith((".min.js", ".min.css", ".bundle.js", ".generated.js", ".generated.ts"))
            and (name in TEXT_NAMES or name.startswith("dockerfile.") or
                 name.startswith("requirements-") and name.endswith(".txt") or rel.suffix.lower() in TEXT_SUFFIXES))


def text_content(data):
    if b"\0" in data or any(b in data for b in (b"\x01", b"\x02", b"\x03", b"\x04")):
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def working_text(file):
    if file.is_symlink() or not file.is_file() or file.stat().st_size > TEXT_LIMIT or file.resolve() != file:
        return False
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        data = stream.read(TEXT_LIMIT + 1)
    return len(data) <= TEXT_LIMIT and text_content(data)


def index_text(repo, name, oid, quarantine):
    """Check the index independently: a staged version need not match the file on disk."""
    from worker import cloud_space, git_safe, task_preserve
    if git_safe.PREVIEW.get() and cloud_space._sensitive(name, repo / name):
        quarantine()
        return False
    # A sentinel keeps run()'s trailing newline trim away from the blob itself.
    length = int(salvage.run(repo, "cat-file", "-s", oid))
    if length > TEXT_LIMIT:
        return False
    binary = os.fsencode(salvage.run(repo, "cat-file", "--batch", stdin=oid + "\nmissing-sentinel\n"))
    header, _, rest = binary.partition(b"\n")
    if header != f"{oid} blob {length}".encode() or len(rest) < length:
        raise Keep("unverifiable")
    data = rest[:length]
    if not (cloud_space._sensitive(name, repo / name) or PRIVATE.search(data)
            or any(s.encode() in data for s in own_secrets() if s)):
        return text_content(data)
    file = repo / name
    if (file.resolve() == file and file.is_file() and file.stat().st_size == length
            and file.read_bytes() == data):
        return False  # already scheduled to move with the worktree credentials
    slot = quarantine()
    if slot is None:  # inventory-only caller
        return False
    target = task_preserve.private(slot, "index", "repo", *Path(name).parts[:-1]) / Path(name).name
    with target.open("xb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    return False


def changes(repo, secrets, quarantine, *, status=None):
    """Save only source/config text in both the staged and the working versions."""
    from worker import cloud_space
    if status is None:
        rows = salvage.run(repo, "status", "--porcelain=v1", "-z", "--no-renames",
                           "--untracked-files=all", "--ignore-submodules=none")
        status = {entry[3:]: entry[:2] for entry in rows.split("\0") if entry}
        for name in salvage.hidden(repo):
            status.setdefault(name, " M")
    # Neither a sparse/stripped checkout nor a mass deletion needs a synthetic commit.
    # Keep staged edits followed by a deletion (MD/AD), and the deletion side of mixed edits.
    if not status or all(flags in (" D", "D ") for flags in status.values()):
        return {}
    candidates = {}
    for name, flags in status.items():
        rel = Path(name)
        if rel.is_absolute() or ".." in rel.parts:
            raise Keep("unsafe_path")
        if source_path(rel) or flags[0] not in " ?!" and cloud_space._sensitive(name, repo / name):
            candidates[name] = flags
    index = {}
    if any(x not in " ?!" for x, y in candidates.values()):
        for record in salvage.run(repo, "ls-files", "--stage", "-z").split("\0"):
            if record:
                meta, name = record.split("\t", 1)
                if name not in candidates:
                    continue
                mode, oid, stage = meta.split()
                if stage != "0" or mode == "160000":
                    raise Keep("unsafe_repo", "Git 索引含未解决的合并冲突" if stage != "0" else "索引含子模块提交")
                index[name] = mode, oid
    result = {}
    for name, (x, y) in candidates.items():
        file = repo / name
        staged = None if x in " ?!" else "-" if x == "D" else index[name]
        if isinstance(staged, tuple) and (staged[0] not in ("100644", "100755")
                                          or not index_text(repo, name, staged[1], quarantine)):
            staged = None
        if not source_path(Path(name)):
            continue
        work = None
        if y != " " and file not in secrets:
            if not os.path.lexists(file):
                work = "-"
            elif working_text(file):
                work = True
        if work is not None or staged is not None:
            result[name] = staged, work
    if not any(isinstance(index, tuple) or work is True for index, work in result.values()):
        return {}
    return result
