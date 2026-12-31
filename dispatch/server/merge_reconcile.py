"""Read remote Git history in a disposable bare directory. Never update a managed checkout.

Group by approved repository and target. Fetch trees once per pass, no checkout, no
remote writes. Missing objects, stale evidence and transport failures mean "unknown".

Where the push to main is the release, the history that the running release brought along says the same without any
access to the repository (from_release).
"""
import asyncio
import re
import tempfile
from collections import defaultdict
from pathlib import Path

from fastapi import HTTPException

from common import config, main_check
from server import base_refs, merge_execution, merge_landed, project_repositories, releases

INTERVAL = 1800
LOOK_S = 180                # in between: only the repositories whose main has moved
RETURNED_S = 30 * 86400     # how long a returned request is still looked at whenever main moves. Older: full passes
# The pool gave it back, or the lead answered the message that asked for it: the same content in main settles it too.
# Any other returned request was turned down by a person. Then only the commit itself in main proves that it went in.
ANSWERED = """(m.resolved_by='算力池' OR EXISTS(SELECT 1 FROM merge_inbox_links l WHERE l.line_id=m.line_id
              AND l.requested_commit=m.commit_sha AND l.resolved_task=m.task_id AND l.outcome_state='returned'))"""
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def busy(m):
    """A merge order or the lead's session has it now. A returned request and one under repair have neither, and
    neither has one whose merge order failed: that order keeps its claim, but nobody works on it any more."""
    return (m["state"] == "pending" and not m["fix_task"] and not (merge_execution.job(m) or {}).get("failure")
            and merge_execution.taken(m))


def compared(s, rows, whole):
    """Note that somebody looked. whole: compared completely with the newest main, and not in it."""
    ts = s.now()
    for m in rows:
        s.db.run("""UPDATE merge_requests SET main_tried_at=COALESCE(main_tried_at,?),
                    main_checked_at=CASE WHEN ? THEN ? ELSE main_checked_at END
                    WHERE line_id=? AND commit_sha=? AND (? OR main_tried_at IS NULL)""",
                 ts, whole, ts, m["line_id"], m["commit_sha"], whole)


def remote(repo):
    if project_repositories.SLUG.fullmatch(repo):
        base = config.get("AGENT_RUNTIME_GIT_BASE") or "https://github.com/"
        return base + repo.removesuffix(".git") + ".git"
    return repo


def git(root, *args, network=False, stdin=None, **more):
    return base_refs._git(root, "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
                          "--literal-pathspecs", *args, network=network, timeout=90 if network else 12, stdin=stdin, **more)


def advertised(root, url, main):
    return main_check.advertised(git, root, url, main)


def inspect_remote(url, main, rows):
    """{line_id: commit on main}. See common/main_check.py for what it notes in the rows."""
    return main_check.inspect(git, base_refs.blob, url, main, rows)


_tips: dict = {}     # (project, repo, main) -> its commit when the open requests were compared last


def tip(repo, main):
    with tempfile.TemporaryDirectory(prefix="merge-tip-") as tmp:
        return advertised(Path(tmp), remote(repo), main)


def reconcile(s, moved=False):
    """moved: only where main is another commit than last time."""
    last = count = 0
    tips = {} if moved else None
    while not s.shutting_down():
        rows = s.db.all(f"""SELECT m.rowid AS cursor,m.state='returned' AND NOT (m.resolved_at>=? AND {ANSWERED})
                           AS ancestor_only,m.* FROM merge_requests m JOIN projects p ON p.name=m.project
                           WHERE m.rowid>? AND p.archived_at IS NULL AND m.repo IS NOT NULL AND (m.state='pending'
                           OR m.state='void' AND m.expired_at>=?
                           OR m.state='returned' AND (? OR m.main_tried_at IS NULL OR m.resolved_at>=?))
                           ORDER BY m.rowid LIMIT 64""", s.now(-RETURNED_S), last, s.now(-RETURNED_S), not moved,
                        s.now(-RETURNED_S))
        if not rows:
            break
        last = rows[-1]["cursor"]
        count += _reconcile_batch(s, rows, tips)
    _tips.update({key: sha for key, sha in (tips or {}).items() if sha})
    return count


