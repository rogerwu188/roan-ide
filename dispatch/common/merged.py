"""Is a delivery in the main branch already? Read only, in a bare repository that has the history.

Used by the worker around a merge (worker/merge_job.py) and by the scheduler's patrol (server/merge_reconcile.py).
"Yes" needs proof on the newest main itself: the commit is an ancestor, or merging it would change no file.
Missing objects, renames on main and anything else unclear mean "no": the ordinary merge then decides.
"""
import os
import subprocess
import tempfile
from pathlib import Path

MAX_FILES = 5000
MAX_COMMITS = 256
FILES = ("100644", "100755")


def carrier(run, source, tip):
    """The commit on main's own line that brought `source` in: itself when it is on that line."""
    chain = (run("rev-list", "--first-parent", "--reverse", tip, "^" + source) or "").split()
    if not chain or (run("rev-list", "--parents", "-n1", chain[0]) or "").split()[1:2] == [source]:
        return source
    lo, hi = 0, len(chain) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if run("merge-base", "--is-ancestor", source, chain[mid]) is not None:
            hi = mid
        else:
            lo = mid + 1
    return chain[lo]


def changes(run, base, source):
    """[(old mode, new mode, old id, new id, path)] of the delivery. None: too many, or unreadable."""
    out = run("diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", base, source)
    if out is None:
        return None
    parts, rows = out.split("\0"), []
    for head, path in zip(parts[::2], parts[1::2]):
        if not head.startswith(":"):
            break
        rows.append((*head[1:].split()[:4], path))
    return rows if len(rows) <= MAX_FILES else None


def tree(run, commit, paths):
    out = {}
    for i in range(0, len(paths), 200):
        listing = run("--literal-pathspecs", "ls-tree", "-r", "-z", commit, "--", *paths[i:i + 200])
        if listing is None:
            return None
        for row in listing.split("\0"):
            meta, tab, path = row.partition("\t")
            if tab:
                mode, _, oid = meta.split()[:3]
                out[path] = mode, oid
    return out


def differing(rows, there):
    """The files whose contents have to be compared: [(theirs, old, new)]. None: something is certainly missing."""
    look = []
    for old_mode, new_mode, old, new, path in rows:
        have = there.get(path)
        if new_mode == "000000":
            if have:
                return None
        elif not have:
            return None
        elif have != (new_mode, new):
            if (old_mode not in FILES or new_mode not in FILES or have[0] not in FILES
                    or old_mode != new_mode and have[0] != new_mode):
                return None
            if have[1] != new:
                look.append((have[1], old, new))
    return look


def unchanged(blob, theirs, old, new):
    """A three-way merge of this file leaves main's version as it is."""
    texts = [blob(oid) for oid in (theirs, old, new)]
    if any(t is None or b"\0" in t for t in texts):
        return False
    with tempfile.TemporaryDirectory(prefix="ar-same-") as tmp:
        for name, text in zip("123", texts):
            Path(tmp, name).write_bytes(text)
        try:
            p = subprocess.run(["git", "merge-file", "-p", "-q", "1", "2", "3"], cwd=tmp, capture_output=True, timeout=30,
                               env={"PATH": os.environ.get("PATH", os.defpath), "HOME": os.devnull, "LC_ALL": "C",
                                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        except (OSError, subprocess.TimeoutExpired):
            return False
    return p.returncode == 0 and p.stdout == texts[0]


def same_content(run, blob, source, tip, ensure=None):
    """The first commit on main's own line that has everything the delivery changed, if the newest main has it too."""
    base = (run("merge-base", source, tip) or "").strip()
    rows = base and changes(run, base, source)
    if not rows:              # an empty change proves nothing
        return None
    paths = [r[4] for r in rows]

    def compare(commit):
        there = tree(run, commit, paths)
        return None if there is None else differing(rows, there)

    def holds(look):
        return look is not None and all(unchanged(blob, *files) for files in look)

    def fetch(looks):
        wanted = {oid for look in looks for files in look or () for oid in files}
        if wanted and ensure:
            ensure(wanted)

    newest = compare(tip)
    fetch([newest])
    if not holds(newest):
        return None
    limit = ("--", *paths) if len(paths) <= 200 else ()
    history = run("--literal-pathspecs", "rev-list", "--first-parent", "--reverse", base + ".." + tip, *limit) or ""
    looks = [(commit, compare(commit)) for commit in history.split()[:MAX_COMMITS]]
    fetch([look for _, look in looks])
    return next((commit for commit, look in looks if holds(look)), tip)


def find(run, blob, source, tip, ensure=None, content=True):
    """run(*args) -> output or None, blob(id) -> bytes or None, ensure(ids) fetches what is missing.
    -> {"commit": the one on main, "how": "ancestor" | "content"} or None"""
    if run("merge-base", "--is-ancestor", source, tip) is not None:
        return {"commit": carrier(run, source, tip), "how": "ancestor"}
    commit = content and same_content(run, blob, source, tip, ensure)
    return {"commit": commit, "how": "content"} if commit else None
