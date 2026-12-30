"""what the repositories this machine works on need to run (Python, the engine's environment, Blender,
age, tesseract, the whisper model), checked and, where an official portable build exists, installed for the worker
user only: no sudo, in the runtime directory and engine cache.

    <runtime root>/                       AGENT_RUNTIME_RUNTIME_ROOT, default <work_root>/tools (the disk the worker
                                          works on, often an external disk on a Mac; the old default
                                          ~/.local/share/agent-runtime/runtimes is still searched for what it holds)
        bin/uv, bin/age                   official release binaries (pinned versions, checksums in this file)
        bin/tesseract                     launcher of tesseract/bin/tesseract (conda-forge: no sudo, no brew)
        python/                           Pythons uv installs (python-build-standalone)
        blender/blender-3.6.23-linux-x64/ the official portable Blender (checksum pinned below)
        blender/blender-3.6.23-macos-arm64/Blender.app   (macOS: copied out of the official dmg)
        tesseract/                        conda-forge tesseract (micromamba), eng/chi_sim kept
        envs/<repo>  -> <repo>-<hash>     one shared environment per repository (a symlink to the current build)

    ~/.local/share/sampleproject/models/ggml-base.bin   engine model cache (AGENT_RUNTIME_FETCH_MODELS=1)

What a repository needs is read from its default branch in the worker's mirror (git show, nothing of it runs):
- Python: the newest requires-python (pyproject.toml, engine/pyproject.toml); uv installs AGENT_RUNTIME_PYTHON
  (default 3.12) when that satisfies it and no python3.N on the machine does;
- engine/install.sh: the engine environment = engine/requirements.txt + requirements-dev.txt (the files
  tools/dev_env.py hashes for "engine"), wheels only, read through deps.read_requirements; then the engine's own
  preflight (`python -m sampleproject_engine selfcheck --require core`) runs from an export of that branch, with an
  environment that holds none of the worker's settings or credentials;
- the engine's checks name Blender (blender_shots: >= 3.6), tesseract (box doctor), the whisper model (speech_lang);
  age is listed by the onboarding spec. A repository can say more in .agent-runtime/runtime.json:
  {"python": "3.12", "tools": {"blender": "3.6", "age": "", "tesseract": "", "whisper_model": ""}}.
Every failure is an error code (CODES); a missing thing never stops the worker.
"""
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Optional

from worker import children, git_safe

# asyncio.to_thread copies the current check's guard into its own context.
guard_checkpoint = ContextVar("guard_checkpoint", default=lambda: None)
DEFAULT_PYTHON = "3.12"
BLENDER_MIN = (3, 6)
BLENDER_VERSION = "3.6.23"           # docs/standards/code-shots-blender.md of the engine repository
AGE_VERSION = "v1.4.0"   # the release whose assets carry a published sha256 digest
# Only these versions are installed (never a version named by a task, a repository or the server). The sha256 of
# every file is the one its publisher lists (download.blender.org/.../blender-3.6.23.sha256, the GitHub release
# asset digests of astral-sh/uv and mamba-org/micromamba-releases, tessdata_fast tag 4.1.0).
UV_VERSION = "0.14.0"
UV_URL = "https://github.com/astral-sh/uv/releases/download/" + UV_VERSION + "/{name}"
UV_SHA256 = {
    "uv-x86_64-unknown-linux-gnu.tar.gz": "5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9",
    "uv-aarch64-unknown-linux-gnu.tar.gz": "8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef",
    "uv-x86_64-apple-darwin.tar.gz": "07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45",
    "uv-aarch64-apple-darwin.tar.gz": "9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1",
}
BLENDER_URL = "https://download.blender.org/release/Blender{mm}/{name}"
BLENDER_SHA256 = {
    "blender-3.6.23-linux-x64.tar.xz": "0e9a18af4d0060b825e9617e24a775f759e0f9f67271c062f3d53a539030af00",
    "blender-3.6.23-macos-arm64.dmg": "ecbeaef4abbeb045de8465e78b3f97aec9b67faf2fc71b20e5eca37bf1caf874",
    "blender-3.6.23-macos-x64.dmg": "910bd19e4d0f87be301df380a4fb03a08b9dcdb2b164dd0cabfb889a8dac03c2",
}
MICROMAMBA_VERSION = "2.10.0-0"
MICROMAMBA_URL = "https://github.com/mamba-org/micromamba-releases/releases/download/" + MICROMAMBA_VERSION + "/{name}"
# upstream re-uploaded the 2.10.0-0 assets under the same names on 2026-12-18 (mamba-org/
# micromamba-releases issue 116, PR 114); the values pinned before were the old uploads', so every conda-forge
# tesseract install failed with RUNTIME_CHECKSUM_MISMATCH micromamba-*. These are the new ones: the GitHub release
# API "digest" and the <asset>.sha256 file agree for all four (checked 2026-12-22; linux-64 also by a download).
# tests/test_autofix1.py keeps this table, the version and the URL in step (live check with AR_NET_TESTS=1).
MICROMAMBA_SHA256 = {
    "micromamba-linux-64": "443d1d661dae658b6759b11202ab3f914678e4a0fff571d27c0d574182d1b520",
    "micromamba-linux-aarch64": "5a4b89f59e08f077d2110b791b803ee0984478e2768fe3274d9300ee6bff603d",
    "micromamba-osx-64": "7145a006d7885546b4e3fdfb5115eafa8a8a19b7e11f3d1fdb7ae3ac25bae2dc",
    "micromamba-osx-arm64": "ac64879196cd2dac613001da3ca6692d50a2ae1610abea22de054de24dae6476",
}
TESSERACT_CONDA = "tesseract=5.5.1"   # conda-forge only (--override-channels); micromamba checks every package's sha256
TESSDATA_URL = "https://github.com/tesseract-ocr/tessdata_fast/raw/4.1.0/{lang}.traineddata"
TESSDATA_SHA256 = {"eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
                   "chi_sim": "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730"}
APT_TESSERACT = ("tesseract-ocr", "tesseract-ocr-eng", "tesseract-ocr-chi-sim")
BREW_TESSERACT = ("tesseract", "tesseract-lang")          # tesseract-lang carries chi_sim
AGE_API = "https://api.github.com/repos/FiloSottile/age/releases/tags/{tag}"
WHISPER_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin"
# Hugging Face LFS object ID for ggerganov/whisper.cpp ggml-base.bin.
WHISPER_SHA256 = "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe"
WHISPER_SIZE = 147951465      # bytes, the same LFS object (huggingface.co/api/models/ggerganov/whisper.cpp/tree/main)
TESSERACT_LANGS = ("eng", "chi_sim")
ENGINE_FILES = ("engine/requirements.txt", "requirements-dev.txt")
KEEP_ENVS = 2
CODES = {
    "RUNTIME_UNSUPPORTED_PLATFORM": "no portable build for this system",
    "RUNTIME_DOWNLOAD_FAILED": "download failed",
    "RUNTIME_CHECKSUM_MISMATCH": "download does not match its published checksum",
    "UV_MISSING": "uv not found and not installed",
    "PYTHON_MISSING": "no Python new enough",
    "ENV_BUILD_FAILED": "the repository's environment was not built",
    "ENGINE_PREFLIGHT_FAILED": "the engine's own preflight failed",
    "BLENDER_MISSING": "Blender not found and not installed",
    "BLENDER_TOO_OLD": "Blender older than the repository needs",
    "BLENDER_RENDER_FAILED": "the minimal Blender render failed",
    "AGE_MISSING": "age not found and not installed",
    "TESSERACT_MISSING": "tesseract (with eng + chi_sim) not on this machine",
    "WHISPER_MODEL_MISSING": "no whisper.cpp model",
    "MIRROR_MISSING": "the repository's mirror is not on this machine yet",
    "TOOLS_DIR_UNAVAILABLE": "the tools directory (on the work root's disk) is not there: disk not mounted?",
    "TOOLS_DIR_NO_PERMISSION": "the tools directory is there but this user may not write to it",
    "TOOLS_DISK_FULL": "not enough free space on the tools directory's disk",
    "TESSERACT_INSTALL_FAILED": "tesseract could not be installed (brew / apt-get / conda-forge)",
    # worker/isolation.py: the 命令隔离 of tasks whose project is not 放权
    "SANDBOX_TOOLS_MISSING": "bubblewrap / socat not installed",
    "SANDBOX_MANUAL_INSTALL": "bubblewrap / socat not installed, no password-less sudo or no apt-get",
    "SANDBOX_INSTALL_FAILED": "bubblewrap / socat could not be installed",
    "SANDBOX_USERNS_RESTRICTED": "Ubuntu's AppArmor setting keeps bwrap from making user namespaces",
    "SANDBOX_USERNS_DISABLED": "no user namespaces for ordinary users on this system",
    "SANDBOX_START_FAILED": "an isolated command could not be started",
    "SANDBOX_LEAKS": "an isolated command reached outside",
    "SANDBOX_UNSUPPORTED": "no isolation tool on this system",
    "SANDBOX_CHECK_FAILED": "the isolation check itself could not run",
}


