"""an earlier change capability self-check: what this machine can do, sent to the server with the heartbeat.

Runs on the first start of a machine (上岗), after every upgrade (the code commit or version changed since the
last run), every AGENT_RUNTIME_SELFCHECK_HOURS (default 6) and, for repo_access only, when the server says it has
just registered this machine's deploy key. It never blocks taking tasks: it runs in a thread beside the lease loop.
The check only looks (install=False); what it finds missing is installed afterwards in the background, one item at
a time, by worker/provision.py, and each item's install state rides along under items.<item>.install.

Report (heartbeat field `capabilities`):
    {"schema": 1, "at": <unix time>, "trigger": "onboard" | "upgrade" | "startup" | "periodic" | "key"
                                                 | "repos" | "mirror",   # an earlier change
     "code": <commit or version>, "running": bool,
     "items": {"repo_access": {ok, code, repos: {owner/name: {ok, via, code}}},
               "python": {ok, code, version, repos: {...}}, "engine": {...}, "blender": {ok, code, version, render_s},
               "age" / "tesseract" / "whisper_model": {...},
               "isolation": {ok, code, effect, why},           # 命令隔离, machine-wide (worker/isolation.py)
               "claude_code" / "codex": {ok, code}}}          # login, from the executor probe (worker/probe.py)
Items for a repository are merged over the repositories the worker works on (AGENT_RUNTIME_REPOS when set, else
the server's work_repos, else the legacy default; none = no repository items, and repo_access ok): ok only when ok for every one,
with the per-repository result under `repos`. A failure is an error code; the server decides what to do with it.
"""
import json
import os
import time
from pathlib import Path
from typing import Callable, Optional

from common.executors import GEMINI_SETUP_HINTS
from worker import isolation, runtime, sshkey

SCHEMA = 1
WAIT_CODES = {"MIRROR_MISSING"}     # not something to install: the repository's mirror is not fetched yet
LOGIN_CODES = {"auth": "LOGIN_MISSING", "missing": "EXECUTOR_MISSING", "quota": None, "model": None,
               "timeout": None, "error": None, "ok": None}


def hours() -> float:
    try:
        return max(0.0, float(os.environ.get("AGENT_RUNTIME_SELFCHECK_HOURS") or 6))
    except ValueError:
        return 6.0


def state_path(state_dir: Path) -> Path:
    return Path(state_dir) / "selfcheck.json"


