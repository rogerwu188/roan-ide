"""reuse the repository's test environment, or prepare it on first use.

The agent must not change the shared test environment. The worker reads the repository's own dependency
files and keeps an environment for them on the machine:

    <work root>/.envs/<repository>-<hash of the dependency files>/     a virtual environment

- which files: requirements*.txt and pyproject.toml in the repository's top directory and in each directory one
  level below it (hidden directories and node_modules are skipped). From a pyproject.toml: the project's
  dependencies and its test / dev extras and dependency groups; the project itself is not installed (the task's
  checkout is used as it is). pytest is always there.
- shared, not rebuilt: the environment is named by the content of those files, so every task of that repository
  on this machine (any worker that uses this work root) uses the same one until the files change; a new one is
  built then, and only the newest few are kept.
- which Python: the worker's own, unless the repository asks for a newer one: a pyproject.toml's
  requires-python >= 3.x, or a `.python-version` file (3.x) in its top directory, read as "at least 3.x". Then a
  python3.x or newer found on the machine (on the PATH or one uv installed for the worker), or one uv fetches.
  The venv + pip fallback uses a local Python >= 3.11 that also meets the repository minimum.
- a failed install says which file, which package and which constraint (uv's "cause", pip's "Requires-Python").
- the agent gets it on its PATH (`python`, `python3`, `pytest`), nothing else changes.
A failure to build it does not stop the task: the agent is told what is missing.

an earlier change-BOUNDARY: preparing the environment never runs anything that came from the task. The worker is not
sandboxed and the packages a repository names are not its own code to trust, so:
- the environment's interpreter is never started by the worker: not to install (the installer runs under the
  machine's own Python or uv and puts the packages into the environment's site-packages with --target), not to
  look (what is installed, pytest included, is read from the *.dist-info/METADATA files), not when a kept
  environment is used again. The first process that starts it is the agent's, inside the task's sandbox;
- wheels only, for every install: no source build, so no setup script or build
  backend of a package runs here. A package that has no wheel is named as not installed;
- a requirements*.txt is read by the worker and only `name [extras] [versions] [; marker] [--hash=sha256:..]`
  lines reach the installer, in a file the worker writes; -r / -c lead only to regular files inside the
  checkout. A line with a path, a URL, -e or any other option (an index, find-links ...) makes that file not
  installed, and it is named. The same for a pyproject.toml's dependency strings;
- the installer does not read the project's pip / uv settings and does not run in the checkout; it gets none of
  the worker's own AGENT_RUNTIME_* variables.
`pytest` in the environment's bin is a two-line script the worker writes (python -m pytest); other console
scripts of the packages are not put on the PATH.
"""
import fcntl
import hashlib
import os
import re
import shlex
import shutil
import stat as _stat
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from common import shield
from worker import children

ENVS = ".envs"
UV_CACHE = ".cache/uv"    # relative to the work root when the user's cache is unavailable
KEEP = int(os.environ.get("AGENT_RUNTIME_ENVS_KEEP") or 2)          # environments kept per repository (2026-12-16: 4 -> 2)
IN_USE_S = 24 * 3600       # every order touches .ready when it takes an environment; a long one may still run hours later
MAX_FILES = 16
EXTRA_NAMES = ("test", "tests", "testing", "dev", "develop", "development")
SKIP_DIRS = {"node_modules", "venv", "env", "build", "dist", "__pycache__", "site-packages", "vendor", "third_party"}
REQ_NAME = re.compile(r"^requirements([._-][A-Za-z0-9._-]+)?\.txt$")
REQ_MAX_BYTES = 1024 * 1024
REQ_MAX_LINES = 2000
REQ_MAX_DEPTH = 5
_SPEC = r"(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9][A-Za-z0-9._+!*]*"
REQ_LINE = re.compile(rf"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[A-Za-z0-9._,\s-]*\])?\s*"
                      rf"(\(\s*{_SPEC}(?:\s*,\s*{_SPEC})*\s*\)|{_SPEC}(?:\s*,\s*{_SPEC})*)?\s*"
                      r"(?:;\s*(.+?))?((?:\s+--hash=sha256:[0-9a-f]{64})*)$")
PYPI = re.compile(r"^(?:-i|--index-url)[ =]https://pypi\.org/simple/?$")
MARKER_OK = re.compile(r"""^[A-Za-z0-9_.\s"'<>=!~()\-]+$""")   # an environment marker: no option can hide in it