class RuntimeFail(Exception):
    def __init__(self, code: str, detail: str = "", path: Optional[str] = None, extra: Optional[dict] = None):
        super().__init__(detail or CODES.get(code, code))
        self.code = code
        self.path = str(path) if path else None
        self.extra = dict(extra or {})     # volume, image, why, manual_now (what the page and steps need)


# where removable disks are mounted. A path under <root>/<name> needs that volume mounted; the worker
# never makes <root>/<name> itself (on macOS that would be a plain folder on the system disk).
VOLUMES = Path("/Volumes")


def mount_roots() -> list[Path]:
    user = _user()
    return [VOLUMES, Path("/media") / user, Path("/run/media") / user, Path("/mnt")]


def _mounted(p: Path) -> bool:
    return os.path.ismount(p)


def volume_of(path) -> Optional[Path]:
    """The mount point a path needs (/Volumes/sampleproject for /Volumes/sampleproject/sampleproject/...), or None."""
    p = Path(path)
    for r in mount_roots():
        try:
            rel = p.relative_to(r)
        except ValueError:
            continue
        if rel.parts:
            return r / rel.parts[0]
    return None


def missing_volume(path) -> Optional[Path]:
    """The mount point `path` needs when that volume is not mounted (absent, or a leftover plain folder)."""
    mp = volume_of(path)
    return mp if mp is not None and not _mounted(mp) else None


def volume_fail(mp: Path, **extra) -> "RuntimeFail":
    return RuntimeFail("TOOLS_DIR_UNAVAILABLE", f"{mp.name} not mounted", path=mp, extra={"volume": mp.name, **extra})


def legacy_root() -> Path:
    return Path.home() / ".local/share/agent-runtime/runtimes"


def primary_root() -> Path:
    """The configured install root: AGENT_RUNTIME_RUNTIME_ROOT, else <work_root>/tools (the worker sets
    AGENT_RUNTIME_WORK_ROOT for its own process), else the old default under the home directory."""
    if os.environ.get("AGENT_RUNTIME_RUNTIME_ROOT"):
        return Path(os.environ["AGENT_RUNTIME_RUNTIME_ROOT"]).expanduser()
    if os.environ.get("AGENT_RUNTIME_WORK_ROOT"):
        return Path(os.environ["AGENT_RUNTIME_WORK_ROOT"]).expanduser() / "tools"
    return legacy_root()


def _user() -> str:
    try:
        import pwd
        name = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, ImportError):
        name = os.environ.get("USER") or str(os.getuid())
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:32] or "user"


def user_root(primary: Optional[Path] = None) -> Path:
    """the tools directory this user owns, next to the configured one on the same disk (tools-<user>).
    Used when the configured one exists but this user may not write to it (made by another user / with sudo)."""
    primary = primary or primary_root()
    return primary.with_name(primary.name + "-" + _user())


def writable(d: Path) -> bool:
    return d.is_dir() and os.access(d, os.W_OK | os.X_OK)


def _usable_user_root(primary: Path) -> Optional[Path]:
    alt = user_root(primary)
    try:
        return alt if writable(alt) and alt.stat().st_uid == os.getuid() else None
    except OSError:
        return None


USER_ROOT_MARK = ".chosen"


def root() -> Path:
    """Where installs go: primary_root(); when that directory is there but not writable by this user and the
    repair made this user's own tools-<user> beside it, that one."""
    primary = primary_root()
    alt = _usable_user_root(primary) if primary.parent.is_dir() else None
    # the repair leaves .chosen in it: also when only a directory below the configured one was not writable
    if alt and ((primary.is_dir() and not writable(primary)) or (alt / USER_ROOT_MARK).exists()):
        return alt
    return primary


def search_roots(base: Path) -> list[Path]:
    """Where installed things are looked for: the install root, the configured root when installs moved to this
    user's own directory (what is there keeps working), then the old default (what an earlier version of the
    worker installed there keeps working)."""
    out = [base]
    if base == root():
        for extra in (primary_root(), legacy_root()):
            if extra not in out:
                out.append(extra)
    return out


def require_root(base: Path) -> Path:
    """Before writing anything under `base`: the disk it is on must be there. A work root on an external disk that
    is not mounted is never re-created on the system disk (that would fill it): TOOLS_DIR_UNAVAILABLE, and the next
    check looks again."""
    wr = os.environ.get("AGENT_RUNTIME_WORK_ROOT")
    if wr:
        wr_path = Path(wr).expanduser()
        try:
            base.relative_to(wr_path)
            under = True
        except ValueError:
            under = False
        if under and not wr_path.is_dir():
            mp = missing_volume(wr_path)
            if mp is not None:
                raise volume_fail(mp)
            raise RuntimeFail("TOOLS_DIR_UNAVAILABLE", f"{wr_path} not mounted", path=wr_path,
                              extra={"volume": wr_path.name})
    # an earlier change (示例工位 12-22): /Volumes/sampleproject/... with sampleproject not mounted. mkdir(parents=True) would try to make
    # /Volumes/sampleproject (PermissionError: /Volumes is root's) or, worse, succeed as a folder on the system disk.
    mp = missing_volume(base)
    if mp is not None:
        raise volume_fail(mp)
    # "may not write here" is not "the disk is not there" (a different cause, a different fix)
    try:
        base.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        raise RuntimeFail("TOOLS_DIR_NO_PERMISSION", f"{_blocking(base)}: PermissionError",
                          path=_blocking(base)) from None
    except OSError as e:     # read-only file system, a vanished mount point ...
        raise RuntimeFail("TOOLS_DIR_UNAVAILABLE", f"{base}: {type(e).__name__}", path=base) from None
    if not writable(base):
        raise RuntimeFail("TOOLS_DIR_NO_PERMISSION", f"{base}: not writable by {_user()}", path=base)
    return base


def _blocking(base: Path) -> Path:
    """The directory a mkdir of `base` failed in: the deepest existing one on the way."""
    p = base
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def free_bytes(d: Path) -> Optional[int]:
    p = _blocking(d)
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def make_user_root() -> Path:
    """an earlier change repair of TOOLS_DIR_NO_PERMISSION: tools-<user> next to the configured tools directory, on the
    work root's disk (never on the system disk when that is another one), owned by and writable for this user.
    -> the directory; RuntimeFail TOOLS_DIR_NO_PERMISSION when this user may not write there either."""
    primary = primary_root()
    alt = user_root(primary)
    if missing_volume(alt) is not None:
        raise volume_fail(missing_volume(alt))
    wr = os.environ.get("AGENT_RUNTIME_WORK_ROOT")
    if wr and not Path(wr).expanduser().is_dir():
        raise RuntimeFail("TOOLS_DIR_UNAVAILABLE", f"{wr} not mounted", path=wr)
    try:
        alt.mkdir(parents=True, exist_ok=True)
        alt.chmod(0o755)
    except OSError as e:
        raise RuntimeFail("TOOLS_DIR_NO_PERMISSION", f"{_blocking(alt)}: {type(e).__name__}",
                          path=_blocking(alt)) from None
    if not (writable(alt) and alt.stat().st_uid == os.getuid()):
        raise RuntimeFail("TOOLS_DIR_NO_PERMISSION", f"{alt}: not owned by {_user()}", path=alt)
    (alt / USER_ROOT_MARK).write_text(f"{primary} was not writable for {_user()}\n")
    return alt


def provision_on() -> bool:
    return (os.environ.get("AGENT_RUNTIME_PROVISION") or "1").strip().lower() not in ("0", "false", "off", "no")


