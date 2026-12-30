"""Named push targets shared by submission, leasing and the worker."""
import posixpath
import re
from urllib.parse import unquote, urlsplit

from common import config

MESSAGE = "这个分支是发布分支，只有管理员能直接推；请推到 ar/ 开头的分支，由负责人合并"


def numbered(name, base) -> bool:
    """Whether `name` is `base` followed by -2 ... -999: where a generated branch goes on after its history was
    rewritten (never forced). `base` itself is not one."""
    return (isinstance(name, str) and isinstance(base, str)
            and bool(re.fullmatch(re.escape(base) + r"-(?:[2-9]|[1-9][0-9]{1,2})", name)))


def round_of(name, base):
    """The round an old, lease-lost round published under: `<base>-r<attempt>` (optionally numbered again
    when that round's history was rewritten). None when `name` is not a round branch of `base`."""
    if not isinstance(name, str) or not isinstance(base, str):
        return None
    m = re.fullmatch(re.escape(base) + r"-r([0-9]{1,9})(?:-(?:[2-9]|[1-9][0-9]{1,2}))?", name)
    return int(m[1]) if m else None


def protected_branches(repo: str) -> list[str]:
    """Match owner/repo across short names, clone URLs and git@host:owner/repo.git."""
    entries = config.get("AGENT_RUNTIME_PROTECTED_BRANCHES").strip() or "ar-release"
    path = (repo or "").strip()
    if "://" in path:
        try:
            path = unquote(urlsplit(path).path)
        except ValueError:
            pass  # Invalid clone URL. Global branch restrictions still apply.
    elif "@" in path.split("/", 1)[0] and ":" in path:
        path = path.split(":", 1)[1]
    slug = "/".join(posixpath.normpath(path).split("/")[-2:]).lower().removesuffix(".git")
    branches = []
    for item in entries.split(","):
        scope, _, name = item.strip().rpartition(":")
        if name and (not scope or scope.strip().lower() == slug):
            branches.append(name.strip())
    return branches