def _reconcile_batch(s, candidates, tips=None):
    batches = defaultdict(list)
    for m in candidates:
        if busy(m):
            continue
        batches[m["project"], m["repo"], merge_execution.main_branch(m["project"])].append(m)
    count = 0
    for (project, repo, main), rows in batches.items():
        if s.shutting_down():
            break
        try:
            project_repositories.require(s.db, project, repo)
            if tips is not None:
                key = project, repo, main
                if key not in tips:
                    tips[key] = tip(repo, main)
                if not tips[key]:
                    ask(s, project, repo, main, rows, True)
                    continue
                if tips[key] == _tips.get(key):
                    continue
            hits = inspect_remote(remote(repo), main, rows)
        except (HTTPException, ValueError, OSError):
            continue
        for old in rows:
            if commit := hits.get(old["line_id"]):
                count += _record(s, old, main, commit, old.get("how", "content"), old.get("merged_at"))
        compared(s, [old for old in rows if old.get("checked") and old["line_id"] not in hits], True)
        if left := [old for old in rows if not old.get("checked") and old["line_id"] not in hits]:
            ask(s, project, repo, main, left, tips is not None)
    return count


def ask(s, project, repo, main, rows, moved):
    """The server could not read it. A terminal can, and its answer is recorded when it comes (merge_look.py)."""
    known = _tips.get((project, repo, main)) if moved and all(m["main_checked_at"] for m in rows) else None
    s.merge_look.ask(project, repo, main, rows, tip=known, sweep=True)
    compared(s, rows, False)


def _record(s, old, main, commit, how, at=None):
    """Close it as merged, unless it changed since it was read. One request that cannot be closed is reported and
    does not keep the others waiting."""
    try:
        return _close(s, old, main, commit, how, at)
    except Exception as exc:
        print(f"merge reconciliation: {old['task_id']}: {type(exc).__name__}: {exc}", flush=True)
        return False


def _close(s, old, main, commit, how, at):
    project, repo = old["project"], old["repo"]
    with s.db.conn.transaction():
        current = s.db.one("""SELECT * FROM merge_requests WHERE state=? AND line_id=?
                             AND task_id=? AND project=? AND repo=? AND commit_sha=? AND updated_at=?""",
                           old["state"], old["line_id"], old["task_id"], project, repo, old["commit_sha"], old["updated_at"])
        if (not current or busy(current) or merge_execution.main_branch(project) != main
                or project_repositories.identity(repo) not in project_repositories.confirmed(s.db, project)):
            return False
        merge_landed.record(current, commit, how, s.now(), at)
        return True


def from_release(s):
    """Requests whose commit is in the running release, and so in main. Closed before a worker takes them. Returned
    ones are corrected."""
    rows = s.db.all("""SELECT m.* FROM merge_policy p JOIN merge_requests m ON m.project=p.project
                       WHERE COALESCE(p.release_check_url,'')!='' AND m.state IN ('pending','returned')
                       AND m.repo IS NOT NULL""")
    parents = releases.history(s.selected_release_root()) if rows else {}
    online = s.current_release_info()["commit"] if parents else None
    if online not in parents:
        return 0
    inside, count = releases.reach(parents, online)[0], 0
    for m in rows:
        if m["commit_sha"] in inside and not busy(m) and s.merge_auto.url_for(m):
            count += _record(s, m, merge_execution.main_branch(m["project"]),
                             releases.carrier(parents, m["commit_sha"], online), "ancestor")
    return count


async def loop(s):
    await asyncio.sleep(60)
    turn = 0
    while True:
        try:
            await asyncio.to_thread(reconcile, s, turn % (INTERVAL // LOOK_S) != 0)
        except Exception as exc:
            print("merge reconciliation:", type(exc).__name__, flush=True)
        turn += 1
        await asyncio.sleep(LOOK_S)


def _preview_status(root, tip, source):
    def run(*args):
        return base_refs._git(root, "-c", "core.hooksPath=/dev/null", *args,
                              network=True, timeout=30, with_status=True) or (None, "")

    return main_check.dry_merge(git, run, root, tip, source)


def preview(m, main):
    return main_check.preview(git, _preview_status, remote(m["repo"]), m["branch"], m["commit_sha"], main)