def clean_env(extra: Optional[dict] = None) -> dict:
    """The environment for anything this module starts: no AGENT_RUNTIME_* setting, no token, no key."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "UV_CACHE_DIR", "USER", "LOGNAME", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env | (extra or {})


def _run(cmd: list, timeout: float, env: Optional[dict] = None, cwd=None) -> tuple[int, str]:
    guard_checkpoint.get()()
    try:
        rc, out, err = children.run([str(c) for c in cmd], timeout, stdin=subprocess.DEVNULL,
                                    env=env if env is not None else clean_env(), cwd=cwd)
        return rc, (out + err).decode(errors="replace").replace("\r\n", "\n")
    except subprocess.TimeoutExpired:
        return -1, "timed out"
    except OSError as e:
        return -1, type(e).__name__


def _last(text: str, n: int = 240) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[-n:]


# ---------------------------------------------------------------- downloads

def fetch(url: str, timeout: float = 60) -> bytes:
    guard_checkpoint.get()()
    req = urllib.request.Request(url, headers={"User-Agent": "agent-runtime-worker"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def download(url: str, dest: Path, sha256: Optional[str], timeout: float = 1800) -> Path:
    """url -> dest (atomic), checked against sha256 when one is published. A mismatch leaves nothing behind."""
    guard_checkpoint.get()()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "agent-runtime-worker"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            start = time.monotonic()
            while chunk := r.read(1 << 20):
                guard_checkpoint.get()()
                f.write(chunk)
                h.update(chunk)
                if time.monotonic() - start > timeout:
                    raise TimeoutError(url)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise RuntimeFail("RUNTIME_DOWNLOAD_FAILED", f"{url.split('/')[-1]}: {type(e).__name__}") from None
    if sha256 and h.hexdigest() != sha256.lower():
        tmp.unlink(missing_ok=True)
        raise RuntimeFail("RUNTIME_CHECKSUM_MISMATCH", url.split("/")[-1])
    os.replace(tmp, dest)
    return dest


def sha_from_listing(text: str, name: str) -> Optional[str]:
    """A `<sha256>  <file>` listing (blender-*.sha256, uv's *.sha256): the line for that file."""
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == name and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            return parts[0].lower()
        if len(parts) == 1 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            return parts[0].lower()
    return None


class Lock:
    """One installer per runtime root at a time (two workers on one machine share it)."""

    def __init__(self, base: Path, name: str):
        base.mkdir(parents=True, exist_ok=True)
        self.path = base / f".{name}.lock"

    def __enter__(self):
        self.f = open(self.path, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _arch() -> str:
    m = platform.machine().lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)


# ---------------------------------------------------------------- uv and Python

def find_uv(base: Optional[Path] = None) -> Optional[str]:
    base = base or root()
    for p in (os.environ.get("AGENT_RUNTIME_UV_BIN"), *(b / "bin/uv" for b in search_roots(base))):
        if p and Path(p).is_file() and os.access(p, os.X_OK):
            return str(p)
    from worker import deps
    return deps.find_uv()


def ensure_uv(base: Optional[Path] = None, install: bool = True) -> str:
    base = base or root()
    found = find_uv(base)
    if found or not install:
        if not found:
            raise RuntimeFail("UV_MISSING")
        return found
    system = platform.system()
    triple = {"Linux": "unknown-linux-gnu", "Darwin": "apple-darwin"}.get(system)
    if not triple or _arch() not in ("x86_64", "aarch64"):
        raise RuntimeFail("RUNTIME_UNSUPPORTED_PLATFORM", f"uv for {system} {_arch()}")
    name = f"uv-{_arch()}-{triple}.tar.gz"
    sha = UV_SHA256.get(name)
    if not sha:
        raise RuntimeFail("RUNTIME_UNSUPPORTED_PLATFORM", name)
    require_root(base)
    with Lock(base, "uv"):
        if find_uv(base):
            return find_uv(base)
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            tar = download(UV_URL.format(name=name), Path(tmp) / name, sha)
            rc, out = _run(["tar", "-xzf", tar, "-C", tmp], 120)
            got = next(Path(tmp).glob("*/uv"), None)
            if rc != 0 or not got:
                raise RuntimeFail("UV_MISSING", _last(out))
            (base / "bin").mkdir(parents=True, exist_ok=True)
            os.replace(got, base / "bin/uv")
            (base / "bin/uv").chmod(0o755)
    return str(base / "bin/uv")


def python_version(exe: str) -> Optional[tuple]:
    rc, out = _run([exe, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"], 30)
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out) if rc == 0 else None
    return tuple(int(x) for x in m.groups()) if m else None


def managed_pythons(base: Optional[Path] = None) -> list[Path]:
    """Pythons uv put in <root>/python, newest first."""
    found = [p for b in search_roots(base or root()) for p in (b / "python").glob("cpython-3.*/bin/python3.*")
             if re.fullmatch(r"python3\.\d+", p.name)]
    return sorted(found, key=lambda p: [int(x) for x in re.findall(r"\d+", p.name)], reverse=True)


def usable(exe: str) -> bool:
    """Whether an environment can be made from it. On a Mac a python3.N of Homebrew built for another system cannot load
    its XML module, so it does not know the system's version either, and uv refuses it as broken."""
    return _run([exe, "-c", "import platform, sys; sys.exit(sys.platform == 'darwin' and not platform.mac_ver()[0])"],
                30)[0] == 0


def own_python(need: int) -> Optional[str]:
    """The one this worker runs with."""
    return sys.executable if sys.version_info[:2] >= (3, need) and usable(sys.executable) else None


def find_python(need: int, base: Optional[Path] = None) -> Optional[str]:
    """A Python >= 3.need: one uv installed here, then python3.N on the machine, then the one this worker runs with."""
    for p in managed_pythons(base):
        if int(p.name.split(".")[1]) >= need and os.access(p, os.X_OK):
            return str(p)
    for minor in range(need, need + 8):
        exe = shutil.which(f"python3.{minor}")
        if exe and usable(exe):
            return exe
    return own_python(need)


def ensure_python(need: int, base: Optional[Path] = None, install: bool = True) -> str:
    base = base or root()
    found = find_python(need, base)
    if found:
        return found
    if not install:
        raise RuntimeFail("PYTHON_MISSING", f"Python >= 3.{need}")
    want = os.environ.get("AGENT_RUNTIME_PYTHON") or DEFAULT_PYTHON
    if int(want.split(".")[1]) < need:
        want = f"3.{need}"
    uv = ensure_uv(base)
    require_root(base)
    with Lock(base, "python"):
        if find_python(need, base):
            return find_python(need, base)
        env = clean_env({"UV_PYTHON_INSTALL_DIR": str(base / "python"), "UV_NO_CONFIG": "1"})
        rc, out = _run([uv, "python", "install", want], 900, env)
        found = find_python(need, base)
        if rc != 0 or not found:
            raise RuntimeFail("PYTHON_MISSING", f"uv python install {want}: {_last(out)}")
        return found


# ---------------------------------------------------------------- what a repository needs

def requires_minor(text: str) -> int:
    m = re.search(r"""(?m)^\s*requires-python\s*=\s*["']([^"']+)["']""", text or "")
    return max([int(x) for x in re.findall(r">=?\s*3\.(\d+)", m.group(1))] or [0]) if m else 0


def profile(read: Callable[[str], Optional[bytes]]) -> dict:
    """What a repository needs, from its files (read(path) -> bytes or None). Nothing is executed."""
    text = lambda p: (read(p) or b"").decode("utf-8", "replace")   # noqa: E731
    need = max(requires_minor(text("pyproject.toml")), requires_minor(text("engine/pyproject.toml")))
    engine = read("engine/install.sh") is not None
    tools: dict[str, str] = {}
    if engine:
        if read("engine/sampleproject_engine/blender_shots/__init__.py") is not None:
            tools["blender"] = "%d.%d" % BLENDER_MIN
        if "tesseract" in text("engine/sampleproject_engine/box.py"):
            tools["tesseract"] = ""
        if read("engine/sampleproject_engine/qa/speech_lang.py") is not None:
            tools["whisper_model"] = ""
        tools["age"] = ""
        need = max(need, 11)     # engine/install.sh asserts sys.version_info >= (3, 11)
    try:
        own = json.loads(text(".agent-runtime/runtime.json") or "{}")
    except ValueError:
        own = {}
    if isinstance(own, dict):
        if isinstance(own.get("python"), str) and re.fullmatch(r"3\.\d+", own["python"]):
            need = max(need, int(own["python"].split(".")[1]))
        if isinstance(own.get("tools"), dict):
            tools.update({k: str(v or "") for k, v in own["tools"].items()
                          if k in ("blender", "age", "tesseract", "whisper_model")})
    files = [f for f in ENGINE_FILES if read(f) is not None] if engine else []
    return {"python": need, "engine": engine, "dev_env": read("tools/dev_env.py") is not None,
            "env_files": files, "tools": tools}


def mirror_default(mirror: Optional[Path]) -> Optional[str]:
    """the ref the self-check reads in a bare mirror, or None when it has nothing to read yet.
    In order: AGENT_RUNTIME_RUNTIME_REF when set and fetched; HEAD, which prep.fetch_ref points at the remote's
    default branch each time it fetches it (release, develop ...); refs/heads/main / master for a mirror made by
    older code whose HEAD still names git init's own default. Never any other branch (a task's base), so a mirror
    that holds only task branches, or nothing (made, first fetch not done or failed), is not ready."""
    if not mirror or not Path(mirror).is_dir():
        return None
    want = os.environ.get("AGENT_RUNTIME_RUNTIME_REF")
    for ref in ([want] if want else []) + ["HEAD", "refs/heads/main", "refs/heads/master"]:
        try:
            with git_safe.command(mirror, ["rev-parse", "--verify", "--quiet", ref + "^{commit}"]) as (cmd, env):
                r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, env=env)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            return ref
    return None


def mirror_ready(mirror: Optional[Path]) -> bool:
    """the mirror is there and holds its default branch (mirror_default). prep.ensure_mirror
    publishes the directory before the first fetch: until that fetch lands (or after it failed) the mirror is not
    ready, and a check that read it would find an empty repository (no Python version, no engine) and call it fine."""
    return mirror_default(mirror) is not None


def default_ref(mirror: Path) -> str:
    """The ref to read the repository's default branch at (mirror_default); "HEAD" when there is none."""
    return mirror_default(mirror) or "HEAD"


def fetch_files(mirror: Path, ref: str, paths: list[str]) -> list[tuple]:
    """A mirror holds the files orders have needed so far and no others (a partial clone). What a check is going to
    read comes first, with the worker's own access to the repository. Returns [(mode, object, path)] of these files."""
    from worker import prep
    try:
        rc, sha = prep._git(["rev-parse", "--verify", "--quiet", ref + "^{commit}"], cwd=mirror)
        sha = sha.strip()
        if rc or not sha:
            return []
        rc, listing = prep._git(["ls-tree", "-rz", "--full-tree", sha, "--", *paths], cwd=mirror)
        rows = [(*row.partition("\t")[0].split(), row.partition("\t")[2]) for row in listing.split("\0") if "\t" in row]
        files = [(mode, oid, name) for mode, kind, oid, name in rows if kind == "blob"] if not rc else []
        missing = prep._missing_blobs(mirror, sha, {name: oid for _, oid, name in files}, None) if files else []
        if missing:
            with prep._locked(mirror, None):
                prep._fetch_blobs(mirror, "origin", missing, None)
        return files
    except prep.PrepError as e:
        raise RuntimeFail("ENV_BUILD_FAILED", f"git fetch: {e.code}") from None


def mirror_reader(mirror: Path, ref: str = "HEAD") -> Callable[[str], Optional[bytes]]:
    def read(path: str) -> Optional[bytes]:
        for again in (False, True):
            try:
                with git_safe.command(mirror, ["show", f"{ref}:{path}"]) as (cmd, env):
                    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=env)
            except (OSError, subprocess.SubprocessError):
                return None
            if r.returncode == 0:
                return r.stdout
            if again or not fetch_files(mirror, ref, [path]):
                return None
    return read


