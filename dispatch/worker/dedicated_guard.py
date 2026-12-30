"""Local boundaries for the dedicated sweep. No cleanup target comes from a network request."""
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from common import dedicated as words
from worker import clean_policy, deep_cleanup, homecache, runtime

CACHE = {".cache", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".parcel-cache"}
GENERATED = CACHE | {"build", "dist", "target", "node_modules", "tmp", "temp", ".tmp"}
CONTAINERS = {".cache", "Downloads", "Movies", "Videos", "Documents", "Desktop", "Pictures", "Music",
              "下载", "影片", "文稿", "桌面", "图片", "音乐", "Projects", "projects"}
PRIVATE = {".gemini", ".claude", ".codex", ".ssh", ".gnupg", ".config", ".local", ".kube", ".docker",
           ".state", ".sampleproject", ".roan", ".sampleproject-cleanup", ".gitconfig", ".git-credentials", ".gitmodules",
           "rustdesk", "networkmanager", "systemd", "launchagents", "launchdaemons", "autostart", "keyrings",
           "applications", "library", "资源库", "snap", "flatpak", "agent-runtime", "agent-runtime-backups",
           "agent-runtime-work", "agent-runtime-worker", ".mirrors", ".spares", ".envs",
           ".mozilla", ".dbus", ".pki", ".xauthority", "site-packages", "dist-packages", "pyvenv.cfg",
           "bin", "sbin", "opt", "usr", "etc", "system", "programs", "software", "anaconda3", "miniconda3",
           "conda-meta", ".rustup", ".cargo", ".nvm", ".pyenv", ".vscode", ".vscode-server", ".ollama",
           ".kde", ".gconf", ".gnome", ".xsession", ".xinitrc", ".xresources", ".bashrc", ".zshrc",
           ".profile", ".bash_profile", ".hg", ".svn", ".netrc", "known_hosts",
           "authorized_keys", "sshd_config", "ssh_config", "resolv.conf",
           "claude", "codex", "gemini", ".ar", "sampleproject"}
# Sign-in and tunnel files of command-line tools: a service may need them again although no process holds them open.
PRIVATE |= {".cloudflared", ".wrangler", ".aws", ".azure", ".gcloud", ".oci", ".boto", ".s3cfg", ".mc", ".minio",
            ".rclone.conf", ".rclone", ".ngrok", ".ngrok2", ".tailscale", ".wireguard", ".vercel", ".netlify", ".fly",
            ".railway", ".supabase", ".terraform.d", ".password-store", ".pypirc",
            ".pgpass", ".my.cnf", ".gem", ".huggingface", ".kaggle", ".gh", ".stripe"}
# Checked on loose files only: source trees mention these words in code and tests.
CREDENTIAL = re.compile(rb'"(?:TunnelSecret|private_key|client_secret|refresh_token|SecretAccessKey|secret_access_key)"\s*:'
                        rb'|_authToken\s*=', re.I)
KEY = re.compile(r"(?:^|[._-])(?:keys?|keystore|tokens?|cookies?|passwd|service[_-]?account)(?:$|[._-])"
                 r"|\.(?:ppk|pub|kdbx|gpg|asc|ovpn|p8|crt|cer|der|keychain|keychain-db)$|^\.env", re.I)
SOFTWARE = (".app", ".appimage", ".desktop", ".service", ".timer", ".plist", ".socket", ".dylib", ".exe",
            ".network", ".nmconnection", ".mobileconfig", ".appdir")
CRONTAB = Path("/etc/crontab")
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Retain(Exception):
    """Only fixed vocabulary goes in the receipt."""


def secret(name):
    return bool(clean_policy.SECRET.search(name) or KEY.search(name))


def credential(block):
    return clean_policy.PRIVATE.search(block) or b"-----BEGIN PGP PRIVATE KEY" in block


def mounts():
    """Include same-device bind mounts, invisible to ismount(). Never descend to discover one."""
    if sys.platform.startswith("linux"):
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
        return {Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4])) for line in lines}
    if sys.platform == "darwin":
        data = subprocess.check_output(["/sbin/mount"], timeout=10, text=True)
        return {Path(line.split(" on ", 1)[1].rsplit(" (", 1)[0]) for line in data.splitlines()}
    raise Retain(words.UNSAFE)


