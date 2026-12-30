"""The read-only check of deliveries against the newest main, in a disposable bare repository.

The scheduler runs it with its own Git access (server/merge_reconcile.py). Where it has none, a worker runs exactly
the same check with the login it clones with (worker/main_look.py). `git(root, *args, network=False, stdin=None)`
returns the output or None. No checkout, no remote writes. Whatever cannot be read means "unknown", never "no".
"""
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from common import merged

OID = re.compile("[0-9a-f]{40}")
BRANCH = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*")


def advertised(git, root, url, main):
    ref = "refs/heads/" + main if main else "HEAD"
    result = git(root, "ls-remote", "--exit-code", url, ref, network=True) or ""
    return next((sha for sha, name in re.findall(r"^([0-9a-f]{40})\t(\S+)$", result, re.M) if name == ref), None)


def equivalent(git, root, base, source, tip):
    """The files of the delivery as they were in some commit on main, even if main has changed them again since."""
    if not base or not OID.fullmatch(base) or any(
            git(root, "merge-base", "--is-ancestor", base, x) is None for x in (tip, source)):
        return None
    names = git(root, "diff-tree", "--no-renames", "--name-only", "-r", "-z", base, source)
    if not names or len(names) > 65000:   # an empty change is not evidence
        return None
    paths = names.rstrip("\0").split("\0")
    history = git(root, "log", "--first-parent", "--format=%H", "-n", "256", base + ".." + tip, "--", *paths)
    # Object IDs and modes, including deletions. Extra unrelated changes are OK.
    return next((commit for commit in reversed((history or "").split())
                 if git(root, "diff", "--quiet", "--no-renames", source, commit, "--", *paths) is not None), None)


def find(git, blob, root, url, row, tip):
    """-> {"commit", "how"} or None. A returned request needs the content in the newest main itself."""
    def ensure(ids):
        info = git(root, "cat-file", "--batch-check", stdin="\n".join(ids) + "\n") or ""
        if missing := re.findall(r"^([0-9a-f]{40}) missing$", info, re.M):
            git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--stdin", url, network=True,
                stdin="\n".join(missing) + "\n")

    found = merged.find(lambda *args: git(root, *args), lambda oid: blob(root, oid), row["commit_sha"], tip, ensure)
    if not found and row.get("state") != "returned":
        if commit := equivalent(git, root, row["base_commit"], row["commit_sha"], tip):
            found = {"commit": commit, "how": "content"}
    return found


def committed_at(git, root, commit):
    """When this commit was made, in UTC like every other time."""
    try:
        at = datetime.fromtimestamp(int((git(root, "log", "-1", "--format=%ct", commit) or "").strip()), timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def inspect(git, blob, url, main, rows):
    """{line_id: commit on main}. Each row found also gets `how` and `merged_at`, each row that was compared
    completely gets `checked`, so that "not in main" can be told from "could not look"."""
    with tempfile.TemporaryDirectory(prefix="merge-check-") as tmp:
        root = Path(tmp)
        if git(root, "init", "--bare", "--quiet", "--template=") is None:
            return {}
        head = advertised(git, root, url, main)
        if not head:
            return {}
        fetch = ("fetch", "--no-recurse-submodules", "--no-tags", "--filter=blob:none", url)
        if git(root, *fetch, head, network=True) is None:
            return {}
        hits, seen = {}, []
        for row in rows:
            sha = row["commit_sha"]
            if not OID.fullmatch(sha):
                continue
            if git(root, "cat-file", "-e", sha + "^{commit}") is None and git(root, *fetch, sha, network=True) is None:
                continue
            seen.append(row)
            if found := find(git, blob, root, url, row, head):
                hits[row["line_id"]] = found["commit"]
                row["how"] = found["how"]
                row["merged_at"] = committed_at(git, root, found["commit"])
        if not seen or advertised(git, root, url, main) != head:
            return {}
        for row in seen:
            row["checked"] = True
        return hits


def preview(git, status, url, branch, commit, main):
    """A dry merge of two advertised tips. status(root, tip, source) -> "clean" | "conflict" | None"""
    unknown = {"status": "unknown"}
    branch = branch or ""
    if not BRANCH.fullmatch(branch) or ".." in branch:
        return unknown
    with tempfile.TemporaryDirectory(prefix="merge-preview-") as tmp:
        root = Path(tmp)
        if (git(root, "init", "--bare", "--quiet", "--template=") is None
                or git(root, "remote", "add", "origin", url) is None):
            return unknown
        tip = advertised(git, root, "origin", main)
        source = advertised(git, root, "origin", branch)
        if not source or not tip:
            return unknown
        if source != commit:
            return {"status": "changed", "source": source}
        if git(root, "fetch", "--filter=blob:none", "--no-recurse-submodules", "--no-tags",
               "origin", tip, source, network=True) is None:
            return unknown
        found = status(root, tip, source)
        if not found or advertised(git, root, "origin", main) != tip:
            return unknown
        if advertised(git, root, "origin", branch) != source:
            return {"status": "changed"}
        return {"status": found, "main_commit": tip}


def dry_merge(git, run, root, tip, source):
    """Only a completed merge or evidence of unmerged paths gives a definite answer.
    run(*args) -> (exit code | None, output), and may fetch missing file contents."""
    code, out = run("merge-tree", "--write-tree", "--name-only", "--no-messages", tip, source)
    if code != 129:  # usage error on Git versions without --write-tree
        lines = out.splitlines()
        if lines and OID.fullmatch(lines[0]):
            if code == 0 and len(lines) == 1:
                return "clean"
            if code == 1 and len(lines) > 1:
                return "conflict"
        return None

    # Older Git needs an index and somewhere to write the changed files.
    # Seed only the disposable index, without checking out the full tree.
    base = (git(root, "merge-base", "--all", tip, source) or "").strip()
    if not OID.fullmatch(base) or git(root, "read-tree", tip) is None:
        return None
    with tempfile.TemporaryDirectory(prefix="merge-files-") as files:
        code, _ = run("--work-tree=" + files, "merge-recursive", base, "--", tip, source)
        if code == 0:
            return "clean"
        if code == 1 and git(root, "ls-files", "--unmerged"):
            return "conflict"
    return None