def load(state_dir: Path) -> dict:
    try:
        d = json.loads(state_path(state_dir).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(state_dir: Path, report: dict) -> None:
    p = state_path(state_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(report))
    os.replace(tmp, p)


def trigger(previous: dict, code: Optional[str]) -> str:
    """Why this start runs the check: the machine's first (onboard), new code (upgrade) or an ordinary restart."""
    if not previous:
        return "onboard"
    if code and previous.get("code") != code:
        return "upgrade"
    return "startup"


def due(previous: dict, now: float, every_h: float) -> bool:
    at = previous.get("at")
    return not isinstance(at, (int, float)) or (every_h > 0 and now - at >= every_h * 3600)


def merge_repo_items(per_repo: dict) -> dict:
    """{repo: {item: result}} -> {item: {ok, code, ..., repos: {repo: result}}}."""
    out: dict = {}
    for repo, items in per_repo.items():
        for name, res in items.items():
            if name == "profile" or not isinstance(res, dict):
                continue
            cur = out.setdefault(name, {"ok": True, "code": None, "repos": {}})
            cur["repos"][repo] = res
            if not res.get("ok"):
                cur["ok"] = False
                # a repository waiting for its mirror never hides another one's installable gap
                # (the installer skips MIRROR_MISSING); each repository's own result stays under `repos`
                if not cur["code"] or (cur["code"] in WAIT_CODES and res.get("code") not in WAIT_CODES):
                    cur["code"] = res.get("code")
            for k in ("version", "render_s", "preflight_s", "path"):
                if k in res and k not in cur:
                    cur[k] = res[k]
    return out


def login_items(probe: dict) -> dict:
    """claude_code / codex from the executor probe: logged in or the code of what is missing."""
    out = {}
    for name, r in (probe or {}).items():
        health = (r or {}).get("health")
        if health is None:
            continue
        code = LOGIN_CODES.get(health)
        if name == "gemini" and health != "ok":
            code = code or "GEMINI_" + health.upper()
        out[name] = {"ok": code is None, "code": code, "health": health}
        if name == "gemini" and r.get("setup_code") in GEMINI_SETUP_HINTS:
            out[name].update(ok=False, code="GEMINI_" + r["setup_code"].upper(),
                             detail=GEMINI_SETUP_HINTS[r["setup_code"]])
        if name == "gemini" and health == "model":
            out[name]["detail"] = "本人账号的 agy models 第一列里没有要用的 gemini-* 型号"
    return out


def run(repos: list[str], mirror_of: Callable[[str], Optional[Path]], key_dir: Optional[Path] = None,
        git_base: str = "", probe: Optional[dict] = None, only: Optional[set] = None,
        say: Callable[[str], None] = lambda _: None, check_repo=None, repo_access=None) -> dict:
    """One full check (or only the named items). Blocking: run it in a thread."""
    check_repo = check_repo or runtime.check_repo
    repo_access = repo_access or sshkey.repo_access
    items: dict = {}
    if only is None or "repo_access" in only:
        say("repo_access")
        try:
            items["repo_access"] = repo_access(repos, key_dir, git_base) if repos else \
                {"ok": True, "code": None, "repos": {}}
        except Exception as e:
            items["repo_access"] = {"ok": False, "code": "SELFCHECK_ERROR", "detail": type(e).__name__}
    if only is None:
        per_repo = {}
        for repo in repos:
            try:
                per_repo[repo] = check_repo(repo, mirror_of(repo), say=say)
            except Exception as e:
                per_repo[repo] = {"python": {"ok": False, "code": "SELFCHECK_ERROR", "detail": type(e).__name__}}
        items.update(merge_repo_items(per_repo))
        items.update(login_items(probe or {}))
        say("command isolation")
        items[isolation.ITEM] = isolation.item()
    return items


def run_item(repos: list[str], mirror_of: Callable[[str], Optional[Path]], item: str,
             say: Callable[[str], None] = lambda _: None, check_repo=None) -> Optional[dict]:
    """install one item for every repository that needs it and check it again (blocking: run it in a
    thread). -> the merged result, or None when no repository needs the item any more. A repository without a
    mirror is not installed for: it keeps MIRROR_MISSING until its mirror is fetched."""
    if item == isolation.ITEM:      # of the machine, not of a repository
        say("command isolation")
        return isolation.item(install=True)
    check_repo = check_repo or runtime.check_repo
    per_repo = {}
    for repo in repos:
        mirror = mirror_of(repo)
        if mirror is None:
            per_repo[repo] = {item: {"ok": False, "code": "MIRROR_MISSING"}}
            continue
        try:
            per_repo[repo] = check_repo(repo, mirror, install=True, only={item}, say=say)
        except Exception as e:
            per_repo[repo] = {item: {"ok": False, "code": "SELFCHECK_ERROR", "detail": type(e).__name__}}
    return merge_repo_items(per_repo).get(item)


REPO_ITEMS = ("python", "engine", "blender", "age", "tesseract", "whisper_model")   # what check_repo reports


def repos_of(rep: Optional[dict]) -> list[str]:
    """the repositories a saved report was made for (older reports: the ones repo_access names)."""
    rep = rep or {}
    if isinstance(rep.get("repos"), list):
        return sorted(str(r) for r in rep["repos"])
    return sorted((((rep.get("items") or {}).get("repo_access") or {}).get("repos") or {}))


def report(items: dict, trigger_: str, code: Optional[str], running: bool = False,
           previous: Optional[dict] = None, full: bool = False, repos: Optional[list] = None) -> dict:
    """The heartbeat field. A partial run (repo_access only) keeps the other items of the last full one. A full
    run drops the repository items it no longer reports (e.g. a MIRROR_MISSING for a repository
    this machine no longer works on); the login items, which come from the probe, are kept as before."""
    merged = dict((previous or {}).get("items") or {})
    if full:
        for name in REPO_ITEMS:
            if name not in items:
                merged.pop(name, None)
    merged.update(items)
    out = {"schema": SCHEMA, "at": time.time(), "trigger": trigger_, "code": code, "running": running,
           "items": merged}
    if repos is not None:
        out["repos"] = sorted(repos)
    return out