class DepsError(Exception):
    """This dependency file is not installed (code, what is wrong)."""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_inside(repo: Path, path: Path, max_bytes: int, kind: str = "REQ") -> bytes:
    """The bytes of a regular file inside the checkout; read once, at most max_bytes. Not through a link, not
    anything that resolves outside the checkout, never waiting on a pipe."""
    root = Path(os.path.realpath(repo))
    p = Path(path)
    if not p.is_absolute():
        p = root / p
    else:
        # the checkout spelled through a symlink (macOS /var/folders = /private/var/folders, a work root
        # behind a link) is the same checkout: rebase onto its real path. Nothing else is let in: the lexical check
        # below and the real-path check after it still refuse a path that leaves the checkout.
        spelled = Path(os.path.normpath(os.path.abspath(repo)))
        lex = Path(os.path.normpath(p))
        if spelled != root and (lex == spelled or spelled in lex.parents):
            p = root / lex.relative_to(spelled)
    lexical = Path(os.path.normpath(p))
    if root != lexical and root not in lexical.parents:
        raise DepsError(kind + "_OUTSIDE_REPO", "the file is not inside the repository")
    try:
        st = os.lstat(lexical)
    except OSError:
        raise DepsError(kind + "_UNKNOWN_PATH", "no such file")
    if not _stat.S_ISREG(st.st_mode):
        raise DepsError(kind + "_NOT_A_FILE", "a link or not a regular file")
    real = Path(os.path.realpath(lexical))
    if root not in real.parents:                 # a directory on the way is a link out of the checkout
        raise DepsError(kind + "_OUTSIDE_REPO", "the file resolves outside the repository")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise DepsError(kind + "_NOT_A_FILE", "cannot be opened as a regular file")
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise DepsError(kind + "_NOT_A_FILE", "not a regular file")
        data = b""
        while len(data) <= max_bytes:
            more = os.read(fd, max_bytes + 1 - len(data))
            if not more:
                break
            data += more
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise DepsError(kind + "_TOO_BIG", f"larger than {max_bytes} bytes")
    return data


def _logical_lines(data: bytes, kind: str) -> list[tuple[int, str]]:
    """(line number, text) of the lines that say something: comments dropped, continued lines joined."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise DepsError(kind + "_BAD_LINE", "not UTF-8 text")
    if "\0" in text:
        raise DepsError(kind + "_BAD_LINE", "not text")
    out, cur, start = [], "", 0
    for i, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|\s)#.*$", "", raw).rstrip()
        if not cur:
            start = i
            if not line.strip():
                continue
        elif raw.lstrip().startswith("#"):
            raise DepsError(kind + "_BAD_LINE", f"line {i}: a comment inside a continued line")
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        out.append((start, re.sub(r"\s+", " ", (cur + line).strip())))
        cur = ""
    if cur:
        raise DepsError(kind + "_BAD_LINE", f"line {start}: a continued line that does not end")
    return out


def parse_requirement(line: str) -> str:
    """One requirement by name, as the installer gets it; anything else (a path, a URL, an option) is refused."""
    m = REQ_LINE.match(re.sub(r"\s+", " ", line.strip()))
    if not m:
        raise DepsError("REQ_BAD_LINE", "an option, not a requirement" if line.lstrip().startswith("-") else
                        "a path or URL, not a requirement by name" if re.search(r"://|^[./~]|\s@\s|@\s*(file|https?|git)", line)
                        else "not a requirement by name")
    name, extras, spec, marker, hashes = m.group(1), m.group(2) or "", m.group(3) or "", (m.group(4) or "").strip(), m.group(5).split()
    if marker and (not MARKER_OK.match(marker) or re.search(r"(^|\s)-", marker)):
        raise DepsError("REQ_BAD_LINE", "not an environment marker")
    return (name + re.sub(r"\s+", "", extras) + re.sub(r"\s+", "", spec) + (" ; " + marker if marker else "")
            + "".join(" " + h for h in hashes))


def read_requirements(repo: Path, path: Path, _seen: Optional[set] = None, _depth: int = 0) -> dict:
    """-> {"reqs": [...], "constraints": [...]}: what a requirements file asks for, by name only. -r / -c are
    followed to regular files inside the checkout; the PyPI index line is dropped; every other option, a path,
    a URL or an editable install refuses the file."""
    seen = _seen if _seen is not None else set()
    real = os.path.realpath(path if Path(path).is_absolute() else Path(repo) / path)
    if real in seen or _depth > REQ_MAX_DEPTH or len(seen) > MAX_FILES * 2:
        raise DepsError("REQ_BAD_LINE", "requirement files include each other, or too many of them")
    seen.add(real)
    out = {"reqs": [], "constraints": []}
    for n, line in _logical_lines(read_inside(repo, path, REQ_MAX_BYTES, "REQ"), "REQ"):
        m = re.match(r"^(-r|--requirement|-c|--constraint)(?:\s+|=)(\S+)$", line)
        try:
            if m:
                ref = m.group(2)
                if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", ref) or ref.startswith(("/", "~")):
                    raise DepsError("REQ_BAD_LINE", "a file outside the repository")
                sub = read_requirements(repo, Path(os.path.normpath(Path(real).parent / ref)), seen, _depth + 1)
                if m.group(1) in ("-c", "--constraint"):
                    out["constraints"] += sub["reqs"] + sub["constraints"]
                else:
                    out["reqs"] += sub["reqs"]
                    out["constraints"] += sub["constraints"]
            elif not PYPI.match(line):
                out["reqs"].append(parse_requirement(line))
        except DepsError as e:
            raise DepsError(e.code, str(e) if str(e).startswith("line ") or _depth else f"line {n}: {e}")
        if len(out["reqs"]) + len(out["constraints"]) > REQ_MAX_LINES:
            raise DepsError("REQ_TOO_BIG", f"more than {REQ_MAX_LINES} requirements")
    return out


def site_packages(env: Path) -> Optional[Path]:
    """The environment's own site-packages directory (a real directory inside it), found without starting it."""
    found = [d for d in sorted(Path(env).glob("lib/python*/site-packages")) if d.is_dir() and not d.is_symlink()
             and not d.parent.is_symlink() and not d.parent.parent.is_symlink()]
    if len(found) != 1 or Path(env).is_symlink():
        return None
    root = os.path.realpath(env)                # and it really is inside this environment
    return found[0] if os.path.realpath(found[0]) == os.path.join(root, "lib", found[0].parent.name, "site-packages") else None