def service_roots(home, mac):
    if mac:
        return [home / "Library/LaunchAgents", Path("/Library/LaunchAgents"), Path("/Library/LaunchDaemons")]
    roots = [home / ".config/systemd/user", home / ".local/share/systemd/user", home / ".config/autostart",
             Path("/etc/systemd/system"), Path("/etc/systemd/user"), Path("/usr/lib/systemd/system"),
             Path("/usr/lib/systemd/user"), Path("/run/systemd/system"), Path("/etc/cron.d"),
             Path("/etc/cron.daily"), Path("/etc/cron.hourly"), Path("/etc/cron.weekly"), Path("/etc/cron.monthly")]
    for variable in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
        base = Path(os.getenv(variable) or "")
        if base.is_absolute() and ".." not in base.parts:
            roots.append(base / "systemd/user")
            if variable == "XDG_RUNTIME_DIR":
                roots.append(base / "systemd/transient")
    return list(dict.fromkeys(roots))


def scheduled(home, mac):
    """Read service definitions as data, including inactive units, drop-ins and user crontabs."""
    entries = []
    for base in service_roots(home, mac):
        if not base.exists():
            continue
        if base.is_relative_to(home) and base.resolve() != base:
            raise Retain(words.UNSAFE)
        for parent, dirs, files in os.walk(base, onerror=deep_cleanup.raise_error):
            for name in dirs:
                p = Path(parent, name)
                if p.is_symlink():
                    entries.append(str(p.resolve()))
            for name in files:
                p = Path(parent, name)
                if p.is_symlink():
                    # A linked service can reside in a project in the home directory.
                    entries.append(str(p.resolve()))
                    continue
                if not p.is_file() or p.stat().st_size > 1 << 20:
                    raise Retain(words.UNSAFE)
                data = p.read_bytes()
                entries.append(str(plistlib.loads(data)) if data.startswith(b"bplist") else os.fsdecode(data))
    if CRONTAB.is_file():
        entries.append(CRONTAB.read_text(errors="replace"))
    if cron := shutil.which("crontab"):
        result = subprocess.run([cron, "-l"], capture_output=True, env={**os.environ, "LC_ALL": "C"}, timeout=10)
        if result.returncode and b"no crontab" not in result.stderr.lower():
            raise Retain(words.UNSAFE)
        entries.append(os.fsdecode(result.stdout))
    text = "\n".join(entries).replace("\\ ", " ").replace("\\x20", " ")
    for alias in ("~/", "%h/", "$HOME/", "${HOME}/"):
        text = text.replace(alias, str(home) + "/")
    return text


