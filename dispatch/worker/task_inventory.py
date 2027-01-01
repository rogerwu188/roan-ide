"""One physical walk of a task. Git does not enumerate ignored files for us."""
import hashlib
import os
import re
import stat
import struct
import subprocess
from contextlib import contextmanager
from pathlib import Path

from worker import clean_policy, dedicated_guard, git_safe, pace, salvage
from worker.clean_policy import Keep


# Use a fixed-width sequence so filenames, sizes and times cannot run into one another.
_STAMP = struct.Struct("=QQQQqqQ")
_PARENT = struct.Struct("=QQQ")


@contextmanager
def entries_at(parent, preview):
    # Resolve deep parent paths only once. Relative stats cannot be redirected by renaming the parent.
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.scandir(fd) as it:
            yield fd, it if preview else sorted(it, key=lambda entry: entry.name)
    finally:
        os.close(fd)


class Inventory:
    """Only keep the names needed for classification, never file contents or Git objects."""
    def __init__(self, path, *, moving=None, collect=True, preview=False):
        with pace.step("inventory"):
            self._read(path, moving, collect, preview)

    def _read(self, path, moving, collect, preview):
        self.total = self.checkout = 0
        self.newest_file_ns = 0
        self.files, self.repo_files, self.other = set(), set(), []
        self.problem = None
        self.has_git = False
        self.skipped = set()
        self.digest = self.remaining = None
        base = path.lstat()
        if not stat.S_ISDIR(base.st_mode) or path.is_mount():
            raise Keep("unsafe_path")
        boundaries = dedicated_guard.mounts()
        if any(p.is_relative_to(path) for p in boundaries):
            raise Keep("unsafe_path")
        full = hashlib.sha256()
        after = hashlib.sha256()
        if moving is not None:
            moved = {f.relative_to(path).as_posix() for f in moving}
            parents = {os.path.dirname(name) for name in moved}

        def record(name, st):
            key = os.fsencode(name) + b"\0"
            line = key + _STAMP.pack(st.st_dev, st.st_ino, st.st_mode, st.st_size,
                                     st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)
            full.update(line)
            if moving is not None and name not in moved:
                after.update(key + _PARENT.pack(st.st_dev, st.st_ino, st.st_mode) if name in parents else line)

        if not preview:
            record("", base)
        pending = [(str(path), "", False)]
        while pending:
            parent, prefix, metadata = pending.pop()
            checkout = prefix.startswith("repo/")
            names = set()
            count = 0
            with entries_at(parent, preview) as (fd, entries):
                for count, entry in enumerate(entries, 1):
                    info = entry.stat(follow_symlinks=False)
                    if info.st_dev != base.st_dev:
                        raise Keep("unsafe_path")
                    if not preview:
                        record(prefix + entry.name, info)
                    name = entry.name
                    mode = info.st_mode
                    if not stat.S_ISDIR(mode):
                        # Includes ignored files, links themselves and all Git metadata.
                        self.newest_file_ns = max(self.newest_file_ns, info.st_mtime_ns)
                    if stat.S_ISLNK(mode):
                        if metadata:
                            self.problem = "Git 元数据含符号链接"
                        elif name == ".git":
                            # A second copy sharing exactly the main .git has no independent refs.
                            # Never follow the link or use its index to vouch for the copy's files.
                            link = Path(parent) / os.readlink(name, dir_fd=fd)
                            if (checkout or Path(parent) == path or Path(os.path.normpath(link)) != path / "repo/.git"
                                    or not (path / "repo/.git").is_dir() or (path / "repo/.git").is_symlink()):
                                self.problem = "工作树的 .git 链接未指向本任务主仓库"
                        continue
                    if not metadata and name in ("HEAD", "objects", "refs"):
                        names.add(name)
                    if name == ".git":
                        self.has_git = True
                    if name == ".git" and not metadata and prefix != "repo/" and (
                            stat.S_ISDIR(mode) or info.st_size):
                        self.other.append(Path(parent))
                    if stat.S_ISDIR(mode):
                        pending.append((os.path.join(parent, name), prefix + name + "/", metadata or name == ".git"))
                    elif stat.S_ISREG(mode):
                        if info.st_nlink == 1:
                            self.total += info.st_blocks * 512
                            if checkout:
                                self.checkout += info.st_blocks * 512
                        if collect and not metadata and name != ".git":
                            if checkout:
                                self.repo_files.add(prefix[5:] + name)
                            else:
                                self.files.add(prefix + name)
                                if name == "pyvenv.cfg" and prefix.startswith("outputs/") and prefix != "outputs/":
                                    self.skipped.add(Path(parent))
            pace.tick(count + 1)
            if len(names) == 3:
                self.other.append(Path(parent))
        if not preview:
            self.digest = full.hexdigest()
            if moving is not None:
                self.remaining = after.hexdigest()


def unsafe(reason):
    raise Keep("unsafe_repo", reason)


class NeedsRescue(Keep):
    def __init__(self, detail):
        super().__init__("unsafe_repo", detail)


