"""Read one byte on the work/cache volumes. Path discovery and all filesystem
operations run in the disposable reader. Only a volume label crosses its pipe."""
import fcntl
import json
import os
import re
import stat
import sys
from itertools import islice
from pathlib import Path

# A permission prompt or a dead drive never answers. A busy machine only answers late: with a load of 20 the reader
# itself needed 6.5 s to start, and 示例工位 was called faulty while nine tasks ran on it (2026-12-25).
READ_TIMEOUT = 30
SILENT_CHECKS = 2       # in a row, before a drive is named
MAX_CONFIG = 512 * 1024
SKIP = {"auth.json", "credentials.json", "credentials", ".env", ".ssh", ".aws", ".gnupg", "secrets"}


def volume(path):
    parts = path.parts
    # Some Macs expose the boot volume prefix before /Volumes.
    for parent in (path, *path.parents):
        if parent.parent.name == "Volumes":
            return parent.name[:64]
    for prefix in (("/", "mnt"), ("/", "media")):
        if parts[:2] == prefix and len(parts) > 2:
            return parts[2][:64]
    return "未知宗卷"


def announce(path):
    print(json.dumps({"volume": volume(path)}), flush=True)


def config_paths(text):
    def strings(item):
        if isinstance(item, dict):
            for key, value in item.items():
                if key.startswith(("~/", "/")):
                    yield key
                yield from strings(value)
        elif isinstance(item, list):
            for value in item:
                yield from strings(value)
        elif isinstance(item, str):
            yield item

    try:
        import tomllib
        paths = strings(tomllib.loads(text))
    except (ImportError, ValueError):
        paths = re.findall(r"""=\s*["']([^"'\n]+)["']""", text)
    for value in paths:
        path = value.removeprefix("file://")
        if path.startswith(("~/", "/")):
            yield Path(path).expanduser()


def sample(path, depth=0):
    """A bounded descent for otherwise empty roots, including marketplace directories."""
    try:
        mode = path.stat().st_mode
        if stat.S_ISREG(mode) or stat.S_ISFIFO(mode):
            return path
        if not stat.S_ISDIR(mode):
            return None
        for name in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json", "marketplace.json"):
            entry = path / name
            if entry.exists():
                return entry
        dirs = []
        with os.scandir(path) as entries:
            for entry in islice(entries, 64):
                if entry.name.lower() in SKIP or entry.is_symlink():
                    continue
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISFIFO(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_size <= 1 << 20):
                    return Path(entry.path)
                if stat.S_ISDIR(info.st_mode) and depth < 2 and len(dirs) < 4:
                    dirs.append(Path(entry.path))
        for folder in dirs:
            if found := sample(folder, depth + 1):
                return found
    except OSError:
        pass
    return None


def inspect(work):
    home = Path.home()
    # A read-only advisory lock also covers an overlapping worker generation.
    lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        codex = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser()
        config = codex / "config.toml"
        roots = [config, Path(work), home / ".cache", codex / "cache", codex / "plugins"]
        roots.extend(Path(os.environ[k]).expanduser() for k in ("XDG_CACHE_HOME", "UV_CACHE_DIR")
                     if os.environ.get(k))
        seen = set()
        for root in roots:
            try:
                announce(root)
                path = root.resolve()
                if path in seen or any(part.lower() in SKIP for part in path.parts):
                    continue
                seen.add(path)
                announce(path)
                target = sample(path)
                if target is None:
                    continue
                target = target.resolve()
                if (any(part.lower() in SKIP for part in target.parts)
                        or target.name.startswith((".env.", "id_rsa", "id_ed25519"))
                        or target.suffix in (".key", ".pem", ".p12")):
                    continue
                announce(target)
                with target.open("rb", buffering=0) as stream:
                    if root == config:
                        text = stream.read(MAX_CONFIG).decode(errors="replace")
                        roots.extend(islice(config_paths(text), 128))
                    else:
                        stream.read(1)
            except (OSError, ValueError, RuntimeError):
                continue
        return {}
    finally:
        os.close(lock)


_silent = 0


async def check(work):
    """'' the drives answer; a name: this one did not, twice running; None: nothing new to say."""
    global _silent
    from worker import probe_process
    result = await probe_process.run("disk", "worker.read_probe", [str(work)], READ_TIMEOUT)
    if result is None:
        return None
    if result.get("health") != "timeout":
        _silent = 0
        return result.get("volume") or ""
    _silent += 1
    return (result.get("volume") or "未知宗卷") if _silent >= SILENT_CHECKS else None


if __name__ == "__main__":
    print(json.dumps({"result": inspect(sys.argv[1])}))