def stamp(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns, info.st_mtime_ns


@contextmanager
def opened_dir(path):
    """Open every component from / with O_NOFOLLOW, including the parent of a single file."""
    fd = os.open("/", DIRECTORY)
    try:
        for name in path.parts[1:]:
            child = os.open(name, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


class Scope:
    def __init__(self, home, work, state, busy, *, mac=None):
        self.home, self.work, self.busy = home, work, busy
        self.mac = deep_cleanup.MAC if mac is None else mac
        self.device = deep_cleanup.VOLUME.stat().st_dev
        self.policy = clean_policy.Policy(work)
        self.policy.sizes.storage = state / "storage.json"
        self.reserved = [work, state, homecache.install_dir(), runtime.primary_root(), *self.policy.roots]
        self.reserved.extend(Path(entry) for entry in os.get_exec_path() if os.path.isabs(entry))
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_CLI_HOME", "AGENT_RUNTIME_ENV_FILE",
                    "AGENT_RUNTIME_STATE_DIR", "AGENT_RUNTIME_DEDICATED_ARCHIVE", "AGENT_RUNTIME_DB"):
            if os.environ.get(key):
                self.reserved.append(Path(os.environ[key]).expanduser().absolute())
        self.reserved.extend([p.resolve() for p in self.reserved if p.is_relative_to(home)])
        self.boundaries = mounts()
        self.check_base(home)
        if clean_policy.git_marker(home / ".git"):
            raise Retain(words.PROTECTED)
        self.tmp = Path(os.environ.get("AGENT_RUNTIME_CLEAN_TMP_ROOT") or deep_cleanup.TMP_ROOT)

    def check_base(self, base):
        if (not base.is_absolute() or ".." in base.parts or base == Path("/") or not self.boundaries
                or runtime.volume_of(base) or any(p in self.boundaries for p in (base, *base.parents) if p != Path("/"))
                or base.resolve(strict=True) != base or base.stat().st_dev != self.device or base.is_mount()):
            raise Retain(words.UNSAFE)

    def candidates(self, *, include_protected=False):
        for p in sorted(self.home.iterdir()):
            if not include_protected and p == self.work:
                continue  # Work and its receipt queue belong to the regular worker sweep.
            if self.mac and p.name not in CACHE:
                continue
            if p.name.startswith(".") and (p.name.lower() in PRIVATE or secret(p.name)):
                if include_protected:
                    yield p
                continue
            if p.name in CONTAINERS and not p.is_symlink() and p not in self.boundaries:
                try:
                    self.check_base(p)
                    if p.is_dir() and not clean_policy.git_marker(p / ".git"):
                        yield from sorted(p.iterdir())
                        continue
                except (OSError, Retain):
                    continue
            yield p
        if not self.mac and self.tmp.is_dir() and not deep_cleanup.tmp_visibility():
            try:
                self.check_base(self.tmp)
            except (Retain, OSError):
                return
            if self.tmp.is_relative_to(self.home) or self.home.is_relative_to(self.tmp):
                return
            for p in sorted(self.tmp.iterdir()):
                if p.name.startswith("tmp.") or p.name.endswith(".tmp"):
                    yield p

    def guard(self):
        return homecache.Guard(homecache.in_use_snapshot(), self.busy()), scheduled(self.home, self.mac)

    def idle(self, path, guard, strict=False):
        base = self.home if path.is_relative_to(self.home) else self.tmp
        if (not self.boundaries or path == base or not path.is_relative_to(base) or ".." in path.parts
                or self.mac and (base != self.home or path.relative_to(base).parts[0] not in CACHE)
                or base == self.tmp and (path.parent != base or not (
                    path.name.startswith("tmp.") or path.name.endswith(".tmp")))):
            raise Retain(words.UNSAFE)
        if (any(path.is_relative_to(p) or p.is_relative_to(path) for p in self.reserved)
                or any(self.policy.protected(p) for p in [path, *path.parents])):
            raise Retain(words.PROTECTED)
        if any(path.is_relative_to(p) or p.is_relative_to(path) for p in self.boundaries if p != Path("/")):
            raise Retain(words.UNSAFE)
        used, commands = guard
        if not used.ok:
            raise Retain(words.UNSAFE)
        ancestors = [p for p in path.parents if p != base and p.is_relative_to(base)]
        relative = re.escape(str(path.relative_to(base)))
        if (not used.allows(path, base) or str(path) in commands
                or base == self.home and re.search(r"(?<![\w/.-])(?:\./)?" + relative + r"(?=/|\s|$)", commands)
                or any(str(p) in used.used or str(p) in commands for p in ancestors)
                or strict and clean_policy.opened(path, strict=True, initial=self.policy.dry_run,
                                                     state_dir=self.policy.sizes.storage.parent)):
            raise Retain(words.BUSY)

    def inspect(self, path, *, allocated=None, metadata_only=False):
        """A bounded manifest of the whole candidate, including Git metadata. No symlinks, even internal."""
        entries, repos = {}, []
        size = newest = 0

        def visit(parent, p, git=False, generated=False):
            nonlocal size, newest
            info = os.stat(p.name, dir_fd=parent, follow_symlinks=False)
            directory = stat.S_ISDIR(info.st_mode)
            name = p.name.lower()
            if (len(entries) >= 250000 or info.st_uid != os.geteuid() or info.st_dev != self.device
                    or p in self.boundaries or not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
                    or any(ord(c) < 32 for c in name) or self.policy.protected(p)):
                raise Retain(words.UNSAFE)
            generated = generated or name in GENERATED
            if (name in PRIVATE or secret(name) or (name.startswith(".ar-") and name != ".ar-render")
                    or name.startswith(("rustdesk", "agent-runtime-", ".claude", ".codex", ".gemini"))
                    or name.endswith(SOFTWARE) or git and name in {"worktrees", "commondir", "alternates", "modules",
                                                                   "shallow", "lfs", "grafts", "replace"}
                    or git and clean_policy.git_lock(p.parts[p.parts.index(".git") + 1:])):
                raise Retain(words.PROTECTED)
            if name == ".git":
                if p == path or git or not directory and info.st_size:
                    raise Retain(words.PROTECTED)
                if directory:
                    repos.append(p.parent)
                    git = True
            if not git and not directory and not metadata_only:
                if info.st_mode & 0o111 and not generated and not any(p.is_relative_to(repo) for repo in repos):
                    raise Retain(words.PROTECTED)
                # A private key need not use a recognizable extension. Inspect the header locally,
                # including rebuildable files and one-off deletions without an archive.
                fd = os.open(p.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                try:
                    if stamp(os.fstat(fd)) != stamp(info):
                        raise Retain(words.CHANGED)
                    header = os.read(fd, 8192)
                finally:
                    os.close(fd)
                loose = not any(p.is_relative_to(repo) for repo in repos)
                if (credential(header) or loose and CREDENTIAL.search(header) or header.startswith((b"\x7fELF", b"\xcf\xfa\xed\xfe")) and not generated
                        or header.startswith(b"SQLite format 3") and p.suffix.lower() not in (".db", ".sqlite", ".sqlite3")):
                    raise Retain(words.PROTECTED)
            if allocated is not None and not directory:
                allocated[p] = info.st_blocks * 512
            entries[p] = stamp(info)
            size += info.st_size if not directory else 0
            newest = max(newest, info.st_mtime_ns)
            if directory:
                child = os.open(p.name, DIRECTORY, dir_fd=parent)
                try:
                    if stamp(os.fstat(child)) != entries[p]:
                        raise Retain(words.CHANGED)
                    names = os.listdir(child)
                    if "HEAD" in names and "objects" in names and not git:
                        raise Retain(words.PROTECTED)
                    for part in sorted(names, key=lambda n: n != ".git"):
                        visit(child, p / part, git, generated)
                    if stamp(os.fstat(child)) != entries[p]:
                        raise Retain(words.CHANGED)
                finally:
                    os.close(child)
        with opened_dir(path.parent) as fd:
            visit(fd, path)
        return entries, repos, size, max(0, newest // 10**9)

    def remove(self, path, entries, live):
        """Only unlink names in the verified manifest. Never sweep an unexpected child."""
        if self.policy.dry_run:
            raise Retain(words.STOPPED)
        children = {}
        for p in entries:
            children.setdefault(p.parent, []).append(p)

        from worker.cleanup import _add_removed

        def drop(parent, p):
            if not live():
                raise Retain(words.STOPPED)
            before = os.stat(p.name, dir_fd=parent, follow_symlinks=False)
            if stamp(before) != entries[p]:
                raise Retain(words.CHANGED)
            if stat.S_ISDIR(before.st_mode):
                child = os.open(p.name, DIRECTORY, dir_fd=parent)
                try:
                    if stamp(os.fstat(child)) != entries[p]:
                        raise Retain(words.CHANGED)
                    # Keep the Git object store until its checkout is gone.
                    for item in sorted(children.get(p, ()), key=lambda v: v.name == ".git"):
                        drop(child, item)
                finally:
                    os.close(child)
                if not os.path.samestat(before, os.stat(p.name, dir_fd=parent, follow_symlinks=False)):
                    raise Retain(words.CHANGED)
                if not live():
                    raise Retain(words.STOPPED)
                os.rmdir(p.name, dir_fd=parent)
            else:
                if not live():
                    raise Retain(words.STOPPED)
                os.unlink(p.name, dir_fd=parent)
            _add_removed(before)
        with opened_dir(path.parent) as fd:
            drop(fd, path)
