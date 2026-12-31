"""an earlier change (2026-12-22): a mailbox copy keeps the last retention.DAYS of project-inbox history only, nothing lost first.

A mailbox copy is a Git working copy at most two levels below the home directory, owned by the worker's user, whose
checked-out branch is project-inbox. Once a day each copy:

1. In use: uncommitted changes (staged, unstaged or untracked files), a git operation in progress, a local commit
   or checkout in the last hour, or a process working in it -> left alone this round, said in the receipt; one in
   use on every round for 3 days is listed on its own.
2. Already shallow (made here, or cloned so): `git fetch --shallow-since=<then> origin project-inbox` moves the cut.
3. Full history: first saved, then rebuilt.
   - Saved: every local branch with commits on no remote (project-inbox's own local commits included) and every stash
     entry is pushed to salvage/<host>-<directory>/<branch> (stash: .../stash/<n>) on origin. Only new branches,
     never forced; an existing branch of that name with another commit is left alone (the name gets -<sha10>).
     Each one is read back (ls-remote) and must name the same commit.
   - Rebuilt: a shallow clone of project-inbox (the last retention.DAYS; a remote without a commit since then: its newest
     commit) is made next to the copy, with the copy's user.name / user.email and its own hooks (not *.sample;
     no gc.auto=0 or any other setting) and its ignored files. With no process in the old copy, the old one is
     renamed aside and the new one takes its name; then `git fetch` and `git push --dry-run` must pass in it, and
     only then is the old copy deleted. Any failure puts the old copy back and is named in the receipt.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import retention
from worker import pace, storage

BRANCH = "project-inbox"
EVERY_S = 23 * 3600            # once a day (a sweep a little early still counts)
RECENT_S = 3600                # a local commit or checkout this recent: someone is using the copy
BUSY_LIST_S = 3 * 86400        # in use on every look for this long: listed on its own
TIMEOUT_S = 900
STATE = "inbox-trim.json"
MB = 2**20

REASONS = {"dirty": "有未提交改动", "recent": "1 小时内有本地提交", "busy": "git 正在操作", "open": "有进程在用",
           "no_origin": "无 origin", "salvage": "保全失败", "clone": "新建浅副本失败", "verify": "新副本核对失败",
           "swap": "替换失败", "fetch": "fetch 失败", "git_error": "git 出错"}


class Skip(Exception):
    """Left as it was this round: code (REASONS)."""


def _env():
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_ASKPASS": "true"}
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(k, None)
    return env


def _git(repo, *args, timeout=60, check=True, code="git_error") -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(pace.quiet(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
                                             "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args]),
                                capture_output=True, text=True, timeout=timeout, env=_env(),
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Skip(code) from e
    if check and result.returncode != 0:
        raise Skip(code)
    return result


def _bytes(path: Path) -> int:
    total = 0
    for base, _dirs, files in pace.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return total


def copies(home: Path, exclude=()) -> list[Path]:
    """Working copies of ours whose checked-out branch is project-inbox (bare repositories have no checkout)."""
    out = []
    for gitdir in storage.home_repos(home, exclude):
        if gitdir.name != ".git":
            continue
        repo = gitdir.parent
        if repo == home / "agent-runtime":
            continue
        try:
            if repo.stat().st_uid != os.getuid():
                continue
            head = (gitdir / "HEAD").read_text(errors="replace").strip()
        except OSError:
            continue
        if head == f"ref: refs/heads/{BRANCH}":
            out.append(repo)
    return out


def host() -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", socket.gethostname().split(".")[0]).strip("-.") or "host"


def since(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ in use?

def in_use(repo: Path, now: float, snapshot=None) -> None:
    """Skip when someone is using the copy (see the module docstring)."""
    dot = repo / ".git"
    if any(os.path.lexists(dot / n) for n in ("index.lock", "shallow.lock", "gc.pid", "MERGE_HEAD", "rebase-merge",
                                               "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")):
        raise Skip("busy")
    if _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout.strip("\0"):
        raise Skip("dirty")
    # local commits (on no remote) made in the last hour, or HEAD moved here (commit, checkout, pull) lately
    newest = _git(repo, "log", "-1", "--format=%ct", "--branches", "--not", "--remotes").stdout.strip()
    stamps = [int(newest)] if newest.isdigit() else []
    try:
        stamps.append(int((dot / "logs/HEAD").stat().st_mtime))
    except OSError:
        pass
    if stamps and max(stamps) > now - RECENT_S:
        raise Skip("recent")
    from worker import homecache
    used = homecache.in_use_snapshot() if snapshot is None else snapshot
    if used is None or used == homecache.UNKNOWN:
        raise Skip("open")
    if not homecache.Guard(used).allows(repo, repo.parent):
        raise Skip("open")


# ------------------------------------------------------------------ 1. save what only this copy has

def salvage(repo: Path, url: str) -> list[str]:
    """Push every local branch with commits on no remote and every stash entry to salvage/...; -> branch names."""
    _git(repo, "fetch", "--quiet", "--no-tags", "origin", timeout=TIMEOUT_S, code="fetch")
    prefix = f"salvage/{host()}-{re.sub(r'[^A-Za-z0-9._-]+', '-', repo.name)}"
    wanted = []
    for line in _git(repo, "for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads").stdout.splitlines():
        sha, name = line.split(" ", 1)
        if _git(repo, "rev-list", "-1", sha, "--not", "--remotes").stdout.strip():
            wanted.append((sha, f"{prefix}/{name}"))
    stash = _git(repo, "rev-parse", "-q", "--verify", "refs/stash", check=False)
    if stash.returncode == 0:
        for i, sha in enumerate(_git(repo, "log", "-g", "--format=%H", "refs/stash").stdout.split()):
            wanted.append((sha, f"{prefix}/stash/{i}"))
    saved = []
    for sha, name in wanted:
        if _git(repo, "check-ref-format", f"refs/heads/{name}", check=False).returncode != 0:
            raise Skip("salvage")
        existing = _remote(repo, url, name)
        if existing and existing != sha:
            name = f"{name}-{sha[:10]}"              # never moves a branch that is there already
            existing = _remote(repo, url, name)
            if existing and existing != sha:
                raise Skip("salvage")
        if existing != sha:
            _git(repo, "push", "--quiet", "--no-verify", url, f"{sha}:refs/heads/{name}", timeout=TIMEOUT_S,
                 code="salvage")
        if _remote(repo, url, name) != sha:          # read back: the remote must name the same commit
            raise Skip("salvage")
        saved.append(name)
    return saved


def _remote(repo: Path, url: str, name: str) -> str:
    out = _git(repo, "ls-remote", url, f"refs/heads/{name}", timeout=TIMEOUT_S, code="salvage").stdout.split()
    return out[0] if out else ""


# ------------------------------------------------------------------ 2. rebuild as a shallow copy

def shallow_clone(url: str, dest: Path, days: float) -> None:
    base = ["clone", "--quiet", "--no-tags", "--single-branch", "--branch", BRANCH]
    first = _git(dest.parent, *base, f"--shallow-since={since(days)}", url, str(dest), timeout=TIMEOUT_S,
                 check=False)
    if first.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        if "no commits selected" not in (first.stderr or ""):
            raise Skip("clone")
        _git(dest.parent, *base, "--depth=1", url, str(dest), timeout=TIMEOUT_S, code="clone")


def carry_over(old: Path, new: Path) -> None:
    """user.name / user.email, the copy's own hooks and its ignored files (never gc.auto or other settings)."""
    for key in ("user.name", "user.email"):
        got = _git(old, "config", "--local", "--get", key, check=False)
        if got.returncode == 0 and got.stdout.strip():
            _git(new, "config", "--local", key, got.stdout.strip(), code="clone")
    hooks = old / ".git/hooks"
    if hooks.is_dir() and not hooks.is_symlink():
        for hook in hooks.iterdir():
            if hook.name.endswith(".sample") or not hook.is_file() or hook.is_symlink():
                continue
            shutil.copy2(hook, new / ".git/hooks" / hook.name)
    listed = _git(old, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory").stdout
    for rel in filter(None, listed.split("\0")):
        src, dst = old / rel, new / rel
        if os.path.lexists(dst) or ".git" in Path(rel).parts:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)