def _dists(sp: Optional[Path], only: str = "") -> list[tuple[str, str, Path]]:
    """(normalised name, version, its .dist-info directory) of what is installed there, read from the files.
    only: just the directories named after this package."""
    out = []
    for d in sorted(sp.glob("*.dist-info")) if sp else []:
        if only and norm(d.name[:-len(".dist-info")].rpartition("-")[0]) != only:
            continue
        if d.is_symlink() or not d.is_dir():
            continue
        name = version = ""
        try:
            meta = d / "METADATA"
            if meta.is_file() and not meta.is_symlink():
                with open(meta, "rb") as f:
                    for raw in f.read(65536).decode("utf-8", "replace").splitlines():
                        if not raw.strip():
                            break                     # the headers end here
                        k, _, v = raw.partition(":")
                        if k.lower() == "name" and not name:
                            name = v.strip()
                        elif k.lower() == "version" and not version:
                            version = v.strip()
        except OSError:
            pass
        if not (name and version):                    # no usable METADATA: the directory's own name
            name, _, version = d.name[:-len(".dist-info")].rpartition("-")
        if name and version:
            out.append((norm(name), version, d))
    return out


def installed(env: Path) -> dict:
    """{normalised name: [versions]} of the environment, without starting its interpreter."""
    out: dict = {}
    for name, version, _ in _dists(site_packages(env)):
        out.setdefault(name, []).append(version)
    return out


def has(env: Path, name: str) -> bool:
    """Is this package installed there? Opens its own METADATA only, not that of every package beside it."""
    return any(n == name for n, _, _ in _dists(site_packages(env), name)) or name in installed(env)


def enabled() -> bool:
    return (os.environ.get("AGENT_RUNTIME_TASK_DEPS") or "1").strip().lower() not in ("0", "false", "off", "no")


def find_files(repo: Path) -> list[Path]:
    """The repository's dependency files: top directory first, then one level down, by name."""
    dirs = [repo] + sorted(d for d in repo.iterdir() if d.is_dir() and not d.name.startswith(".")
                           and d.name not in SKIP_DIRS and not d.is_symlink())
    out: list[Path] = []
    for d in dirs:
        try:
            # by name first: no stat of every other file in the directory
            out += [d / n for n in sorted(os.listdir(d)) if (REQ_NAME.match(n) or n == "pyproject.toml")
                    and (d / n).is_file() and not (d / n).is_symlink()]
        except OSError:
            continue
    return out[:MAX_FILES]


def pyproject_requirements(path: Path) -> list[str]:
    """The requirement strings a pyproject.toml declares for running its tests: [project].dependencies, the
    test / dev optional-dependencies and dependency-groups. Nothing when the Python has no tomllib or the file
    does not parse."""
    try:
        import tomllib
        d = tomllib.loads(path.read_text(errors="replace"))
    except Exception:
        return []
    proj = d.get("project") if isinstance(d.get("project"), dict) else {}
    reqs = [r for r in proj.get("dependencies") or [] if isinstance(r, str)]
    for table in (proj.get("optional-dependencies"), d.get("dependency-groups")):
        if isinstance(table, dict):
            for name in EXTRA_NAMES:
                reqs += [r for r in table.get(name) or [] if isinstance(r, str)]
    seen, out = set(), []
    for r in reqs:
        r = r.strip()
        if r and not r.startswith("-") and r not in seen:   # a requirement, never a pip option
            seen.add(r)
            out.append(r)
    return out


PYVER_MAX_BYTES = 256


def python_version_file(repo: Optional[Path]) -> int:
    """The minor version a top-level `.python-version` names ("3.11", "3.11.4", "cpython@3.11" ...; 0: none)."""
    if repo is None:
        return 0
    try:
        text = read_inside(repo, Path(repo) / ".python-version", PYVER_MAX_BYTES, "PYVER").decode("utf-8", "replace")
    except DepsError:
        return 0
    m = re.search(r"(?m)^\s*(?:c?python@?)?3\.(\d+)", text)
    return int(m.group(1)) if m else 0


def min_minor(files: list[Path], repo: Optional[Path] = None) -> int:
    """The newest `requires-python = ">=3.N"` among the pyproject files, or the 3.N of the repository's
    .python-version, whichever is newer (0: none asks)."""
    need = python_version_file(repo)
    for f in files:
        if f.name != "pyproject.toml":
            continue
        try:
            import tomllib
            rp = (tomllib.loads(f.read_text(errors="replace")).get("project") or {}).get("requires-python")
        except ImportError:
            m = re.search(r"""(?m)^requires-python\s*=\s*["']([^"']+)["']""", f.read_text(errors="replace"))
            rp = m.group(1) if m else None
        except Exception:
            rp = None
        for m in re.finditer(r">=?\s*3\.(\d+)", rp if isinstance(rp, str) else ""):
            need = max(need, int(m.group(1)))
    return need