def find_mirror(work_root: Path, repo: str) -> Optional[Path]:
    """The worker's mirror of `repo`, whichever way tasks spelled it (owner/name, git@github.com:..., https)."""
    from worker import prep
    name = re.sub(r"\.git$", "", (repo or "").strip().rstrip("/"))
    m = re.match(r"^(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$", name)
    spellings = [repo]
    if m:
        s = m.group(1)
        spellings += [s, f"git@github.com:{s}.git", f"git@github.com:{s}", f"https://github.com/{s}.git",
                      f"https://github.com/{s}"]
    for sp in spellings:
        try:
            d = prep.mirror_dir(work_root, sp)
        except Exception:
            continue
        if d.is_dir():
            return d
    return None


def export(mirror: Path, dest: Path, paths: list[str], ref: str = "HEAD") -> None:
    """The listed paths of the mirror's default branch, as plain files. Not with `git archive`: in a mirror that holds
    only some files it asks for every other one too, listed or not."""
    dest.mkdir(parents=True, exist_ok=True)
    files = fetch_files(mirror, ref, paths)
    for path in paths:
        if not any(name == path or name.startswith(path.rstrip("/") + "/") for _, _, name in files):
            raise RuntimeFail("ENV_BUILD_FAILED", f"{path}: not in the repository")
    with git_safe.command(mirror, ["cat-file", "--batch"]) as (cmd, env):
        r = subprocess.run(cmd, input="".join(oid + "\n" for _, oid, _ in files).encode(), capture_output=True,
                           timeout=300, env=env)
    at = 0
    for mode, oid, name in files:
        head, _, _ = r.stdout[at:at + 200].partition(b"\n")
        if r.returncode != 0 or head.split()[:2] != [oid.encode(), b"blob"]:
            raise RuntimeFail("ENV_BUILD_FAILED", "git cat-file: " + _last(r.stderr.decode("utf-8", "replace") or name))
        start = at + len(head) + 1
        at = start + int(head.split()[2]) + 1
        target, data = dest / name, r.stdout[start:at - 1]
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            target.symlink_to(os.fsdecode(data))
        else:
            target.write_bytes(data)
            if mode == "100755":
                target.chmod(0o755)


# ---------------------------------------------------------------- the repository's shared environment

def slug(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", repo).strip("-")[-50:] or "repo"


def ensure_env(repo: str, tree: Path, files: list[str], python: str, base: Optional[Path] = None,
               install: bool = True) -> dict:
    """<root>/envs/<repo>: python + the requirements in `files` (read from `tree`, an export of the default
    branch). Rebuilt when they change; the previous build stays until the new one is complete."""
    from worker import deps
    base = base or root()
    reqs: list[str] = []
    constraints: list[str] = []
    for f in files:
        try:
            got = deps.read_requirements(tree, tree / f)
        except deps.DepsError as e:
            raise RuntimeFail("ENV_BUILD_FAILED", f"{f}: {e.code}") from None
        reqs += got["reqs"]
        constraints += got["constraints"]
    ver = python_version(python)
    key = hashlib.sha256(json.dumps([ver, reqs, constraints]).encode()).hexdigest()[:12]
    envs = base / "envs"
    link, target = envs / slug(repo), envs / f"{slug(repo)}-{key}"
    ready = target / ".ready"
    if ready.exists() and link.is_symlink() and os.readlink(link) == target.name:
        return {"dir": str(link), "python": str(link / "bin/python"), "key": key, "built": False}
    if not install:
        raise RuntimeFail("ENV_BUILD_FAILED", "not built (provisioning off)")
    uv = ensure_uv(base)
    require_root(envs)
    with Lock(envs, slug(repo)):
        if not ready.exists():
            shutil.rmtree(target, ignore_errors=True)
            env = clean_env({"UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never"})
            rc, out = _run([uv, "venv", "--python", python, target], 300, env)
            if rc != 0:
                raise RuntimeFail("ENV_BUILD_FAILED", "uv venv: " + _last(out))
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "r.txt").write_text("\n".join(reqs) + "\n")
                (Path(tmp) / "c.txt").write_text("\n".join(constraints) + "\n")
                rc, out = _run([uv, "pip", "install", "--python", target / "bin/python", "--only-binary", ":all:",
                                "-r", Path(tmp) / "r.txt", "-c", Path(tmp) / "c.txt"], 1800, env, cwd=tmp)
            if rc != 0:
                shutil.rmtree(target, ignore_errors=True)
                raise RuntimeFail("ENV_BUILD_FAILED", "uv pip install: " + _last(out))
            ready.write_text(json.dumps({"files": files, "python": ".".join(map(str, ver or ())), "at": time.time()}))
        tmp_link = envs / f".{slug(repo)}.new"
        tmp_link.unlink(missing_ok=True)
        tmp_link.symlink_to(target.name)
        os.replace(tmp_link, link)
        olds = sorted((d for d in envs.glob(f"{slug(repo)}-*") if d.is_dir() and d != target),
                      key=lambda d: d.stat().st_mtime, reverse=True)
        for d in olds[KEEP_ENVS - 1:]:
            shutil.rmtree(d, ignore_errors=True)
    return {"dir": str(link), "python": str(link / "bin/python"), "key": key, "built": True}


