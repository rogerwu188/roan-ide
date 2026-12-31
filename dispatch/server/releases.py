"""Numeric release versions for people: 0.5.N instead of a commit or a package fingerprint.

"0.5" is server/version_base.txt (edited by hand for a bigger step). N is this site's own release number: it
is assigned by `cloudctl` (record_release) right after a deploy of the site succeeded, written into the
site's own database, and only read here. A failed deploy writes nothing. A mirror site gets the primary site's
number for the same code (its own count only for code of its own branch). Versions are shown and recorded, never
compared to decide whether work may run. merge_auto.py reads the order of the records to tell what is online.

A release also brings its own history along (.release-log, written by deploy/cloud/release-monitor.sh): the newest few
hundred commits with their parents. It tells what a release contains without any access to the repository."""
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from server import i18n, release_notes

# seq / version NULL: a release from before the numbering, filled in once from the release log (no number shown)
SCHEMA = """
CREATE TABLE IF NOT EXISTS site_releases(
  id INTEGER PRIMARY KEY AUTOINCREMENT, seq INTEGER UNIQUE, version TEXT, commit_sha TEXT NOT NULL,
  released_at TEXT NOT NULL, changes TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS site_releases_commit ON site_releases(commit_sha);
"""
VERSION = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")
OLD_WORKER = "旧版（升级后显示版本号）"
UNKNOWN = "版本号待分配"
LOG, LOG_MAX = ".release-log", 4 << 20


def clean(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and VERSION.fullmatch(value) else None


def installed(root: Path) -> Optional[str]:
    """Self-managed builds carry their own number, independent of the deployment database."""
    path = root / "VERSION"
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 64:
            return clean(path.read_text(encoding="ascii").strip())
    except (OSError, UnicodeError):
        pass
    return None


def display(value: Any) -> str:
    return clean(value) or i18n.tr(i18n.asked.get(), "未知版本")


def of_commit(db, commit: Optional[str]) -> Optional[dict]:
    """{version, released_at} of the newest numbered release of this commit, else None (not recorded yet,
    or code that was not put there by a release)."""
    return db.one("""SELECT version, released_at FROM site_releases WHERE commit_sha=? AND seq IS NOT NULL
                     ORDER BY seq DESC LIMIT 1""", commit) if commit else None


def first(db, commit: str) -> Optional[dict]:
    """{id, released_at} of the first time this commit was released here, else None. The ids give the order,
    the releases from before the numbering included."""
    return db.one("SELECT id, released_at FROM site_releases WHERE commit_sha=? ORDER BY id LIMIT 1", commit)


def includes(db, online: str, merged: str) -> Optional[bool]:
    """True: `merged` was released itself, and `online` for the first time after it (or they are the same).
    None: the records cannot tell. A commit that is online again after a rollback is older, not newer."""
    if online == merged:
        return True
    a, b = first(db, online), first(db, merged)
    return True if a and b and b["id"] < a["id"] else None


def history(root: Path) -> dict:
    """{commit: (parents)} of the release in this directory, {} when it brought none."""
    path = Path(root) / LOG
    try:
        info = path.stat()
        return _history(str(path), info.st_mtime_ns, info.st_size) if info.st_size <= LOG_MAX else {}
    except OSError:
        return {}


@lru_cache(maxsize=2)
def _history(path, mtime, size):
    found = {}
    for line in Path(path).read_text(encoding="utf-8", errors="replace").split("\n"):
        kind, *rest = line.split("\t", 3)
        if kind == "C" and len(rest) == 3 and re.fullmatch("[0-9a-f]{40}", rest[0]):
            found[rest[0]] = tuple(rest[1].split())
    return found


def reach(parents: dict, commit: str) -> tuple:
    """(every commit known to be in `commit`, itself included, whether that is all of them)."""
    seen, todo, whole = set(), [commit], True
    while todo:
        sha = todo.pop()
        if sha not in seen:
            seen.add(sha)
            whole = whole and sha in parents
            todo += parents.get(sha, ())
    return seen, whole


def contains(parents: dict, online: str, merged: str) -> Optional[bool]:
    """Is `merged` in `online`, by this history? None: it does not go back far enough to tell."""
    inside, whole = reach(parents, online)
    if merged in inside:
        return True
    return False if whole or online in reach(parents, merged)[0] else None


def carrier(parents: dict, source: str, tip: str) -> str:
    """The commit on the main line of `tip` that brought `source` in (common/merged.py says the same with Git)."""
    while parents.get(tip) and source in reach(parents, parents[tip][0])[0]:
        tip = parents[tip][0]
    return tip


def _changes(row: dict, mirror: bool) -> list:
    """The title of the release, then what changed (release_notes.py). The record itself keeps the commits' words."""
    try:
        titles = json.loads(row["changes"])
    except ValueError:
        titles = []
    changes = [t for t in titles if isinstance(t, str)] if isinstance(titles, list) else []
    return release_notes.shown(row["version"], changes, mirror, row["commit_sha"])


def listing(db, limit: int, mirror: bool = False) -> dict:
    """Numbered releases, newest first, and the ones from before the numbering (time and titles only)."""
    numbered = db.all("SELECT * FROM site_releases WHERE seq IS NOT NULL ORDER BY seq DESC LIMIT ?", limit)
    earlier = db.all("SELECT * FROM site_releases WHERE seq IS NULL ORDER BY released_at DESC, id DESC LIMIT ?", limit)
    return {"releases": [{"version": r["version"], "released_at": r["released_at"], "commit": r["commit_sha"],
                          "changes": _changes(r, mirror)} for r in numbered],
            "earlier": [{"released_at": r["released_at"], "changes": _changes(r, mirror)} for r in earlier]}


def self_listing(db, limit: int, current: dict, stamp: str) -> dict:
    """A source installation has no deploy watcher. Include the active package even on an empty site."""
    history = listing(db, limit, mirror=True)
    rows = history["releases"]
    for row in rows:
        row.pop("commit")
        row["version"] = display(row["version"])
    value = display(current["version"])
    if not any(row["version"] == value for row in rows):
        rows.insert(0, dict(version=value, released_at=stamp, changes=[]))
        del rows[limit:]
    return current | {"version": value} | history


def worker_label(stored: Optional[str]) -> str:
    """workers.release_version: NULL = a worker from before versions, '' = it knows them but has none yet."""
    return clean(stored) or (OLD_WORKER if stored is None else UNKNOWN)