def find_uv() -> Optional[str]:
    """uv, also where a service's bare PATH does not look, and the one an earlier change installed (worker/runtime.py)."""
    from worker import runtime
    return shutil.which("uv") or next((str(p) for p in [Path.home() / ".local/bin/uv", Path.home() / ".cargo/bin/uv"]
                                       + [b / "bin/uv" for b in runtime.search_roots(runtime.root())]
                                       if p.is_file() and os.access(p, os.X_OK)), None)


def _check_cache(path: Path) -> None:
    from worker.runtime import missing_volume
    volume = missing_volume(path.resolve())
    if volume is not None:
        raise OSError(f"缓存所在的磁盘未挂载：{volume}")
    # mkdir refuses a dangling link without recreating its target on an unmounted volume.
    path.mkdir(parents=True, exist_ok=True)
    if not path.stat().st_mode & 0o222 or not os.access(path, os.W_OK | os.X_OK):
        raise PermissionError(f"缓存目录不可写：{path}")
    # Also catch read-only mounts, quota errors and ACLs that prevent creating files.
    with tempfile.NamedTemporaryFile(dir=path, prefix=".uv-probe-") as probe:
        probe.write(b"1")


def uv_cache(work_root: Path) -> Path:
    """Pin both uv commands to one tested path, independent of their working directories."""
    from worker.homecache import cache_dir
    configured = os.environ.get("UV_CACHE_DIR")
    try:
        path = Path(configured).expanduser().absolute() if configured else cache_dir(Path.home()) / "uv"
        _check_cache(path)
        return path
    except (OSError, RuntimeError):
        path = work_root.absolute() / UV_CACHE
        if path.parent.is_symlink() or path.is_symlink():
            raise OSError(f"工位缓存路径是软链接：{path}")
        _check_cache(path)
        return path


def _local_pythons(need: int):
    """Executable candidates only. A version request such as '3.13' is meaningful only to uv."""
    if sys.version_info[0] == 3 and sys.version_info[1] >= need:
        yield sys.executable, f"3.{sys.version_info[1]}"
    for minor in range(need, need + 6):
        exe = shutil.which(f"python3.{minor}")
        if exe:
            yield exe, f"3.{minor}"
    from worker import runtime   # a Python uv already installed for this worker user
    for exe in runtime.managed_pythons():
        minor = int(exe.name.split(".")[1])
        if minor >= need and os.access(exe, os.X_OK):
            yield str(exe), f"3.{minor}"


def pick_python(need: int) -> tuple[str, str]:
    """The worker's Python, another local Python, or a version number for uv to fetch."""
    local = next(_local_pythons(need), None)
    if local:
        return local
    if find_uv():
        return f"3.{need}", f"3.{need}"
    return sys.executable, f"{sys.version_info[0]}.{sys.version_info[1]}"


def plan(repo: Path) -> dict:
    """What to install for this checkout, and the name of the environment that holds exactly that."""
    files = find_files(repo)
    req_files = [f for f in files if REQ_NAME.match(f.name)]
    included = []
    reqs = []                 # each requirements file as the worker read it: only requirements by name
    for f in req_files:
        rel = str(f.relative_to(repo))
        seen = set()
        try:
            got = read_requirements(repo, f, seen)
            reqs.append({"file": rel, "reqs": got["reqs"], "constraints": got["constraints"], "error": None})
        except DepsError as e:
            reqs.append({"file": rel, "reqs": [], "constraints": [], "error": f"{e.code}: {e}"})
        if len(seen) > 1:
            # -r / -c may point outside find_files' two levels. Fingerprint the
            # expanded input too, without rereading any of those paths later.
            included.append(reqs[-1])
    extra: list[str] = []
    extra_bad: list[str] = []
    for f in files:
        if f.name == "pyproject.toml":
            for r in pyproject_requirements(f):
                try:
                    r = parse_requirement(r)
                    if r not in extra:
                        extra.append(r)
                except DepsError:             # a path, a URL: not handed to the installer
                    extra_bad.append(str(f.relative_to(repo)))
    need = min_minor(files, repo)
    python, label = pick_python(need)
    h = hashlib.sha256(f"py{label}\n".encode())
    for f in files:
        h.update(str(f.relative_to(repo)).encode() + b"\0" + f.read_bytes() + b"\0")
    if included:
        h.update(repr(included).encode())
    return {"files": [str(f.relative_to(repo)) for f in files], "req_files": req_files, "reqs": reqs, "extra": extra,
            "extra_bad": sorted(set(extra_bad)),
            "key": h.hexdigest()[:12], "python": python, "python_label": label, "need": need}


def env_dir(work_root: Path, repo_name: str, key: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", repo_name).strip("-")[-50:] or "repo"
    return work_root / ENVS / f"{slug}-{key}"


# asyncio.to_thread copies this task-local registration into the installer thread.
install_owner = ContextVar("install_owner", default=None)


def _run(cmd: list[str], timeout: float, cwd: Optional[Path] = None) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP")
           and not k.startswith("AGENT_RUNTIME_")}       # the installer gets none of the worker's own settings
    env |= {"PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1", "PYTHONDONTWRITEBYTECODE": ""}
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         env=env, start_new_session=True)
    shield.order(p.pid)
    owner = install_owner.get()
    if owner is not None:
        owner["proc"] = p
    try:
        out, _ = p.communicate(timeout=max(1.0, timeout))
    except subprocess.TimeoutExpired:
        children.end(p)
        return 124, "timed out"
    finally:
        children.close(p)
        if owner is not None:
            owner.pop("proc", None)
    return p.returncode, out.decode(errors="replace")