def engine_preflight(env_python: str, tree: Path, timeout: float = 600) -> dict:
    """The engine's own `selfcheck --require core` from the export, in an environment without the worker's
    settings. -> {ok, code, seconds, detail}."""
    start = time.monotonic()
    env = clean_env({"PYTHONPATH": str(tree / "engine"), "sampleproject_CONTRACTS_DIR": str(tree / "contracts"),
                     "PYTHONDONTWRITEBYTECODE": "1"})
    rc, out = _run([env_python, "-m", "sampleproject_engine", "selfcheck", "--require", "core"], timeout, env,
                   cwd=tree / "engine")
    secs = round(time.monotonic() - start, 1)
    return {"ok": rc == 0, "code": None if rc == 0 else "ENGINE_PREFLIGHT_FAILED", "seconds": secs,
            "detail": "" if rc == 0 else _last(out)}


# ---------------------------------------------------------------- Blender

def blender_version(exe: str) -> Optional[tuple]:
    rc, out = _run([exe, "--version"], 120)
    m = re.search(r"Blender (\d+)\.(\d+)(?:\.(\d+))?", out) if rc == 0 else None
    return tuple(int(x or 0) for x in m.groups()) if m else None


MAC_BLENDER = "Blender.app/Contents/MacOS/Blender"


def portable_blenders(base: Optional[Path] = None) -> list[str]:
    """The portable Blenders under the runtime roots (Linux tarballs and macOS .app copies), newest first."""
    out = []
    for b in search_roots(base or root()):
        for d in sorted((b / "blender").glob("blender-*"), reverse=True):
            for exe in (d / "blender", d / MAC_BLENDER):
                if exe.is_file() and os.access(exe, os.X_OK):
                    out.append(str(exe))
    return out


def blender_candidates(base: Optional[Path] = None) -> list[str]:
    cands = [os.environ.get("sampleproject_BLENDER"), shutil.which("blender"), *portable_blenders(base)]
    if platform.system() == "Darwin":
        cands.append("/Applications/" + MAC_BLENDER)
    seen, out = set(), []
    for c in cands:
        if c and c not in seen and Path(c).is_file() and os.access(c, os.X_OK):
            seen.add(c)
            out.append(c)
    return out


def find_blender(base: Optional[Path] = None) -> Optional[str]:
    return next(iter(blender_candidates(base)), None)


def blender_asset() -> str:
    """The official build for this machine (RUNTIME_UNSUPPORTED_PLATFORM where blender.org has none)."""
    system, arch = platform.system(), _arch()
    if system == "Linux" and arch == "x86_64":
        name = f"blender-{BLENDER_VERSION}-linux-x64.tar.xz"
    elif system == "Darwin" and arch in ("x86_64", "aarch64"):
        name = f"blender-{BLENDER_VERSION}-macos-{'arm64' if arch == 'aarch64' else 'x64'}.dmg"
    else:
        raise RuntimeFail("RUNTIME_UNSUPPORTED_PLATFORM", f"portable Blender for {system} {arch}")
    if name not in BLENDER_SHA256:
        raise RuntimeFail("RUNTIME_UNSUPPORTED_PLATFORM", name)
    return name


def _unpack_blender_dmg(dmg: Path, tmp: Path, dest: Path) -> None:
    """macOS: attach the dmg read-only (no Finder window), copy Blender.app out, detach."""
    mnt = tmp / "mnt"
    mnt.mkdir()
    rc, out = _run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mnt, dmg], 600)
    if rc != 0:
        raise RuntimeFail("BLENDER_MISSING", "hdiutil attach: " + _last(out))
    try:
        app = mnt / "Blender.app"
        if not app.is_dir():
            raise RuntimeFail("BLENDER_MISSING", "no Blender.app in the dmg")
        stage = tmp / "x" / dest.name
        stage.mkdir(parents=True)
        rc, out = _run(["cp", "-R", app, stage / "Blender.app"], 1200)
        if rc != 0:
            raise RuntimeFail("BLENDER_MISSING", "copy: " + _last(out))
    finally:
        _run(["hdiutil", "detach", "-force", mnt], 120)
    _run(["xattr", "-dr", "com.apple.quarantine", stage], 120)   # downloaded by us, checksum checked
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(stage, dest)


def ensure_blender(minimum: tuple = BLENDER_MIN, base: Optional[Path] = None, install: bool = True) -> dict:
    base = base or root()
    oldest = None
    for exe in blender_candidates(base):     # any Blender new enough: the system's, sampleproject_BLENDER or ours
        ver = blender_version(exe)
        if ver and ver[:2] >= minimum[:2]:
            return {"path": exe, "version": ".".join(map(str, ver))}
        oldest = oldest or ver
    if not install:
        raise RuntimeFail("BLENDER_TOO_OLD" if oldest else "BLENDER_MISSING", f"found {oldest}" if oldest else "")
    name = blender_asset()
    mm = ".".join(BLENDER_VERSION.split(".")[:2])
    dest = base / "blender" / name.replace(".tar.xz", "").replace(".dmg", "")
    exe = dest / ("blender" if name.endswith(".tar.xz") else MAC_BLENDER)
    require_root(base)
    with Lock(base, "blender"):
        if not exe.exists():
            with tempfile.TemporaryDirectory(dir=base) as tmp:
                got_file = download(BLENDER_URL.format(mm=mm, name=name), Path(tmp) / name, BLENDER_SHA256[name])
                if name.endswith(".dmg"):
                    _unpack_blender_dmg(got_file, Path(tmp), dest)
                else:
                    out_dir = Path(tmp) / "x"
                    out_dir.mkdir()
                    rc, out = _run(["tar", "-xJf", got_file, "-C", out_dir], 900)
                    got = out_dir / dest.name
                    if rc != 0 or not (got / "blender").exists():
                        raise RuntimeFail("BLENDER_MISSING", "unpack: " + _last(out))
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(got, dest)
    ver = blender_version(str(exe))
    if not ver:
        raise RuntimeFail("BLENDER_MISSING", "the installed Blender does not start")
    return {"path": str(exe), "version": ".".join(map(str, ver))}


RENDER_SCRIPT = """
import bpy, sys
s = bpy.context.scene
s.render.engine = 'CYCLES'
s.cycles.device = 'CPU'
s.cycles.samples = 4
s.render.resolution_x = s.render.resolution_y = 64
s.render.resolution_percentage = 100
s.render.image_settings.file_format = 'PNG'
s.render.filepath = sys.argv[sys.argv.index('--') + 1]
bpy.ops.render.render(write_still=True)
print('AR_RENDER_OK')
"""


def blender_render(exe: str, timeout: float = 300) -> dict:
    """The default scene (cube, light, camera), Cycles CPU, 64x64, 4 samples. -> {ok, code, seconds}."""
    with tempfile.TemporaryDirectory() as tmp:
        out_png = Path(tmp) / "render.png"
        start = time.monotonic()
        rc, out = _run([exe, "-b", "--factory-startup", "-noaudio", "--python-expr", RENDER_SCRIPT, "--", out_png],
                       timeout, clean_env({"HOME": tmp}))
        secs = round(time.monotonic() - start, 2)
        ok = rc == 0 and "AR_RENDER_OK" in out and out_png.is_file() and out_png.stat().st_size > 0
        return {"ok": ok, "code": None if ok else "BLENDER_RENDER_FAILED", "seconds": secs,
                "detail": "" if ok else _last(out)}


# ---------------------------------------------------------------- age, tesseract, whisper model

def find_age(base: Optional[Path] = None) -> Optional[str]:
    for b in search_roots(base or root()):
        p = b / "bin/age"
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return shutil.which("age")


