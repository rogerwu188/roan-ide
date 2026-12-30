"""Worker upgrades. Git installs follow the server commit, package installs follow its SHA-256.

apply and git_apply update an idle installation in place. stage builds and checks a separate
runtime for a busy worker. The stable ar.py service selects it only after a successful handshake.
An unchanged Git runtime needs no restart, even while busy.

an earlier change (2026-12-23): only that one commit is fetched (depth 1, no tags, no other branch), and refs/ar-runtime/current
holds it, so Git's own housekeeping can drop the ones before. repo_lock: an upgrade and worker/repo_slim.py exclude
each other.
"""
import contextlib
import fcntl
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Optional

from worker import trial

INSTALL_DIR = Path(__file__).resolve().parent.parent
PARTS = ("ar.py", "worker", "adapters", "common", "deploy/install-worker.sh", "deploy/requirements-worker.txt")


def installed(install_dir: Path = INSTALL_DIR) -> Optional[dict]:
    """{'build', 'sha256'} from .package, or None (a git checkout or a hand-made copy)."""
    try:
        build, sha = (install_dir / ".package").read_text().split()[:2]
        return {"build": build, "sha256": sha}
    except (OSError, ValueError):
        return None


# What people call the installed code: 0.5.N, the server's release number for this package / commit. Display only.
VERSION_RE = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")


def _version_file(install_dir: Path) -> Optional[Path]:
    if (install_dir / ".git").exists():
        mark = _mark(install_dir)                            # beside the mark: never a file in the work tree
        return mark.with_name("ar-release-version") if mark else None
    return install_dir / ".release-version"


def read_version(code: Optional[str], install_dir: Path = INSTALL_DIR) -> Optional[str]:
    """The version noted for exactly this code (package sha256 or commit); a note about other code is ignored."""
    try:
        noted, version = _version_file(install_dir).read_text().split()
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None
    return version if code and noted == code and VERSION_RE.fullmatch(version) else None


def write_version(code: str, version: str, install_dir: Path = INSTALL_DIR) -> None:
    try:
        _version_file(install_dir).write_text(f"{code} {version}\n")
    except (OSError, AttributeError, subprocess.SubprocessError):
        pass                                                 # the server tells it again after the next start


def wanted(server_pkg: Optional[dict], enabled: bool, install_dir: Path = INSTALL_DIR) -> Optional[dict]:
    """The server's package if this worker should upgrade to it, else None."""
    if not enabled or not isinstance(server_pkg, dict) or not server_pkg.get("sha256"):
        return None
    if (install_dir / ".git").exists():
        return None
    mine = installed(install_dir)
    if mine and mine["sha256"] == server_pkg["sha256"]:
        return None
    return server_pkg


MIN_NEED = 200 << 20


def need_bytes(pkg: Optional[dict]) -> Optional[int]:
    """Free bytes installing this package takes: download + unpacked, at least 3 times the download and 200 MiB.
    None when the server did not say how big it is."""
    def size(key):
        n = pkg.get(key) if isinstance(pkg, dict) else None
        return n if type(n) is int and n > 0 else 0
    packed = size("size")
    return max(3 * packed, packed + size("unpacked_size"), MIN_NEED) if packed else None


def apply(data: bytes, pkg: dict, install_dir: Path = INSTALL_DIR, python: str = sys.executable,
          pip: bool = True) -> list[str]:
    """Check, unpack beside the install dir, swap the code parts in. Returns the parts replaced.
    Nothing is changed unless the sha256 matches and every entry is a plain file inside PARTS."""
    got = hashlib.sha256(data).hexdigest()
    if got != pkg["sha256"]:
        raise ValueError(f"sha256 mismatch: got {got}, want {pkg['sha256']}")
    if (install_dir / ".git").exists():
        raise ValueError("install dir is a git checkout; not upgrading it from a package")
    stage = install_dir / f".upgrade-{pkg['sha256'][:12]}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar.getmembers():
                p = Path(m.name)
                if not m.isfile() or p.is_absolute() or ".." in p.parts or \
                        not any(m.name == part or m.name.startswith(part + "/") for part in PARTS):
                    raise ValueError(f"unexpected entry in package: {m.name!r}")
            tar.extractall(stage, filter="data") if hasattr(tarfile, "data_filter") else tar.extractall(stage)
        for part in PARTS:
            if not (stage / part).exists():
                raise ValueError(f"package is missing {part}")
        old_req = (install_dir / "deploy/requirements-worker.txt").read_bytes() \
            if (install_dir / "deploy/requirements-worker.txt").exists() else b""
        trash = install_dir / f".old-{int(time.time())}"
        for part in PARTS:  # move old aside, new in: each part is one rename
            dst = install_dir / part
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                (trash / part).parent.mkdir(parents=True, exist_ok=True)
                dst.rename(trash / part)
            (stage / part).rename(dst)
        (install_dir / ".package").write_text(f"{pkg['build']} {pkg['sha256']}\n")
        shutil.rmtree(trash, ignore_errors=True)
        if pip and (install_dir / "deploy/requirements-worker.txt").read_bytes() != old_req:
            subprocess.run([python, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                            str(install_dir / "deploy/requirements-worker.txt")], check=True, timeout=600)
        return list(PARTS)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