def _pip_args() -> list[str]:
    return (os.environ.get("AGENT_RUNTIME_PIP_ARGS") or "").split()   # e.g. an index mirror: --index-url https://...


def _why(text: str) -> str:
    """Which package and which constraint made the install fail, in one line ("" when it does not say)."""
    t = re.sub(r"\s+", " ", text or "")
    m = re.search(r"\bcause: (.+?)(?:, we can conclude|\. And because|$)", t)    # uv's resolver
    if m:
        why = re.sub(r"^Because ", "", m.group(1)).strip()
        dep = re.search(r"([A-Za-z0-9][A-Za-z0-9._-]*(?:\[[^\]]*\])?\S*) depends on (Python\s*\S+?)(?:,|$|\s)", why)
        return f"{dep.group(1)} 需要 {dep.group(2)}" if dep else why
    m = re.search(r"Ignored the following versions that require a different python version: (.+?)(?: ERROR|$)", t)
    if m:                                                                             # pip
        pkg = re.search(r"No matching distribution found for (\S+)", t)
        return (pkg.group(1) + " " if pkg else "") + "需要别的 Python 版本（" + m.group(1).strip() + "）"
    return ""


def _last(text: str, n: int = 300) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    err = [ln for ln in lines if re.search(r"error|No matching|not find|Could not|conflict|failed", ln, re.I)
           and "Ignored the following versions" not in ln]       # that one is in _why, shorter
    tail = " | ".join((err or lines)[-3:])
    why = _why(text)
    out = (why + " | " + tail) if why and why not in tail else tail
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", out)[:n]


def error_detail(exc: Exception) -> str:
    """Keep preparation timeouts and OS errors actionable without dumping arbitrary exception payloads."""
    from worker.prep import PrepError
    return (_last(str(exc)) if isinstance(exc, (OSError, DepsError, PrepError)) else "") or type(exc).__name__


PYTEST_SCRIPT = '#!/bin/sh\n# written by the worker (example-change): the environment\'s pytest\nexec "$(dirname "$0")/python" -m pytest "$@"\n'