def ensure_age(base: Optional[Path] = None, install: bool = True) -> dict:
    base = base or root()
    exe = find_age(base)
    if not exe and install:
        system = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system())
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(_arch())
        if not (system and arch):
            raise RuntimeFail("RUNTIME_UNSUPPORTED_PLATFORM", "age")
        version = AGE_VERSION
        name = f"age-{version}-{system}-{arch}.tar.gz"
        require_root(base)
        with Lock(base, "age"):
            try:   # GitHub publishes each release asset's sha256 ("digest") with the release
                assets = json.loads(fetch(AGE_API.format(tag=version))).get("assets") or []
                asset = next(a for a in assets if a.get("name") == name)
                digest = str(asset.get("digest") or "")
            except Exception:
                raise RuntimeFail("RUNTIME_DOWNLOAD_FAILED", "age release") from None
            if not digest.startswith("sha256:"):
                raise RuntimeFail("RUNTIME_DOWNLOAD_FAILED", "age checksum not published")
            with tempfile.TemporaryDirectory(dir=base) as tmp:
                tar = download(asset["browser_download_url"], Path(tmp) / name, digest.split(":", 1)[1])
                rc, out = _run(["tar", "-xzf", tar, "-C", tmp], 120)
                got = Path(tmp) / "age/age"
                if rc != 0 or not got.exists():
                    raise RuntimeFail("AGE_MISSING", _last(out))
                (base / "bin").mkdir(parents=True, exist_ok=True)
                os.replace(got, base / "bin/age")
                (base / "bin/age").chmod(0o755)
        exe = str(base / "bin/age")
    if not exe:
        raise RuntimeFail("AGE_MISSING")
    rc, out = _run([exe, "--version"], 30)
    if rc != 0:
        raise RuntimeFail("AGE_MISSING", _last(out))
    return {"path": exe, "version": out.strip()[:40]}


def tesseract_candidates(base: Optional[Path] = None) -> list[str]:
    """Ours first (<root>/bin/tesseract), then PATH, then Homebrew's (a launchd worker's PATH may not have it)."""
    cands = [str(b / "bin/tesseract") for b in search_roots(base or root())]
    cands += [shutil.which("tesseract"), "/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"]
    seen, out = set(), []
    for c in cands:
        if c and c not in seen and Path(c).is_file() and os.access(c, os.X_OK):
            seen.add(c)
            out.append(c)
    return out


def check_tesseract(base: Optional[Path] = None) -> dict:
    """A tesseract with eng + chi_sim. -> {path} or TESSERACT_MISSING (what is missing in the detail)."""
    detail = "not installed"
    for exe in tesseract_candidates(base):
        rc, out = _run([exe, "--list-langs"], 30)
        missing = [lang for lang in TESSERACT_LANGS if lang not in out.split()]
        if rc == 0 and not missing:
            return {"path": exe}
        detail = f"{exe}: languages missing: " + ",".join(missing) if rc == 0 else f"{exe}: {_last(out)}"
    raise RuntimeFail("TESSERACT_MISSING", detail)