# ---------------------------------------------------------------- git checkouts

GIT_CODE = ("ar.py", "worker", "adapters", "common")
GIT_RUNTIME = GIT_CODE + ("deploy/requirements-worker.txt",)
GIT_PARTS = GIT_CODE + ("deploy",)
MARK = "ar-code-sha"                                       # inside the git dir: the commit these paths are at
CURRENT_REF = "refs/ar-runtime/current"                    # the same commit as a ref: gc keeps it, and only it
LOCK = "ar-upgrade.lock"                                   # inside the git dir: held by an upgrade or by repo_slim
LOCK_WAIT_S = 600
GC_LIMIT = 1 << 30                                         # packs larger than this: no automatic gc after a fetch
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class Blocked(Exception):
    """The upgrade was not started because it would overwrite something of the machine's own."""


class NotStartable(Exception):
    """The new version, or the packages it needs, cannot be loaded on this machine."""


class RepoBusy(RuntimeError):
    """An upgrade or the slimming of this repository is under way."""


def _git(install_dir: Path, *args: str, timeout: float = 60, offline: bool = False) -> tuple[int, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if offline:   # a slimmed repository can be a partial clone: looking for an object must not fetch it
        env.update(GIT_ALLOW_PROTOCOL="none", GIT_NO_LAZY_FETCH="1")
    p = subprocess.run(["git", "-C", str(install_dir), *args], capture_output=True, text=True, timeout=timeout,
                       env=env)
    return p.returncode, (p.stdout + p.stderr).strip()


def _has(install_dir: Path, sha: str) -> bool:
    return _git(install_dir, "cat-file", "-e", sha + "^{commit}", offline=True)[0] == 0


@contextlib.contextmanager
def repo_lock(install_dir: Path, wait: float = LOCK_WAIT_S):
    """One at a time, across threads and processes; the system drops it when its holder dies."""
    rc, common = _git(install_dir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc or not common:
        raise ValueError("no shared git directory")
    with open(Path(common) / LOCK, "a") as handle:
        until = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise RepoBusy("the repository is being upgraded or slimmed") from None
                time.sleep(0.2)
        yield


def _shared(install_dir: Path) -> bool:
    """Other work trees live on this repository."""
    if (install_dir / ".git").is_file():
        return True
    for link in (install_dir / ".git/worktrees").glob("*/gitdir"):
        try:
            if os.path.lexists(link.read_text().strip()):
                return True
        except OSError:
            continue
    return False


def _fetch(install_dir: Path, remote: str, sha: str) -> tuple[int, str]:
    """Exactly this commit: depth 1, no tags, no other branch. A repository other work trees use as well (示例工位: the
    release watcher) gets the commits since the ones it has instead: a cut there would take their history away."""
    try:
        large = sum(p.stat().st_size for p in (install_dir / ".git/objects/pack").glob("*.pack")) > GC_LIMIT
    except OSError:
        large = False
    config = ["-c", "gc.auto=0", "-c", "maintenance.auto=false"] if large else []   # a gc writes it all once more
    depth = [] if _shared(install_dir) else ["--depth=1"]
    partial = _git(install_dir, "config", f"remote.{remote}.promisor")[0] == 0
    return _git(install_dir, *config, "fetch", "-q", "--no-tags", "--no-recurse-submodules", *depth,
                *(["--no-filter"] if partial else []), remote, sha, timeout=300)


def _mark(install_dir: Path) -> Optional[Path]:
    rc, out = _git(install_dir, "rev-parse", "--absolute-git-dir")
    return Path(out) / MARK if rc == 0 and out else None


def _index_is(install_dir: Path, commit: str) -> bool:
    """The index holds exactly `commit`'s version of the code paths."""
    return _git(install_dir, "diff", "--cached", "--quiet", commit, "--", *GIT_PARTS)[0] == 0


def git_state(install_dir: Path = INSTALL_DIR) -> Optional[dict]:
    """{'sha', 'dirty'}; None when this is not a git checkout.
    dirty: unstaged changes in the code paths (work tree against the index). `git checkout <commit> -- paths`
    moves the index too, so a checkout upgraded that way, by this module or by hand, is not dirty (STD-12b).
    sha: the commit whose version of the code paths the index holds: the one the mark names if it still
    matches, else HEAD if that matches, else None (a version this checkout cannot name: paths checked out by
    hand from some commit; it still follows the server)."""
    if not (install_dir / ".git").exists():
        return None
    try:
        rc, head = _git(install_dir, "rev-parse", "HEAD")
        if rc != 0 or not SHA_RE.match(head):
            return None
        dirty = _git(install_dir, "diff", "--quiet", "--", *GIT_PARTS)[0] != 0
        sha, mark = None, _mark(install_dir)
        if mark and mark.exists():
            noted = mark.read_text().strip()
            if SHA_RE.match(noted) and _has(install_dir, noted) and _index_is(install_dir, noted):
                sha = noted
        if not sha and _index_is(install_dir, head):
            sha = head
        return {"sha": sha, "dirty": dirty}
    except (OSError, subprocess.SubprocessError):
        return None


def git_wanted(server_sha, enabled: bool, state: Optional[dict]) -> Optional[str]:
    """The server's commit if this checkout should move to it, else None."""
    if not enabled or not state or not isinstance(server_sha, str) or not SHA_RE.match(server_sha):
        return None
    return None if state["sha"] == server_sha else server_sha


def git_needs_restart(sha: str, install_dir: Path = INSTALL_DIR, remote: str = "origin") -> bool:
    """Fetch and compare without changing the running checkout or the index."""
    if not SHA_RE.match(sha):
        raise ValueError("not a commit id")
    with repo_lock(install_dir):
        return _needs_restart(sha, install_dir, remote)


def _needs_restart(sha: str, install_dir: Path, remote: str) -> bool:
    state = git_state(install_dir)
    if not state:
        raise ValueError("not a git checkout")
    if state["dirty"]:
        raise Blocked("local changes (not staged) in " + " ".join(GIT_PARTS))
    if not _has(install_dir, sha):
        rc, out = _fetch(install_dir, remote, sha)
        if rc != 0 or not _has(install_dir, sha):
            raise RuntimeError(f"git fetch {remote} {sha[:7]} failed: {out[-200:]}")
    rc, _ = _git(install_dir, "diff", "--quiet", sha, "--", *GIT_RUNTIME)
    if rc not in (0, 1):
        raise RuntimeError("cannot compare worker runtime")
    return rc == 1


def git_apply(sha: str, install_dir: Path = INSTALL_DIR, python: str = sys.executable, pip: bool = True,
              remote: str = "origin", allow_restart: bool = True) -> bool:
    """Move the code paths of this checkout to `sha`. True: files changed (the worker must restart); False:
    they were the same already (only the mark is written: e.g. the paths had been checked out to this very
    commit by hand). Blocked: unstaged local changes, nothing touched."""
    if not SHA_RE.match(sha):
        raise ValueError("not a commit id")
    with repo_lock(install_dir):
        return _apply(sha, install_dir, python, pip, remote, allow_restart)


def _apply(sha: str, install_dir: Path, python: str, pip: bool, remote: str, allow_restart: bool) -> bool:
    changed = _needs_restart(sha, install_dir, remote)
    if changed and not allow_restart:
        raise Blocked("worker runtime changed during upgrade preflight")
    req = install_dir / "deploy/requirements-worker.txt"
    old_req = req.read_bytes() if req.exists() else b""
    parts = [p for p in GIT_PARTS if _git(install_dir, "cat-file", "-e", f"{sha}:{p}")[0] == 0]
    missing = [p for p in GIT_CODE if p not in parts]
    if missing:
        raise RuntimeError(f"commit {sha[:7]} has no {' '.join(missing)}")
    rc, out = _git(install_dir, "checkout", "-q", sha, "--", *parts, timeout=300)
    if rc != 0:
        raise RuntimeError(f"git checkout {sha[:7]} failed: {out[-200:]}")
    # files of these paths that the new commit no longer has: gone here too (else they would count as
    # local changes next time, and stale modules would stay importable)
    rc, gone = _git(install_dir, "diff", "--name-only", "--diff-filter=A", sha, "--", *GIT_PARTS)
    for name in [g for g in gone.splitlines() if g.strip()] if rc == 0 else []:
        _git(install_dir, "rm", "-q", "-f", "--", name)
    mark = _mark(install_dir)
    if mark:
        mark.write_text(sha + "\n")
    _git(install_dir, "update-ref", CURRENT_REF, sha)
    if pip and req.exists() and req.read_bytes() != old_req:
        subprocess.run([python, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", str(req)],
                       check=True, timeout=600)
    return changed


# The service always enters through the original ar.py. Only the selected runtime
# changes. These names are generated locally, never taken from release metadata.
RUNTIME_DIR = ".ar-runtimes"
RUNTIME_NAME = re.compile(r"r-[0-9a-f]{32}")


def runtime_path(base: Path, name: str) -> Path:
    if not name:
        return base
    if not RUNTIME_NAME.fullmatch(name):
        raise ValueError("invalid runtime name")
    path = base / RUNTIME_DIR / name
    if path.resolve() != path:
        raise ValueError("linked runtime directory")
    return path


def selected(base: Path) -> str:
    try:
        name = (base / RUNTIME_DIR / "current").read_text().strip()
    except FileNotFoundError:
        return ""
    runtime_path(base, name)
    return name


def select(base: Path, name: str) -> None:
    """Crash-safe restart target. An empty selection denotes the original installation."""
    runtime_path(base, name)
    root = base / RUNTIME_DIR
    tmp = root / f".current-{os.getpid()}"
    with tmp.open("w") as f:
        f.write(name + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, root / "current")


def interpreter(path: Path, default: str = sys.executable) -> str:
    python = path / ".venv/bin/python"
    return str(python) if python.is_file() else default


def discard(base: Path, name: str) -> None:
    """Only disposable runtimes, never the entry installation, current runtime or task directories."""
    if not name or name == selected(base):
        return
    path = runtime_path(base, name)
    if (path / ".git").is_file():
        with repo_lock(base):
            rc, _ = _git(base, "worktree", "remove", "--force", str(path))
            if rc:
                raise RuntimeError("cannot retire git runtime")
    else:
        shutil.rmtree(path, ignore_errors=True)


def try_out(base: Path, target: str, pkg: Optional[dict] = None, data: Optional[bytes] = None,
            source: Path = INSTALL_DIR, python: str = sys.executable) -> None:
    """Before an upgrade in place: build the new version apart, with its packages, and load it with this machine's
    interpreter. Raises if that fails; the installation has not been touched."""
    discard(base, stage(base, target, None, pkg, data, source, python))


def try_launcher(base: Path, python: str = sys.executable, source: Path = INSTALL_DIR) -> None:
    """Before replace(source=...): the entry installation's interpreter gets the packages of the code that runs here,
    and loads it. Only the launcher uses that interpreter when the packages differ."""
    req = "deploy/requirements-worker.txt"
    try:
        if (source / req).read_bytes() != (base / req).read_bytes():
            subprocess.run([python, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                            str(source / req)], check=True, timeout=600, capture_output=True)
        loads(source, python)
    except subprocess.SubprocessError as e:
        raise NotStartable(_reason(e)) from e


def _copy(source: Path, base: Path) -> None:
    """The code parts of one package installation into another. Each part is one rename."""
    fresh, trash = base / f".upgrade-{os.getpid()}", base / f".old-{os.getpid()}"
    try:
        for path in (fresh, trash):
            shutil.rmtree(path, ignore_errors=True)
        for part in PARTS:
            (fresh / part).parent.mkdir(parents=True, exist_ok=True)
            if (source / part).is_dir():
                shutil.copytree(source / part, fresh / part, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source / part, fresh / part)
        for part in PARTS:
            (base / part).parent.mkdir(parents=True, exist_ok=True)
            if (base / part).exists():
                (trash / part).parent.mkdir(parents=True, exist_ok=True)
                (base / part).rename(trash / part)
            (fresh / part).rename(base / part)
        shutil.copy2(source / ".package", base / ".package")
    finally:
        for path in (fresh, trash):
            shutil.rmtree(path, ignore_errors=True)


def replace(base: Path, target: str, pkg: Optional[dict] = None, data: Optional[bytes] = None,
            python: str = sys.executable, version: Optional[str] = None, source: Optional[Path] = None) -> None:
    """source: a runtime that already is `target` (else pkg and data, or the commit alone).
    The entry installation itself becomes `target` and is selected, so that the launcher is renewed as well. On
    trial (worker/trial.py) until the first heartbeat. Any failure here leaves the previous version in place."""
    commit = None if pkg else (git_state(base) or {}).get("sha")
    if not pkg and not commit and not source:
        raise ValueError("not a git checkout")
    trial.begin(base, target, selected(base), PARTS, commit, version, commit and read_version(commit, base))
    try:
        if pkg:
            apply(data, pkg, base, python)
        elif commit:
            git_apply(target, base, python, pip=not source)
        else:
            _copy(source, base)
        if version:
            write_version(target, version, base)
        if selected(base):
            select(base, "")
    except Blocked:
        trial.cancel(base)      # nothing was touched
        raise
    except BaseException:
        trial.restore(base, refuse=False)
        raise


LOADS = """
import importlib, pkgutil
import ar, adapters, worker.supervisor, worker.trial
from worker.main import Worker
from worker.handover import Control
for m in pkgutil.iter_modules(adapters.__path__):
    importlib.import_module("adapters." + m.name)
"""


def loads(path: Path, python: str) -> None:
    subprocess.run([python, "-c", LOADS], cwd=path, check=True, timeout=45, capture_output=True, text=True)


def _reason(e: subprocess.SubprocessError) -> str:
    """The last line of what the command said (ModuleNotFoundError: ...), for this machine's log only."""
    said = e.stderr or b""
    said = said.decode("utf-8", "replace") if isinstance(said, bytes) else said
    return (said.strip().splitlines() or [type(e).__name__])[-1][:200]


def _stage_git(path: Path, sha: str, source: Path) -> None:
    """Independent HEAD, index and files. Reuse fetched objects, materialize only runtime paths."""
    with repo_lock(source):
        _needs_restart(sha, source, "origin")  # check again under the same lock as worktree creation
        for args in (("worktree", "add", "--detach", "--no-checkout", str(path), sha),
                     ("-C", str(path), "read-tree", sha),
                     ("-C", str(path), "checkout", "-q", sha, "--", *GIT_PARTS)):
            rc, _ = _git(source, *args, timeout=300)
            if rc:
                raise RuntimeError("cannot stage worker checkout")
        if git_state(path) != {"sha": sha, "dirty": False}:
            raise RuntimeError("staged worker has unexpected code")


def stage(base: Path, target: str, version: Optional[str], pkg: Optional[dict] = None,
          data: Optional[bytes] = None, source: Path = INSTALL_DIR, default_python: str = sys.executable) -> str:
    """Build and import-test an isolated candidate without modifying the live checkout or venv."""
    name = "r-" + os.urandom(16).hex()
    path = runtime_path(base, name)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        if pkg is None:
            if not SHA_RE.fullmatch(target):
                raise ValueError("invalid commit")
            _stage_git(path, target, source)
        else:
            if target != pkg["sha256"] or (source / ".git").exists():
                raise ValueError("wrong worker package")
            apply(data, pkg, path, pip=False)
        if version:
            write_version(target, version, path)
        req = "deploy/requirements-worker.txt"
        try:
            # Never mutate an environment used by the draining worker. Compare with
            # the stable launcher, since an intermediate generation can be retired.
            if (path / req).read_bytes() != (base / req).read_bytes():
                subprocess.run([sys.executable, "-m", "venv", str(path / ".venv")], check=True, timeout=120)
                subprocess.run([interpreter(path), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                                "-r", str(path / req)], check=True, timeout=600)
            loads(path, interpreter(path, default_python))
        except subprocess.SubprocessError as e:
            raise NotStartable(_reason(e)) from e
        return name
    except BaseException:
        with contextlib.suppress(Exception):
            discard(base, name)
        raise