def pip_python(base: str, tools: Path, left, label: str) -> str:
    """Use the selected Python's pip, or bootstrap a worker-only pip for the same Python version."""
    if _run([base, "-m", "pip", "--version"], min(left(), 60), cwd=tools)[0] == 0:
        return base
    tool = tools / ".pip" / label
    tool.parent.mkdir(exist_ok=True)
    py = tool / "bin" / "python"
    with open(str(tool) + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not (tool / ".ready").exists() or not py.exists():
                shutil.rmtree(tool, ignore_errors=True)
                rc, out = _run([base, "-m", "venv", str(tool)], min(left(), 300), cwd=tools)
                if rc != 0 or not py.exists():
                    raise DepsError("pip", _last(out) or "无法为这个 Python 安装 pip")
                (tool / ".ready").write_text("pip\n")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return str(py)


def _venv(env: Path, cmd: list[str], timeout: float) -> Path:
    rc, out = _run([*cmd, str(env)], min(timeout, 300), cwd=env.parent)
    sp = site_packages(env)
    if rc != 0 or not (env / "bin" / "python").exists() or sp is None:
        raise DepsError("venv", _last(out) or f"未能建好虚拟环境（退出码 {rc}）")
    return sp


def build(env: Path, repo: Path, what: dict, left, say) -> dict:
    """Build under the shared lock. Both installers consume the same pre-launch snapshot."""
    from worker.prep import PrepError
    uv = find_uv()
    if uv:
        say("建测试环境", f"uv，Python {what['python_label']}")
        stage = "检查缓存"
        try:
            options = ["--quiet", "--no-config", "--python", what["python"],
                       "--cache-dir", str(uv_cache(env.parent.parent))]
            # Leave time to retry with pip within the same preparation deadline.
            stage = "创建环境"
            sp = _venv(env, [uv, "venv", *options], left() / 2)
            stage = "安装依赖"
            result = _install(env, sp, what, [uv, "pip", "install", *options], lambda: left() / 2, say, uv=True)
            if result["ok"]:
                return result
            uv_error = result["detail"]
        except (DepsError, OSError) as exc:
            uv_error = error_detail(exc)
        uv_error = f"uv {stage}失败（{uv_error[:115]}）"
    else:
        uv_error = "未找到 uv"

    try:
        result = _build_with_pip(env, what, left, say)
    except PrepError as exc:
        result = {"ok": False, "failed": ["pip"], "detail": str(exc)}
    if not result["ok"]:
        # Both causes must fit the progress event and the executor's 300-character note.
        result["detail"] = f"{uv_error}。venv + pip 失败（{result['detail'][:150]}）"
    return result


def _build_with_pip(env, what, left, say):
    need = max(11, what.get("need", 0))
    reason, failed = f"未找到可用的 Python 3.{need} 或更高版本", "venv"
    tried = set()
    for base, label in _local_pythons(need):
        if base in tried:
            continue
        tried.add(base)
        say("建测试环境", f"venv + pip，Python {label}")
        try:
            # Never let pip run alongside files left by a failed uv install.
            if env.exists():
                shutil.rmtree(env)
            sp = _venv(env, [base, "-m", "venv", "--without-pip"], left())
            if sp.parent.name != "python" + label:
                raise DepsError("venv", f"{base} 创建的环境与 Python {label} 不符")
            tool = pip_python(base, env.parent, left, label)
        except (DepsError, OSError) as exc:
            reason = f"Python {label}：{error_detail(exc)}"
            failed = getattr(exc, "code", "venv")
            continue
        install = [tool, "-m", "pip", "install", "--quiet", "--isolated", "--ignore-installed", "--upgrade"]
        try:
            return _install(env, sp, what, install, left, say)
        except OSError as exc:
            return {"ok": False, "failed": ["pip"], "detail": error_detail(exc)}
    return {"ok": False, "failed": [failed], "detail": reason}


def _install(env: Path, sp: Path, what: dict, install: list[str], left, say, *, uv=False) -> dict:
    """Install wheels into the target and read metadata without starting the task's interpreter."""
    def pip(args: list[str], label: str, target=sp) -> tuple[bool, str]:
        say("安装测试依赖", label)
        cmd = install + ["--target", str(target), "--only-binary", ":all:"] + _pip_args() + args
        rc, out = _run(cmd, left(), cwd=env)   # never in the checkout
        return rc == 0, _last(out) or f"安装器退出码 {rc}"

    def written(name: str, lines: list[str]) -> str:
        path = env / name                      # what the installer reads is the worker's own file
        path.write_text("".join(x + "\n" for x in lines))
        return str(path)

    failed, detail = [], ""
    sets = []                                  # (label, installer arguments) for each file that was read
    for i, r in enumerate(what.get("reqs") or []):
        if r["error"]:
            failed.append(r["file"])
            detail = f"{r['file']} 没有安装（{r['error']}）"
        elif r["reqs"]:
            sets.append((r["file"], ["-r", written(f".req-{i}.txt", r["reqs"])]
                         + (["-c", written(f".con-{i}.txt", r["constraints"])] if r["constraints"] else [])))
    if what.get("extra_bad"):
        failed += [f for f in what["extra_bad"] if f not in failed]
        detail = detail or "pyproject.toml 里有不是按名字写的依赖（路径或 URL），没有安装"
    if what["extra"]:
        sets.append(("pyproject.toml 里的依赖", ["-r", written(".req-pyproject.txt", what["extra"])]))
    # pytest goes in with the rest, in one run of the installer into the still empty environment
    ok, d = pip([a for _, args in sets for a in args] + ["pytest"],
                f"{len(sets)} 组依赖" if sets else "pytest")
    if not ok and uv:
        # Retry the whole snapshot with pip before reducing it to individual files.
        return {"ok": False, "failed": ["uv"], "detail": d}
    successful = []
    if not ok and sets:   # one bad file must not cost the others: each on its own, noting which did not go in
        for label, args in sets:
            ok1, d1 = pip(args, label)
            if ok1:
                successful.extend(args)
            else:
                failed.append("pyproject.toml" if label.startswith("pyproject.toml") else label)
                detail = f"{label}: {d1}"
        if "pytest" not in installed(env):
            ok1, d1 = pip(["pytest"], "pytest")
            if not ok1:
                failed.append("pytest")
                detail = d1
    elif not ok:
        failed.append("pytest")
        detail = d
    have = installed(env)
    twice = sorted(n for n, v in have.items() if len(v) > 1)
    if twice and successful and failed:
        # Separate pip --target installs can leave two versions when one file pins
        # a package and another leaves it open. Resolve the good files together.
        with tempfile.TemporaryDirectory(dir=env) as staging:
            target = Path(staging) / "site-packages"
            resolved, _ = pip(successful + ["pytest"], "合并可安装的依赖", target)
            if resolved and _dists(target, "pytest"):
                shutil.rmtree(sp)
                target.rename(sp)
                have = installed(env)
                twice = sorted(n for n, v in have.items() if len(v) > 1)
    if twice:
        failed.append("重复版本")
        detail = "同一个包装了两个版本：" + "、".join(twice[:6])
    has_pytest = "pytest" in have
    if has_pytest:
        script = env / "bin" / "pytest"
        if script.is_symlink() or script.exists():
            script.unlink()
        script.write_text(PYTEST_SCRIPT)
        script.chmod(0o755)
    elif not detail:
        failed.append("pytest")
        detail = "安装后未找到 pytest"
    return {"ok": has_pytest, "failed": failed, "detail": detail if (failed or not has_pytest) else ""}


def prune(root: Path, slug_prefix: str, keep: Optional[Path], policy=None) -> int:
    """Only the newest few environments of a repository stay (its dependency files changed a few times)."""
    from worker.clean_policy import Policy
    from worker.project_cleanup import discard
    policy = policy or Policy(root.parent)
    removed = 0
    # GitHub owner/repo names are case-insensitive, including environments made under older spellings.
    mine = sorted((d for d in root.glob("*-*")
                   if d.name.rsplit("-", 1)[0].casefold() == slug_prefix.casefold()
                   and re.fullmatch(r"[a-f0-9]{12}", d.name.split("-")[-1])
                   and not d.is_symlink() and d.is_dir() and (d / ".ready").is_file()),
                  key=lambda d: (d / ".ready").stat().st_mtime, reverse=True)
    recent = time.time() - IN_USE_S   # an order that took one of these today may still be running its tests in it
    for d in mine[max(1, KEEP):]:
        if d != keep and (d / ".ready").stat().st_mtime < recent:
            policy.attempt(discard, policy, d, False)
            removed += int(d in policy.planned or not d.exists())
    return removed


def expire(root: Path, policy=None, days: Optional[float] = None) -> int:
    """an earlier change / C: environments no task used for retention.DAYS (every use touches .ready; one never finished: its
    directory's own time) go. Never the one this process runs from; one any process has open stays (policy.idle)."""
    from common import retention
    from worker.clean_policy import Policy
    from worker.project_cleanup import discard
    policy = policy or Policy(root.parent)
    cutoff = time.time() - (retention.DAYS if days is None else days) * 86400
    own = Path(os.path.realpath(sys.prefix))
    removed = 0
    for d in sorted(root.glob("*-*")):
        if (d.is_symlink() or not d.is_dir() or not re.fullmatch(r"[A-Za-z0-9._-]+-[a-f0-9]{12}", d.name)
                or Path(os.path.realpath(d)) == own or own.is_relative_to(os.path.realpath(d))):
            continue
        try:
            ready = d / ".ready"
            used = ready.stat().st_mtime if ready.is_file() and not ready.is_symlink() else d.stat().st_mtime
        except OSError:
            continue
        if used < cutoff:
            policy.attempt(discard, policy, d, False)
            removed += int(d in policy.planned or not d.exists())
    return removed


def _info(env, what):
    return {"dir": str(env), "bin": str(env / "bin"), "files": what["files"], "failed": [], "detail": "",
            "built": False, "python": what["python_label"]}


def _env_version(env, default):
    """A second local interpreter may have succeeded after the planned one failed."""
    sp = site_packages(env)
    return sp.parent.name.removeprefix("python") if sp else default


def _ready(env):
    ready = env / ".ready"
    if ready.is_file() and not ready.is_symlink() and has(env, "pytest"):
        try:
            os.utime(ready, None, follow_symlinks=False)
        except FileNotFoundError:  # a concurrent prune won the race
            return False
        return True
    return False


def ensure(work_root: Path, repo_name: str, repo: Path, ctx=None, *, what=None) -> Optional[dict]:
    """The environment for this checkout, built now if this machine does not have it yet.
    -> None when the repository has no Python dependency files or this is switched off; otherwise
       {"dir", "bin", "ok", "built", "files", "failed", "detail", "seconds"}."""
    if not enabled():
        return None
    if what is None:
        what = plan(repo)
    if not what["files"]:
        return None
    env = env_dir(work_root, repo_name, what["key"])
    env.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()

    def left() -> float:
        if ctx:
            ctx.check()
        v = ctx.left() if ctx else None
        return 1800.0 if v is None else max(1.0, v)

    def say(stage: str, detail: str = "") -> None:
        if ctx:
            ctx.say(stage, detail)

    out = _info(env, what)
    with open(str(env) + ".lock", "w") as lock:        # one builder at a time, across the machine's workers
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                say("等待另一单建好同一个测试环境")
                if ctx:
                    ctx.check()
                time.sleep(0.5)
        try:
            if ctx:
                ctx.check()
            ready = env / ".ready"
            if _ready(env):
                return out | {"ok": True, "python": _env_version(env, out["python"]),
                              "seconds": round(time.monotonic() - t0, 1)}
            shutil.rmtree(env, ignore_errors=True)       # what a build that was cut short left behind
            res = build(env, repo, what, left, say)
            out |= {"built": True, "ok": res["ok"], "failed": res["failed"], "detail": res["detail"],
                    "seconds": round(time.monotonic() - t0, 1)}
            if res["ok"]:
                out["python"] = _env_version(env, out["python"])
            if res["ok"] and not res["failed"]:
                ready.write_text("\n".join(what["files"]) + "\n")
                prune(env.parent, env.name.rsplit("-", 1)[0], env)
            elif not res["ok"]:
                shutil.rmtree(env, ignore_errors=True)   # not usable: nothing half-built stays
            # usable but incomplete: used for this task, not marked ready, so the next task tries again
            return out
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class OnDemand:
    """One temporary launcher directory per task, removed with its scratch space.

    Only the agent runs these scripts. The worker accepts a single bit (a request)
    via the pinned directory, never a command, a path or new requirements.
    """
    def __init__(self, tmp, env, what, timeout):
        self.what = what
        self.bin = Path(tempfile.mkdtemp(prefix="test-bin-", dir=tmp))
        script = f'''#!/bin/sh
here=${{0%/*}}
[ -d "$here/request" ] || mkdir "$here/request" 2>/dev/null || :
left={int(timeout or 1800) + 5}
while [ ! -d "$here/ready" ]; do
    if [ -d "$here/failed" ] || [ "$left" -le 0 ]; then
        if [ -s "$here/error.txt" ]; then
            cat "$here/error.txt" >&2
        else
            echo '测试环境准备失败或超时，请查看测试环境记录，继续完成其他工作。' >&2
        fi
        exit 1
    fi
    sleep 1
    left=$((left - 1))
done
export VIRTUAL_ENV={shlex.quote(str(env))}
export PATH="$VIRTUAL_ENV/bin:$PATH"
exec "$VIRTUAL_ENV/bin/${{0##*/}}" "$@"
'''
        for name in ("python", "python3", "pytest"):
            path = self.bin / name
            with path.open("x") as f:
                f.write(script)
                os.fchmod(f.fileno(), 0o755)
        self.fd = os.open(self.bin, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)

    def requested(self):
        try:
            return _stat.S_ISDIR(os.stat("request", dir_fd=self.fd, follow_symlinks=False).st_mode)
        except FileNotFoundError:
            return False

    def complete(self, ok, message=""):
        if not ok and message:
            # Write only a new file in the pinned scratch directory. Installer output
            # is data for the executor, never interpolated into the launcher script.
            try:
                fd = os.open("error.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
                with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
                    f.write(message + "\n")
            except OSError:
                pass  # publish the failure marker even if the detail could not be saved
        os.mkdir("ready" if ok else "failed", dir_fd=self.fd)

    def close(self):
        os.close(self.fd)


def look(work_root, repo_name, repo):
    """The part of prepare() that only reads: (what to install, its environment, is that complete, seconds)."""
    start = time.monotonic()
    what = plan(repo) if enabled() else None
    if not what or not what["files"]:
        return None
    env = env_dir(work_root, repo_name, what["key"])
    return what, env, _ready(env), round(time.monotonic() - start, 3)


def prepare(work_root, repo_name, repo, tmp, timeout, *, seen=False):
    """Snapshot all installation inputs before the executor can change the checkout.
    A completed environment is published by .ready. Never queue behind a builder here.
    seen: what look() found in this checkout a moment ago.
    """
    if seen is False:
        seen = look(work_root, repo_name, repo)
    if not seen:
        return None, None
    what, env, ready, seconds = seen
    info = _info(env, what)
    # looked at a moment ago: a prune since then is noticed, a build finished since then is found on first use
    if ready and (env / ".ready").is_file():
        return info | {"ok": True, "seconds": seconds, "python": _env_version(env, info["python"])}, None
    if not tmp:
        raise OSError("no private temporary directory")
    request = OnDemand(tmp, env, what, timeout)
    return info | {"pending": True, "bin": str(request.bin)}, request


def task_env(info: Optional[dict]) -> dict:
    """What the agent's process gets so that python / pytest are the environment's."""
    if info and info.get("pending"):
        return {"PATH": info["bin"] + os.pathsep + os.environ.get("PATH", "")}
    if not info or not info.get("ok"):
        return {}
    return {"PATH": info["bin"] + os.pathsep + os.environ.get("PATH", ""), "VIRTUAL_ENV": info["dir"]}


PROJECT_NOTES = {
    "zh": ("\n不要改动系统和共用测试环境，不从远端拉取 Git 对象。缺项目依赖时可联网下载，按仓库的锁文件装到任务目录再继续测试"
           "（npm ci、npx pnpm@锁定版本 install --frozen-lockfile，或用 {python} -m venv .venv 建独立环境安装）。"
           "不改锁文件。装不上就先完成其他部分，在回执里写明缺什么、报错和未跑的测试。"),
    "en": ("\nLeave the system and shared test environment unchanged. Do not fetch Git objects. "
           "Download and install missing project dependencies in the task directory using the repo lockfile "
           "(npm ci, npx pnpm@VERSION install --frozen-lockfile with the pinned version, or install in a venv "
           "created with {python} -m venv .venv). Keep the lockfile unchanged and resume testing. "
           "If installation fails, finish other work and report missing dependencies, errors and skipped tests."),
}


def failure_note(info: dict, project_lang: Optional[str]) -> str:
    detail = (info.get("detail") or "原因不明")[:300]
    # The unversioned python/python3 launchers still point here after failure.
    python = "python" + (info.get("python") or "3.11")
    if project_lang == "en":
        return (f"Test environment setup failed ({detail}). Continue the task. Use a versioned Python in the task "
                f"directory (e.g. {python} -m venv .venv), install dependencies there and run .venv/bin/python -m pytest.")
    failure = f"测试环境准备失败（{detail}）。"
    if project_lang == "zh":
        return (failure + f"请继续任务。可在任务目录里用带版本号的 Python（如 {python} -m venv .venv）建独立环境，"
                "自行安装项目依赖后用 .venv/bin/python -m pytest 测试。")
    return failure + "请继续完成其他工作，跑不了的测试请在结果里写明，不要自己安装。"


def note(info: Optional[dict], *, project_lang: Optional[str] = None) -> str:
    """Only ordinary coding orders get the project-local install instructions."""
    python = "python" + (info.get("python") or "") if info and not info.get("ok") else "python"
    project = PROJECT_NOTES.get(project_lang, "").format(python=python)
    if not info:
        return project
    limit = "" if project else "，不要自己安装任何包"
    if info.get("pending"):
        return ("\n首次运行 python、python3 或 pytest 时会自动等待测试环境准备完成，"
                f"可直接用 python -m pytest 或 pytest{limit}。本单解释器入口是 {info['bin']}/python。" + project)
    if not info.get("ok"):
        return "\n" + failure_note(info, project_lang) + project
    line = (f"\n测试依赖已装好（按 {('、'.join(info['files'][:6]))}，含 pytest，Python {info.get('python') or ''}）："
            f"直接用 python -m pytest 或 pytest 跑测试{limit}。解释器是 {info['bin']}/python。")
    if info.get("failed"):
        line += f"其中没装成的：{'、'.join(info['failed'])}（{(info.get('detail') or '')[:300]}），涉及它们的测试可能跑不了。"
    return line + project
