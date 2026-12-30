"""A short commit number in base_ref becomes the full 40 characters when the order is made.

Sources, all read only: the repository's bare cache on this machine (AGENT_RUNTIME_GIT_MIRRORS, else the worker's
<work root>/.mirrors) and the commits this scheduler already has in 待合并 for the same repository. An order is
refused (BASE_REF_NOT_FOUND) only when the answer is certain: two commits share the prefix, or a cache with the
whole, current history has none. Anything less certain leaves base_ref as it was sent and the worker resolves it
(worker/prep.py). Branches, tags and full commit numbers are never touched."""
import os
import re
import signal
import subprocess
from pathlib import Path

from fastapi import HTTPException

from common import config
from server import fail_reasons

SHORT = re.compile(r"[0-9a-fA-F]{7,39}")
SURE = 10          # from this length one match is enough even when the source may not know every commit
NET_TIMEOUT = 5    # asked only when a cache with full history does not have the commit
_CACHE = re.compile(r"-[0-9a-f]{8}\.git$")   # not the per-project ones (<name>-<hash>.<scope>.git)


def refuse(why: str):
    raise HTTPException(400, {"error_code": "BASE_REF_NOT_FOUND", "error_msg": why})


def blob(mirror, oid):
    """The exact bytes of one local object, or None."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0")
    try:
        p = subprocess.run(["git", "cat-file", "blob", oid], cwd=mirror, env=env, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


# What git says may hold an address or a credential: only one of these words is ever passed on.
_WHY = ((r"[Rr]epository .*not found|does not appear to be a git repository", "repository not found"),
        (r"could not read (?:Username|Password)|Authentication failed|Permission denied|access rights|\b40[13]\b", "no access"),
        (r"Could not resolve host|unable to access|Could not read from remote|Connection|timed out|early EOF", "network"),
        (r"not our ref|couldn't find remote ref|unadvertised object", "commit not on the remote"),
        (r"No space left|unable to write", "disk"),
        (r"unknown option|usage: git|invalid filter", "git too old"))


def _reason(code, err):
    return next((word for pattern, word in _WHY if re.search(pattern, err or "")), "other") + f" (exit {code})"


def _git(mirror, *args, timeout=10, network=False, stdin=None, include_conflicts=False, why=None, with_status=False):
    """why collects a safe failure reason. with_status returns (exit code, stdout) if Git ran to completion."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_SSH_COMMAND"}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true", SSH_ASKPASS="true", GIT_OPTIONAL_LOCKS="0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=4")
    if why is not None:
        env["LC_ALL"] = "C"
    if not network:   # a partial cache must not start downloading
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    try:
        p = subprocess.Popen(["git", "-c", "credential.interactive=false", *args], cwd=mirror, env=env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL if why is None else subprocess.PIPE,
                             errors="replace" if why is not None or with_status else None,
                             start_new_session=True)
    except OSError as exc:
        if why is not None:
            why.append("git cannot start: " + type(exc).__name__)
        return None
    try:
        out, err = p.communicate(stdin or "", timeout=timeout)
        if with_status:
            return p.returncode, out
        if p.returncode == 0 or include_conflicts and p.returncode == 1:
            return out
        if why is not None:
            why.append(_reason(p.returncode, err))
        return None
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)   # this git and the helpers it started, nothing else
        except ProcessLookupError:
            pass
        p.communicate()
        if why is not None:
            why.append(f"timeout after {timeout} s")
        return None


def mirrors(s, repo: str) -> list:
    root = Path(config.get("AGENT_RUNTIME_GIT_MIRRORS")
                or Path(config.get("AGENT_RUNTIME_WORK_ROOT")).expanduser() / ".mirrors")
    want, out = s.normalize_repo(repo), []
    try:
        for path in sorted(root.iterdir()):
            if not _CACHE.search(path.name) or path.is_symlink() or not (path / "objects").is_dir():
                continue
            origin = (_git(path, "config", "--local", "--get", "remote.origin.url") or "").strip()
            if origin and s.normalize_repo(origin) == want:
                out.append(path)
    except OSError:
        pass
    return out


def _commits(mirror, prefix) -> set:
    ids = (_git(mirror, "rev-parse", "--disambiguate=" + prefix) or "").split()
    kinds = _git(mirror, "cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="\n".join(ids) + "\n") if ids else ""
    return {line.split()[0] for line in (kinds or "").splitlines() if line.endswith(" commit")}


def _full_history(mirror) -> bool:
    return not (mirror / "shallow").exists() and bool(_git(mirror, "for-each-ref", "--count=1"))


def _has(mirror, ids) -> bool:
    out = _git(mirror, "cat-file", "--batch-check", stdin="\n".join(ids) + "\n")
    return out is not None and " missing" not in out


def full(s, repo: str, ref: str) -> str:
    """The full commit number for a short one; the same ref when it is not one or nothing here can tell."""
    if not repo or not SHORT.fullmatch(ref or ""):
        return ref
    prefix, found = ref.lower(), set()
    caches = mirrors(s, repo)
    for m in caches:
        if _git(m, "for-each-ref", "refs/heads/" + ref, "refs/tags/" + ref):
            return ref   # a branch or tag that happens to look like a commit number
        found |= _commits(m, prefix)
    want = s.normalize_repo(repo)
    for r in s.db.all("""SELECT repo, commit_sha, base_commit FROM merge_requests
                         WHERE lower(commit_sha) GLOB ? OR lower(base_commit) GLOB ?""", prefix + "*", prefix + "*"):
        if s.normalize_repo(r["repo"]) == want:
            found |= {v.lower() for v in (r["commit_sha"], r["base_commit"])
                      if v and v.lower().startswith(prefix) and re.fullmatch("[0-9a-f]{40}", v.lower())}
    if len(found) > 1:
        refuse(f"提交前缀 {ref} 匹配 {len(found)} 个提交，请填写分支名或完整的 40 位提交号。")
    complete = [m for m in caches if _full_history(m)]
    if found:
        return found.pop() if len(prefix) >= SURE or complete else ref
    for m in complete:
        listed = _git(m, "ls-remote", "--heads", "--tags", "origin", timeout=NET_TIMEOUT, network=True)
        if not listed:
            continue
        tips = dict(line.split("\t", 1)[::-1] for line in listed.splitlines() if "\t" in line)
        if "refs/heads/" + ref in tips or "refs/tags/" + ref in tips:
            return ref
        if _has(m, set(tips.values())):   # everything the repository has is here, and this is not in it
            refuse(fail_reasons.message("BASE_REF_NOT_FOUND") + f"（填写的是 {ref}）")
    return ref


def prepare(s, body, parent):
    """create_task's step, for every entrance. An inherited value, a replay and a ticket stay as they are."""
    ref = (body.base_ref or "").strip()
    if ((body.kind or "run") != "run" or not SHORT.fullmatch(ref) or (parent and parent["base_ref"] == body.base_ref)
            or body.idempotency_key and s.db.one("SELECT 1 FROM tasks WHERE idempotency_key=?", body.idempotency_key)):
        return body
    sha = full(s, body.repo or "", ref)
    return body if sha == ref else body.model_copy(update={"base_ref": sha})