def verify(repo: Path) -> None:
    _git(repo, "fetch", "--quiet", "origin", BRANCH, timeout=TIMEOUT_S, code="verify")
    _git(repo, "push", "--dry-run", "--quiet", "--no-verify", "origin", f"HEAD:refs/heads/{BRANCH}",
         timeout=TIMEOUT_S, code="verify")


def rebuild(repo: Path, url: str, days: float, snapshot=None) -> int:
    """The copy becomes a shallow clone of project-inbox; -> bytes freed. Any failure: the old copy as it was."""
    with pace.steady():
        return _rebuild(repo, url, days, snapshot)


def _rebuild(repo: Path, url: str, days: float, snapshot=None) -> int:
    from worker import homecache
    from worker.cleanup import _force_rmtree
    tag = secrets.token_hex(4)
    new = repo.parent / f".{repo.name}.ar-new-{tag}"
    aside = repo.parent / f".{repo.name}.ar-old-{tag}"
    before = _bytes(repo)
    try:
        shallow_clone(url, new, days)
        carry_over(repo, new)
    except (Skip, OSError) as e:
        shutil.rmtree(new, ignore_errors=True)
        raise e if isinstance(e, Skip) else Skip("clone")
    used = homecache.in_use_snapshot() if snapshot is None else snapshot
    if used is None or used == homecache.UNKNOWN or not homecache.Guard(used).allows(repo, repo.parent):
        shutil.rmtree(new, ignore_errors=True)
        raise Skip("open")
    try:
        os.rename(repo, aside)
    except OSError:
        shutil.rmtree(new, ignore_errors=True)
        raise Skip("swap") from None
    swapped = False
    try:
        os.rename(new, repo)
        swapped = True
        verify(repo)
    except (Skip, OSError) as e:
        if swapped:                                   # take the new copy out of the old one's place
            bad = repo.parent / f".{repo.name}.ar-bad-{tag}"
            try:
                os.rename(repo, bad)
                shutil.rmtree(bad, ignore_errors=True)
            except OSError:
                pass
        if aside.exists() and not os.path.lexists(repo):
            os.rename(aside, repo)                    # the old copy back, as it was
        shutil.rmtree(new, ignore_errors=True)
        raise e if isinstance(e, Skip) else Skip("swap")
    _force_rmtree(aside)
    return max(0, before - _bytes(repo))