def check_repo(repo, *, retiring=True):
    """Only empty administrative remnants can be ignored without an independent proof.
    retiring: hooks and aliases count as well. Every command here runs with them switched off, so a task that
    is not up for the isolated save is not kept for them."""
    dot = repo / ".git"
    if dot.is_symlink() or not dot.is_dir():
        unsafe("主仓库 .git 是链接或外部工作树指针")
    for part, reason in (("commondir", "共用外部 Git 目录"), ("info/grafts", "存在历史嫁接记录"),
                         ("index.lock", "索引仍有写锁"), ("modules", "子模块含独立对象库"),
                         ("refs/replace", "存在替换引用")):
        item = dot / part
        if os.path.lexists(item):
            if part in ("modules", "refs/replace") and item.is_dir() and not any(item.iterdir()):
                continue
            unsafe(reason)
    packed = dot / "packed-refs"
    if packed.is_file():
        with packed.open("rb") as refs:
            if any(b" refs/replace/" in line for line in refs):
                unsafe("存在已打包的替换引用")
    try:
        key = git_safe.unsafe_config_key(repo, retiring=retiring, strict=True)
    except (OSError, subprocess.SubprocessError):
        if not retiring:      # says nothing about the repository: asked again next time, never remembered
            raise Keep("unverifiable", "磁盘繁忙，没读到仓库配置，下轮重新读取") from None
        key = "config"
    if key:
        raise NeedsRescue("仓库配置含自定义命令，需要隔离保存后清理")


def tracked(repo, files):
    """Subtract unchanged tracked paths in memory. No per-path stat for absent sparse entries."""
    rows = salvage.run(repo, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=no")
    status = {row[3:]: row[:2] for row in rows.split("\0") if row}
    if any(flags in ("DD", "AU", "UD", "UA", "DU", "AA", "UU") for flags in status.values()):
        unsafe("Git 索引含未解决的合并冲突，需先核对各版本")
    # A path removed from the index can already have a new, untracked version at the
    # same name. status -uno reports only the deletion, but that new file must survive.
    for name, flags in status.items():
        if flags == "D " and name in files:
            status[name] = "DM"
    sparse = salvage.is_sparse(repo)
    for row in salvage.run(repo, "ls-files", "-v", "-z").split("\0"):
        if not row:
            continue
        name = row[2:]
        if row[0].islower() or row[0] == "S" and (not sparse or name in files):
            status.setdefault(name, " M")
        if name not in status:
            files.discard(name)
    return status


def linked_checkouts(path, tree):
    """Only detached, reciprocal worktrees inside this task. Never prune another checkout."""
    repo = path / "repo"
    base = repo / ".git/worktrees"
    linked = set()
    if not base.exists():
        return linked
    if not base.is_dir():
        unsafe("工作树登记目录损坏")
    for admin in base.iterdir():
        if not admin.is_dir() or any(clean_policy.git_lock((p.name,)) or p.name == "locked" for p in admin.iterdir()):
            unsafe("工作树登记损坏或仍被锁定")

        def field(name):
            file = admin / name
            if not file.is_file() or file.stat().st_size > 4096:
                unsafe("工作树登记不完整")
            return os.fsdecode(file.read_bytes()).rstrip("\n")

        dot = Path(field("gitdir"))
        if not dot.is_relative_to(path) or ".." in dot.parts or dot.name != ".git" or dot.is_relative_to(repo):
            unsafe("另有任务目录外的工作树依赖本仓库")
        if dot.resolve() != dot or field("commondir") != "../..":
            unsafe("工作树共用目录或路径异常")
        head = field("HEAD")
        if not re.fullmatch("[0-9a-f]{40}", head):
            unsafe("附属工作树未处于独立提交，需核对分支")
        # A detached HEAD may be borrowed, and thus absent from the local object list.
        if head not in salvage.tips(repo):
            unsafe("附属工作树提交不在本仓库救援范围内")
        if (admin / "index").exists() and salvage.run(
                repo, "diff-index", "--cached", "--name-only", "-z", head, "--",
                env={"GIT_INDEX_FILE": str(admin / "index")}):
            unsafe("附属工作树含未提交的暂存改动")
        if not os.path.lexists(dot):
            if dot.parent.exists():
                unsafe("附属工作树仍在但缺少反向登记")
            continue
        if (not dot.is_file() or dot.stat().st_size > 4096
                or os.fsdecode(dot.read_bytes()).rstrip("\n") != "gitdir: " + str(admin)
                or salvage.has_unsafe_config(dot.parent)):
            unsafe("附属工作树反向登记或配置异常")
        prefix = str(dot.parent.relative_to(path)) + "/"
        files = {n[len(prefix):] for n in tree.files if n.startswith(prefix)}
        if (admin / "index").exists():
            original = files.copy()
            if tracked(dot.parent, files):
                unsafe("附属工作树含未提交改动，需先救援")
            tree.files.difference_update(prefix + name for name in original - files)
        elif files:
            unsafe("附属工作树缺少索引且仍有文件")
        linked.add(dot.parent)
    return linked