def find_brew() -> Optional[str]:
    for c in (shutil.which("brew"), "/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return None


def sudo_ok() -> bool:
    """Password-less sudo (sudo -n never asks: no prompt can hang the worker)."""
    sudo = shutil.which("sudo")
    return bool(sudo) and _run([sudo, "-n", "true"], 15)[0] == 0


def micromamba_asset() -> str:
    system = {"Linux": "linux", "Darwin": "osx"}.get(platform.system())
    arch = {"x86_64": "64", "aarch64": "aarch64" if system == "linux" else "arm64"}.get(_arch())
    name = f"micromamba-{system}-{arch}"
    if not (system and arch) or name not in MICROMAMBA_SHA256:
        raise RuntimeFail("RUNTIME_UNSUPPORTED_PLATFORM", f"micromamba for {platform.system()} {_arch()}")
    return name


def sha256_file(path: Path) -> Optional[str]:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def ensure_micromamba(base: Path) -> str:
    exe = base / "bin/micromamba"
    if exe.is_file() and os.access(exe, os.X_OK):
        return str(exe)
    name = micromamba_asset()
    require_root(base)
    with Lock(base, "micromamba"):
        if not exe.is_file():
            download(MICROMAMBA_URL.format(name=name), base / "bin" / (name + ".dl"), MICROMAMBA_SHA256[name])
            os.replace(base / "bin" / (name + ".dl"), exe)
            exe.chmod(0o755)
    return str(exe)


def _tesseract_brew(brew: str) -> tuple[bool, str]:
    env = clean_env({"HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_INSTALL_CLEANUP": "1",
                     "HOMEBREW_NO_ENV_HINTS": "1", "NONINTERACTIVE": "1"})
    env["PATH"] = str(Path(brew).parent) + ":" + env.get("PATH", "")
    rc, out = _run([brew, "install", *BREW_TESSERACT], 3600, env)
    return rc == 0, f"brew install exit {rc}: {_last(out)}"


def _apt_install(packages: tuple) -> tuple[bool, str]:
    cmd = ["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
    rc, out = _run(cmd + ["install", "-y", "--no-install-recommends", *packages], 1800)
    if rc != 0:   # a stale package list: update once, then try again
        _run(cmd + ["update"], 600)
        rc, out = _run(cmd + ["install", "-y", "--no-install-recommends", *packages], 1800)
    return rc == 0, f"apt-get install exit {rc}: {_last(out)}"


def _tesseract_apt() -> tuple[bool, str]:
    return _apt_install(APT_TESSERACT)


def _tesseract_conda(base: Path) -> tuple[bool, str]:
    """conda-forge tesseract into <root>/tesseract (micromamba, user space), tessdata_fast eng + chi_sim beside
    it, <root>/bin/tesseract a launcher of it (only that program goes on a task's PATH)."""
    mm = ensure_micromamba(base)
    prefix = base / "tesseract"
    with Lock(base, "tesseract"):
        if not (prefix / ".ready").exists():
            shutil.rmtree(prefix, ignore_errors=True)   # conda writes its prefix into files: install in place
            env = clean_env({"MAMBA_ROOT_PREFIX": str(base / "mamba"), "MAMBA_NO_BANNER": "1"})
            rc, out = _run([mm, "create", "-y", "-q", "--no-rc", "-p", prefix, "--override-channels", "-c", "conda-forge",
                            TESSERACT_CONDA], 3600, env)
            if rc != 0 or not (prefix / "bin/tesseract").exists():
                shutil.rmtree(prefix, ignore_errors=True)
                return False, f"micromamba create exit {rc}: {_last(out)}"
            (prefix / ".ready").write_text(TESSERACT_CONDA)
            shutil.rmtree(base / "mamba", ignore_errors=True)   # package + repodata cache (~700 MB): not needed
            keep = {*TESSERACT_LANGS, "chi_sim_vert", "osd"}   # conda-forge ships ~125 languages (~450 MB)
            for f in (prefix / "share/tessdata").glob("*.traineddata"):
                if f.name[:-len(".traineddata")] not in keep:
                    f.unlink(missing_ok=True)
        tessdata = prefix / "share/tessdata"
        tessdata.mkdir(parents=True, exist_ok=True)
        for lang in TESSERACT_LANGS:
            f = tessdata / f"{lang}.traineddata"
            if not f.exists():   # conda-forge's build usually has them; only a missing one is fetched
                download(TESSDATA_URL.format(lang=lang), f, TESSDATA_SHA256[lang])
        # a two-line launcher, not a symlink: the conda build finds its libraries next to its real path
        link = base / "bin/tesseract"
        link.parent.mkdir(parents=True, exist_ok=True)
        tmp_link = link.with_name(".tesseract.new")
        tmp_link.write_text(f'#!/bin/sh\nexec "{prefix / "bin/tesseract"}" "$@"\n')
        tmp_link.chmod(0o755)
        os.replace(tmp_link, link)
    return True, ""


def ensure_tesseract(base: Optional[Path] = None, install: bool = True) -> dict:
    """tesseract with eng + chi_sim. macOS: Homebrew when there is one (tesseract + tesseract-lang); Linux: apt-get
    when sudo needs no password; otherwise (and when those fail) conda-forge's build into the tools directory."""
    base = base or root()
    try:
        return check_tesseract(base)
    except RuntimeFail:
        if not install:
            raise
    tried = []
    system = platform.system()
    brew = find_brew() if system == "Darwin" else None
    if brew:
        ok, why = _tesseract_brew(brew)
        tried.append(why)
    elif system == "Linux" and shutil.which("apt-get") and sudo_ok():
        ok, why = _tesseract_apt()
        tried.append(why)
    if tried:
        try:
            return check_tesseract(base) | {"via": "brew" if brew else "apt-get"}
        except RuntimeFail:
            pass
    require_root(base)
    ok, why = _tesseract_conda(base)
    if not ok:
        tried.append(why)
        raise RuntimeFail("TESSERACT_INSTALL_FAILED", " | ".join(tried)[-240:])
    return check_tesseract(base) | {"via": "conda-forge"}


GGML_MAGIC = (b"lggm", b"ggml", b"lmgg", b"GGUF", b"FUGG")


def whisper_model_ok(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) in GGML_MAGIC and path.stat().st_size > 1_000_000
    except OSError:
        return False


def model_cache(base: Path) -> Path:
    """Where the worker puts the whisper model: AGENT_RUNTIME_MODEL_DIR, else <tools>/models (on the
    work disk, not the system disk)."""
    if base == root() and os.environ.get("AGENT_RUNTIME_MODEL_DIR"):
        return Path(os.environ["AGENT_RUNTIME_MODEL_DIR"]).expanduser()
    return base / "models"


def legacy_model() -> Path:
    return Path.home() / ".local/share/sampleproject/models/ggml-base.bin"   # the engine cache older workers filled


def fetch_models_on() -> bool:
    """the whisper model is fetched by default (AGENT_RUNTIME_FETCH_MODELS=0 turns that off)."""
    return (os.environ.get("AGENT_RUNTIME_FETCH_MODELS") or "1").strip().lower() not in ("0", "false", "off", "no")


def ensure_whisper_model(base: Optional[Path] = None, install: bool = False) -> dict:
    """VOICEOVER_WHISPER_MODEL (the engine's own setting), the worker's model directory (model_cache) or the old
    engine cache. Installing downloads ggml-base.bin from the URL the engine's own build uses (Hugging Face
    ggerganov/whisper.cpp), checks its size and sha256 and puts it into the tools directory on the work disk."""
    base = base or root()
    dest = model_cache(base) / "ggml-base.bin"
    olds = [legacy_model()] if base == root() else []
    for p in (os.environ.get("VOICEOVER_WHISPER_MODEL"), dest, base / "models/ggml-base.bin", *olds):
        if p and whisper_model_ok(Path(p)) and (Path(p) != dest or not install or dest.stat().st_size == WHISPER_SIZE):
            return {"path": str(p)}       # ours must be the whole file when we may fetch it again
    if not install:
        raise RuntimeFail("WHISPER_MODEL_MISSING")
    require_root(base)
    require_root(dest.parent)
    free = free_bytes(dest.parent)
    if free is not None and free < WHISPER_SIZE * 2:
        raise RuntimeFail("TOOLS_DISK_FULL", f"{dest.parent}: {free // 2**20} MB free, need {WHISPER_SIZE * 2 // 2**20} MB",
                          path=dest.parent)
    with Lock(dest.parent, "models"):
        if dest.exists() and (not whisper_model_ok(dest) or dest.stat().st_size != WHISPER_SIZE):
            dest.unlink(missing_ok=True)          # a cut or foreign file: never checked again, fetched again
        if not whisper_model_ok(dest):
            download(WHISPER_URL, dest, WHISPER_SHA256)
            if dest.stat().st_size != WHISPER_SIZE:
                dest.unlink(missing_ok=True)
                raise RuntimeFail("RUNTIME_CHECKSUM_MISMATCH", "ggml-base.bin: size")
        if not whisper_model_ok(dest):
            dest.unlink(missing_ok=True)
            raise RuntimeFail("WHISPER_MODEL_MISSING", "downloaded file is not a ggml model")
    return {"path": str(dest)}


# ---------------------------------------------------------------- one repository, all of it

def _item(fn, *a, **kw) -> dict:
    guard_checkpoint.get()()
    start = time.monotonic()
    try:
        out = fn(*a, **kw) or {}
        return {"ok": True, "code": None, **out, "check_s": round(time.monotonic() - start, 1)}
    except RuntimeFail as e:
        out = {"ok": False, "code": e.code, "detail": str(e)[:240], "check_s": round(time.monotonic() - start, 1)}
        return out | ({"path": e.path} if e.path else {}) | e.extra
    except PermissionError as e:   # a write refused somewhere under the tools directory
        where = e.filename if isinstance(getattr(e, "filename", None), str) else None
        return {"ok": False, "code": "TOOLS_DIR_NO_PERMISSION", "detail": f"{where or ''}: PermissionError"[:240],
                **({"path": str(Path(where).parent)} if where else {})}
    except Exception as e:   # a bug here must not stop the worker: reported like any other failure
        return {"ok": False, "code": "RUNTIME_ERROR", "detail": type(e).__name__}


def check_repo(repo: str, mirror: Optional[Path], base: Optional[Path] = None, install: Optional[bool] = None,
               say: Callable[[str], None] = lambda _: None, read=None, only: Optional[set] = None) -> dict:
    """Everything `repo` needs on this machine, installed where allowed. -> {item: {ok, code, ...}}.
    only: just these items (the background installer does one at a time; the Python the engine needs is then
    looked for, not installed)."""
    base = base or root()
    install = provision_on() if install is None else install
    want = lambda item: only is None or item in only   # noqa: E731
    if read is None:
        if not mirror_ready(mirror):   # absent, or made but not fetched yet: nothing to judge the repository by
            return {item: {"ok": False, "code": "MIRROR_MISSING"} for item in (["python"] if only is None else only)}
        ref = default_ref(mirror)
        read = mirror_reader(mirror, ref)
    else:
        ref = "HEAD"
    prof = profile(read)
    out: dict = {"profile": {k: prof[k] for k in ("python", "engine", "dev_env", "tools")}}
    need = prof["python"] or 0
    if want("python") or (want("engine") and prof["engine"]):
        say(f"{repo}: python >= 3.{need}" if need else f"{repo}: python (any)")
        py_install = install and want("python")
        out["python"] = _item(lambda: (lambda p: {"path": p, "version": ".".join(map(str, python_version(p) or ()))})(
            ensure_python(need, base, py_install) if need else find_python(0, base) or shutil.which("python3")))
    if prof["engine"] and want("engine"):
        say(f"{repo}: engine environment")
        if out["python"]["ok"] and mirror:
            with tempfile.TemporaryDirectory() as tmp:
                # the real path. On macOS $TMPDIR is /var/folders/... = /private/var/folders/...; the
                # requirements reader compares against the checkout's real path, so a symlinked spelling made
                # every file look outside it (ENV_BUILD_FAILED engine/requirements.txt: REQ_OUTSIDE_REPO).
                tree = Path(os.path.realpath(tmp))

                def engine():
                    # the files the requirements name with -r / -c (same repository only) come out with them
                    files = req_closure(read, prof["env_files"])
                    export(mirror, tree, ["engine/sampleproject_engine", "engine/pyproject.toml", "contracts", *files], ref)
                    env = ensure_env(repo, tree, prof["env_files"], out["python"]["path"], base, install)
                    say(f"{repo}: engine preflight")
                    pre = engine_preflight(env["python"], tree)
                    if not pre["ok"]:
                        raise RuntimeFail(pre["code"], pre["detail"])
                    return {"env": env["dir"], "preflight_s": pre["seconds"]}
                out["engine"] = _item(engine)
        else:
            out["engine"] = {"ok": False, "code": "PYTHON_MISSING" if not out["python"]["ok"] else "MIRROR_MISSING"}
    if only is not None and "python" not in only:
        out.pop("python", None)
    tools = prof["tools"]
    if "blender" in tools and want("blender"):
        say(f"{repo}: Blender")
        minimum = tuple(int(x) for x in (tools["blender"] or "%d.%d" % BLENDER_MIN).split(".")[:2])

        def blender():
            b = ensure_blender(minimum, base, install)
            say(f"{repo}: Blender minimal render")
            r = blender_render(b["path"])
            if not r["ok"]:
                raise RuntimeFail(r["code"], r["detail"])
            return b | {"render_s": r["seconds"]}
        out["blender"] = _item(blender)
    if "age" in tools and want("age"):
        out["age"] = _item(ensure_age, base, install)
    if "tesseract" in tools and want("tesseract"):
        out["tesseract"] = _item(ensure_tesseract, base, install)
    if "whisper_model" in tools and want("whisper_model"):
        out["whisper_model"] = _item(ensure_whisper_model, base, install and fetch_models_on())
    for v in out.values():     # the manual steps name the tools directory
        if isinstance(v, dict) and v.get("ok") is False and "code" in v:
            v.setdefault("tools", str(base))
    return out


REQ_REF = re.compile(r"^\s*(?:-r|--requirement|-c|--constraint)(?:\s+|=)(\S+)\s*(?:#.*)?$")


def req_closure(read: Callable[[str], Optional[bytes]], files: list[str], limit: int = 20) -> list[str]:
    """`files` and every file they name with -r / -c, recursively: paths in the same repository only
    (no absolute path, no URL, nothing that leaves the repository), and only files that exist. The export takes
    them all, so a requirements file may include one from another directory of the repository; anything outside
    still fails in deps.read_requirements (REQ_OUTSIDE_REPO), as before."""
    out, todo = [], list(files)
    while todo and len(out) < limit:
        f = todo.pop(0)
        if f in out:
            continue
        out.append(f)
        for line in (read(f) or b"").decode("utf-8", "replace").splitlines():
            m = REQ_REF.match(line)
            if not m or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", m.group(1)) or m.group(1).startswith(("/", "~")):
                continue
            ref = os.path.normpath(os.path.join(os.path.dirname(f), m.group(1)))
            if ref.startswith("..") or os.path.isabs(ref) or ref in out or ref in todo:
                continue
            if read(ref) is not None:
                todo.append(ref)
    return out


# ---------------------------------------------------------------- repairs before a new try

def _rm(p: Path, done: list) -> None:
    try:
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)
        else:
            return
        done.append(str(p))
    except OSError:
        pass


def repair_clean_downloads(base: Path, **_) -> list[str]:
    """Half-written downloads (*.part, *.dl), temporary directories of interrupted installs (tmp* under the
    tools directory), a micromamba binary that is not the pinned file and a whisper model that is cut or foreign."""
    done: list[str] = []
    if not base.is_dir():
        return done
    for d in (base, base / "bin", base / "models", base / "blender"):
        if d.is_dir():
            for p in d.iterdir():
                if p.name.endswith((".part", ".dl")) or ".dl." in p.name or (d == base and p.is_dir() and p.name.startswith("tmp")):
                    _rm(p, done)
    mm = base / "bin/micromamba"
    if mm.is_file():
        try:
            if sha256_file(mm) != MICROMAMBA_SHA256.get(micromamba_asset()):
                _rm(mm, done)
        except RuntimeFail:
            pass
    model = model_cache(base) / "ggml-base.bin"
    if model.exists() and (not whisper_model_ok(model) or model.stat().st_size != WHISPER_SIZE):
        _rm(model, done)
    return done


def repair_rebuild_env(base: Path, **_) -> list[str]:
    """Environments that were not finished (no .ready) and leftover link files, then the download leftovers."""
    done = repair_clean_downloads(base)
    envs = base / "envs"
    if envs.is_dir():
        for p in envs.iterdir():
            if p.name.startswith(".") and p.name.endswith(".new"):
                _rm(p, done)
            elif p.is_dir() and not p.is_symlink() and not (p / ".ready").exists():
                _rm(p, done)
    return done


def repair_rebuild_tesseract(base: Path, **_) -> list[str]:
    done = repair_clean_downloads(base)
    if (base / "tesseract").is_dir() and not (base / "tesseract/.ready").exists():
        _rm(base / "tesseract", done)
    _rm(base / "mamba", done)
    return done


def repair_user_tools_dir(base: Path, **_) -> list[str]:
    alt = make_user_root()
    return [f"tools -> {alt}"]


IMAGE_EXT = (".sparsebundle", ".sparseimage", ".dmg")
IMAGE_DEPTH = 3
IMAGE_SCAN_MAX = 20000


def find_volume_image(name: str, skip: Optional[Path] = None) -> Optional[Path]:
    """<name>.sparsebundle / .sparseimage / .dmg on a mounted volume, at most IMAGE_DEPTH directories down."""
    seen = 0
    try:
        vols = sorted(v for v in VOLUMES.iterdir() if v.is_dir() and v != skip and _mounted(v))
    except OSError:
        return None
    for vol in vols:
        stack = [(vol, 0)]
        while stack:
            d, depth = stack.pop(0)
            try:
                entries = sorted(d.iterdir())
            except OSError:
                continue
            for e in entries:
                seen += 1
                if seen > IMAGE_SCAN_MAX:
                    return None
                if e.name in (name + x for x in IMAGE_EXT):
                    return e
                if depth + 1 < IMAGE_DEPTH and e.is_dir() and not e.is_symlink() and not e.name.startswith(".") \
                        and not e.name.endswith(IMAGE_EXT):
                    stack.append((e, depth + 1))
    return None


def repair_attach_volume(base: Path, path: Optional[str] = None, volume: Optional[str] = None, **_) -> list[str]:
    """TOOLS_DIR_UNAVAILABLE: the volume the tools (or models) live on is not mounted. macOS: find a disk image of
    that name on a mounted volume and attach it (hdiutil, no password asked: an encrypted image goes to a person).
    Never makes the mount point, never falls back to the system disk. -> what it did; RuntimeFail otherwise
    (extra.manual_now: trying again cannot help)."""
    mp = Path(path) if path else missing_volume(base)
    if mp is None:
        return []
    mp = volume_of(mp) or mp
    if _mounted(mp):
        return [f"{mp} is mounted"]
    name = volume or mp.name
    if platform.system() != "Darwin":
        raise volume_fail(mp, why="no_auto", manual_now=True)
    image = find_volume_image(name, skip=mp)
    if image is None:
        raise volume_fail(mp, why="image_not_found", manual_now=True)
    rc, out = _run(["hdiutil", "isencrypted", image], 60)
    if rc == 0 and re.search(r"encrypted:\s*YES", out, re.I):
        raise volume_fail(mp, why="encrypted", manual_now=True, image=str(image))
    rc, out = _run(["hdiutil", "attach", image], 300)
    if rc != 0:
        raise RuntimeFail("TOOLS_DIR_UNAVAILABLE", f"{name}: hdiutil attach: {_last(out)}"[:240], path=mp,
                          extra={"volume": name, "image": str(image), "why": "attach_failed"})
    if not _mounted(mp):
        raise RuntimeFail("TOOLS_DIR_UNAVAILABLE", f"{image.name} attached, {mp} not there", path=mp,
                          extra={"volume": name, "image": str(image), "why": "attach_failed"})
    return [f"attached {image} -> {mp}"]


REPAIRS: dict[str, Callable[..., list]] = {
    "attach_volume": repair_attach_volume,
    "clean_downloads": repair_clean_downloads,
    "rebuild_env": repair_rebuild_env,
    "rebuild_tesseract": repair_rebuild_tesseract,
    "user_tools_dir": repair_user_tools_dir,
}


def repair(action: Optional[str], base: Optional[Path] = None, **ctx) -> list[str]:
    """Run one registered repair (common/autofix.FIXES[code]["repair"]). ctx: what the failure named (path,
    volume). -> what it removed / made / attached."""
    fn = REPAIRS.get(action or "")
    return fn(base or root(), **{k: v for k, v in ctx.items() if v}) if fn else []


PATH_PREPEND = "AR_PATH_PREPEND"   # task_env key: directories the worker puts in front of the task's PATH


def task_env(base: Optional[Path] = None) -> dict:
    """For the agent of a task: where the portable Blender is (sampleproject_BLENDER, as the engine reads it), the
    Python uv installed (sampleproject_DEV_PYTHON / sampleproject_PYTHON for tools/dev_env.py and engine/install.sh) and, under
    PATH_PREPEND, the directory of a tesseract the task's PATH would not find (ours, or Homebrew's)."""
    base = base or root()
    out = {}
    try:
        out["VOICEOVER_WHISPER_MODEL"] = ensure_whisper_model(base, install=False)["path"]
    except RuntimeFail:
        pass
    if not os.environ.get("sampleproject_BLENDER"):
        b = next(iter(portable_blenders(base)), None)
        if b:
            out["sampleproject_BLENDER"] = str(b)
    py = next(iter(managed_pythons(base)), None)
    if py:
        out.setdefault("sampleproject_DEV_PYTHON", str(py))
        out.setdefault("sampleproject_PYTHON", str(py))
    tess = next(iter(tesseract_candidates(base)), None)
    if tess and shutil.which("tesseract") != tess:
        out[PATH_PREPEND] = str(Path(tess).parent)
    return out


def apply_path_prepend(env: dict) -> dict:
    """env with PATH_PREPEND folded into PATH (the task's PATH so far, else the worker's)."""
    extra = env.pop(PATH_PREPEND, None)
    if extra:
        env["PATH"] = extra + os.pathsep + (env.get("PATH") or os.environ.get("PATH", ""))
    return env