def advance(repo: Path, days: float) -> int:
    """An already shallow copy: move the cut forward, Git's own housekeeping does the rest."""
    objects = repo / ".git/objects"
    before = _bytes(objects)
    fetched = _git(repo, "fetch", "--quiet", "--no-tags", f"--shallow-since={since(days)}", "origin", BRANCH,
                   timeout=TIMEOUT_S, check=False)
    if fetched.returncode != 0:
        if "no commits selected" not in (fetched.stderr or ""):
            raise Skip("fetch")
        _git(repo, "fetch", "--quiet", "--no-tags", "--depth=1", "origin", BRANCH, timeout=TIMEOUT_S, code="fetch")
    return max(0, before - _bytes(objects))


def trim(repo: Path, days: float = None, now: float = None, snapshot=None) -> tuple[int, list[str], bool]:
    """One copy -> (bytes freed, salvage branches pushed, rebuilt). Skip: left as it was."""
    days = retention.DAYS if days is None else days
    now = time.time() if now is None else now
    in_use(repo, now, snapshot)
    got = _git(repo, "remote", "get-url", "origin", check=False)
    url = got.stdout.strip()
    if got.returncode != 0 or not url:
        raise Skip("no_origin")
    if (repo / ".git/shallow").exists():
        return advance(repo, days), [], False
    saved = salvage(repo, url)
    return rebuild(repo, url, days, snapshot), saved, True


# ------------------------------------------------------------------ the sweep

def sweep(home: Path, state_dir: Path, exclude=(), now: float = None, snapshot=None) -> dict:
    """The receipt row: 「信箱副本：处理 N 份，释放 X MB」 (+ saved branches, the ones left alone and why)."""
    now = time.time() if now is None else now
    path = Path(state_dir) / STATE
    try:
        state = json.loads(path.read_text())
        state = state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        state = {}
    done, freed, saved, waiting, failed, long_busy = 0, 0, 0, [], [], []
    for repo in copies(Path(home), exclude):
        key = str(repo)
        entry = state.get(key) if isinstance(state.get(key), dict) else {}
        last = entry.get("last")
        if isinstance(last, (int, float)) and now - last < EVERY_S:
            continue
        try:
            got, branches, _rebuilt = trim(repo, now=now, snapshot=snapshot)
            freed += got
            saved += len(branches)
            done += 1
            state[key] = {"last": now}
        except Skip as exc:
            code = exc.args[0] if exc.args else "git_error"
            if code in ("dirty", "recent", "open", "busy"):
                first = entry.get("busy_since") if isinstance(entry.get("busy_since"), (int, float)) else now
                state[key] = {"busy_since": first}
                waiting.append(f"{repo.name}（{REASONS[code]}）")
                if now - first >= BUSY_LIST_S:
                    long_busy.append(repo.name)
            else:
                state[key] = {"failed_at": now}
                failed.append(f"{repo.name}（{REASONS.get(code, code)}，已恢复原状）")
    if done or waiting or failed:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({k: v for k, v in state.items() if Path(k).exists()}))
            os.replace(tmp, path)
        except OSError:
            pass
    line = f"信箱副本：处理 {done} 份，释放 {freed / MB:.0f} MB"
    if saved:
        line += f"；保全分支 {saved} 条"
    if waiting:
        line += "；本轮不动 " + "、".join(waiting)
    if long_busy:
        line += "；连续 3 天在用：" + "、".join(long_busy)
    if failed:
        line += "；失败 " + "、".join(failed)
    return {"name": "信箱副本", "removed": done, "freed_bytes": freed, "line": line[:200],
            "skipped": len(waiting) + len(failed), "saved": saved}
