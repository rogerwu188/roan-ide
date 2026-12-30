"""The server cannot read this repository itself: compare deliveries with its newest main here, read only.

The check is the server's own (common/main_check.py), in a disposable bare repository beside the orders. It uses the
login this terminal clones with. Only commit ids, times and one word per delivery leave the machine."""
import os
import signal
import subprocess
from pathlib import Path

from common import main_check
from worker import git_safe, prep

FEATURE = "merge_look_v1"
MAX_ROWS = 64
NETWORK_S = 90
LOCAL_S = 30


def _run(root, *args, network=False, stdin=None, timeout=None):
    """(exit code | None, output). The process group is this git and its own helpers."""
    env = git_safe.environment(network=network)
    if network:
        env.pop("GIT_NO_LAZY_FETCH", None)      # the dry merge may need file contents
    try:
        p = subprocess.Popen(["git", "-c", "credential.interactive=false", "-c", "core.hooksPath=/dev/null",
                              "-c", "gc.auto=0", *args], cwd=root, env=env, text=True, errors="replace",
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except OSError:
        return None, ""
    try:
        out, _ = p.communicate(stdin or "", timeout=timeout or (NETWORK_S if network else LOCAL_S))
        return p.returncode, out
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.communicate()
        return None, ""


def git(root, *args, network=False, stdin=None):
    code, out = _run(root, "--literal-pathspecs", *args, network=network, stdin=stdin)
    return out if code == 0 else None


def blob(root, oid):
    try:
        p = subprocess.run(["git", "cat-file", "blob", oid], cwd=root, env=git_safe.environment(),
                           capture_output=True, timeout=LOCAL_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if p.returncode else p.stdout


def dry_merge(root, tip, source):
    return main_check.dry_merge(git, lambda *args: _run(root, *args, network=True), root, tip, source)


def address(repo, base, main):
    """The first address that answers, and main's commit there."""
    for url in prep.clone_urls(repo, base):
        if tip := main_check.advertised(git, Path("/"), url, main):
            return url, tip
    return None, None


def look(item, base=""):
    """{"status": "ok" | "same" | "error", "tip", "rows": [...], "preview"}"""
    main = item.get("main") or None
    rows = [dict(r) for r in item.get("rows") or []][:MAX_ROWS]
    try:
        url, tip = address(item["repo"], base, main)
    except prep.PrepError:
        url = None
    if not url:
        return {"status": "error"}
    if item.get("tip") == tip:
        return {"status": "same", "tip": tip}
    hits = main_check.inspect(git, blob, url, main, rows)
    if not any(r.get("checked") for r in rows):
        return {"status": "error"}
    out = {"status": "ok", "tip": tip, "rows": [
        {"line_id": r["line_id"], "commit": hits.get(r["line_id"]), "how": r.get("how"), "merged_at": r.get("merged_at")}
        for r in rows if r.get("checked")]}
    if item.get("preview") and not hits:
        out["preview"] = main_check.preview(git, dry_merge, url, rows[0].get("branch"), rows[0]["commit_sha"], main)
    return out
