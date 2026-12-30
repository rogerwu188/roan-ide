"""an earlier change (2026-12-23): the worker's own repository (<install dir>/.git) keeps only what the worker needs.

示例工位: 15.4 GiB of .git for a few MiB of code. The checkout there was made with `fetch = +refs/heads/*`, so every bare
`git fetch` by hand brought all branches of the repository (media included), and nothing ever took them out again.

A repository over the threshold (AGENT_RUNTIME_REPO_SLIM_MB, default 1024; 0 = off) becomes a shallow one. Kept:
- complete: HEAD, the commit the code paths are at, the tip of ar-release, everything any index holds;
- everything no branch or tag of origin has (local branches, stashes, detached work trees): never lost. Also what only
  a reflog still names (after a reset, rebase or amend) or a remote-tracking ref (its branch deleted on origin):
  refs/ar-slim/kept/<commit> holds it from then on (`git for-each-ref refs/ar-slim/kept`);
- with other work trees on this repository (示例工位: the release watcher runs in one) nothing is cut: ar-release and
  refs/ar-site stay complete (the watcher's notes and rollback need them), the rest of the history in use without
  file contents. A sparse work tree keeps the files it has checked out; Git fetches others on demand (partial clone).
- with other work trees every local branch and all reflogs stay as well; only the entries that name a commit which went
  (origin has it) are taken out, as Git complains about those. The worker's own repository alone: reflogs expire.
- the remote-tracking refs people use, and the fetch setting for them: ar-release, origin's default branch, the branches
  of the work trees, upstreams of local branches, and what a reflog shows being pulled, fetched by name or checked out
  (示例工位: a detached work tree lived on `pull origin main`, and origin/main was gone after the first round).
Other refs go (listed in <git dir>/ar-slim-dropped-refs), and the fetch setting names only the branches in use.

How: the wanted objects are packed beside the store (no gc of the whole), that pack is checked on its own, then
added; the shallow cut and the refs follow; the old packs are renamed aside, the repository is checked again, and only
then are they deleted. The repository is usable at every point in between; a failure puts it all back, and what a killed
process left is put back by the next round. No file of the work tree and no index is written. An upgrade and this
exclude each other (upgrade.repo_lock).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from common import config
from worker import pace, storage, upgrade

GIB, MIB = 2**30, 2**20
THRESHOLD_MB = 1024
MIN_GAIN = 0.2                 # less than this share to win: not worth a rewrite (nor one every round)
SPARE = 256 * MIB              # free space that must be left besides twice the estimate of the new pack
TIMEOUT_S = 600
NAME = "执行器仓库"
WORK = "ar-slim"               # inside the git dir: the new pack, then the old objects until the last check
DROPPED = "ar-slim-dropped-refs"
RELEASE = "ar-release"
ORIGIN = "refs/remotes/origin/"
CURRENT = upgrade.CURRENT_REF
BUSY = ("index.lock", "HEAD.lock", "config.lock", "packed-refs.lock", "shallow.lock", "gc.pid", "MERGE_HEAD",
        "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")
SHA = re.compile(r"[0-9a-f]{40}")
HELD = "refs/ar-slim/kept/"
HELD_MAX = 2000                # commits only a reflog names, the latest first; a repository beyond this is not normal
ENTRY = re.compile(rb"([0-9a-f]{40}) ([0-9a-f]{40}) [^\t\n]*?(\d+) [-+]\d{4}(?=\t|$)")
NONE = b"0" * 40


class Skip(Exception):
    """Left as it was; the text is the reason on the card."""


def threshold() -> int:
    try:
        return max(0, int(config.get("AGENT_RUNTIME_REPO_SLIM_MB") or THRESHOLD_MB)) * MIB
    except (TypeError, ValueError):
        return THRESHOLD_MB * MIB


def size_text(n: int) -> str:
    return f"{n / GIB:.2f} GiB" if n >= GIB else f"{n / MIB:.0f} MiB"


def _git(repo, *args, stdin=None, check=True, network=False) -> str:
    """Never fetches a missing object by itself (network=False): a check must see that it is missing."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR")}
    env |= {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"}
    if not network:
        env |= {"GIT_ALLOW_PROTOCOL": "none", "GIT_NO_LAZY_FETCH": "1"}
    try:
        p = subprocess.run(pace.quiet(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
                                       "-c", "maintenance.auto=false", "-c", "core.quotePath=true", *args]),
                           env=env, capture_output=True, text=True, errors="surrogateescape", timeout=TIMEOUT_S,
                           **({"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}))
    except subprocess.TimeoutExpired as e:
        raise Skip(f"git {args[0]} 超时") from e
    if check and p.returncode != 0:
        raise Skip(f"git {args[0]} 出错：{p.stderr.strip()[-80:]}")
    return p.stdout if p.returncode == 0 else ""


def _lines(items) -> str:
    return "".join(f"{x}\n" for x in items)


def _walk(repo, revs, *args) -> tuple[list[str], set[str]]:
    """rev-list over revs -> (object ids it printed, ids that are not in this repository)."""
    revs = list(revs)
    if not any(not r.startswith("^") for r in revs):
        return [], set()
    here, missing = [], set()
    for line in _git(repo, "rev-list", "--missing=print", *args, "--stdin", stdin=_lines(revs)).splitlines():
        (missing.add(line[1:41]) if line.startswith("?") else here.append(line.split(" ", 1)[0]))
    return here, missing


# ------------------------------------------------------------------ what is there

def _refs(repo) -> dict:
    """{name: (object id, symbolic target or '')}"""
    out = {}
    for line in _git(repo, "for-each-ref", "--format=%(objectname) %(refname) %(symref)").splitlines():
        sha, name, *target = line.split(" ")
        out[name] = (sha, target[0] if target else "")
    return out


def _trees(repo) -> list[dict]:
    """The work trees of this repository, its own first: path, head, branch, live (its directory is there), sparse."""
    out = []
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            out.append({"path": value, "head": None, "branch": None})
        elif key == "HEAD" and SHA.fullmatch(value) and value.strip("0"):
            out[-1]["head"] = value
        elif key == "branch":
            out[-1]["branch"] = value
    for tree in out:
        tree["live"] = os.path.lexists(os.path.join(tree["path"], ".git"))
        tree["sparse"] = tree["live"] and \
            _git(tree["path"], "config", "--bool", "core.sparseCheckout", check=False).strip() == "true"
    if not out or not out[0]["live"] or not out[0]["head"]:
        raise Skip("读不出当前提交")
    return out


def _log_files(dot: Path) -> list[tuple[Path, Path]]:
    """Every reflog of the repository and of its work trees, with the ref it is about."""
    out = []
    for base in (dot, *(p for p in (dot / "worktrees").glob("*") if p.is_dir())):
        for at, _dirs, names in pace.walk(base / "logs"):
            out += [(Path(at) / n, base / (Path(at) / n).relative_to(base / "logs")) for n in names]
    return out


def _logged(dot: Path) -> dict:
    """{commit: when a reflog last named it}"""
    out = {}
    for path, _ref in _log_files(dot):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        for line in data.split(b"\n"):
            entry = ENTRY.match(line)
            for sha in {entry[1], entry[2]} - {NONE} if entry else ():
                out[sha.decode()] = max(out.get(sha.decode(), 0), int(entry[3]))
    return out


def _commits_here(repo, shas) -> list[str]:
    return _git(repo, "rev-list", "--no-walk", "--ignore-missing", "--missing=allow-any", "--stdin",
                stdin=_lines(sorted(shas))).split() if shas else []


def _trim_logs(repo: Path, dot: Path, work: Path) -> None:
    """Take out the entries that name a commit which is not here any more, as `git reflog delete --rewrite` does."""
    seen = {s.encode() for s in _logged(dot)}
    gone = seen - {s.encode() for s in _commits_here(repo, [s.decode() for s in seen])}
    for path, ref in _log_files(dot) if gone else ():
        if not any(sha in gone for m in map(ENTRY.match, path.read_bytes().split(b"\n")) if m for sha in m.group(1, 2)):
            continue
        lock = ref.with_name(ref.name + ".lock")                     # Git's own lock for this ref and its log
        lock.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            continue                                                 # in use now: the old entries only cause a warning
        try:
            out, last = [], NONE
            for line in path.read_bytes().splitlines(keepends=True):
                entry = ENTRY.match(line.rstrip(b"\n"))
                if entry and entry[2] in gone:
                    continue
                if entry:
                    line = (last if entry[1] in gone else entry[1]) + line[40:]
                    last = entry[2]
                out.append(line)
            tmp = work / "log"
            tmp.write_bytes(b"".join(out))
            shutil.copymode(path, tmp)
            os.replace(tmp, path)
        finally:
            lock.unlink()


def _busy(dot: Path) -> None:
    for base in (dot, *(p for p in (dot / "worktrees").glob("*") if p.is_dir())):
        for name in BUSY:
            if os.path.lexists(base / name):
                raise Skip(f"git 正在操作（{name}）")


def _state(repo: Path, trees) -> list:
    """What must be the same before and after: every work tree's commit, index and state of its files."""
    out = [upgrade.git_state(repo)]
    for tree in trees:
        if tree["live"]:
            out.append((tree["path"], tree["head"], tree["branch"],
                        _git(tree["path"], "ls-files", "-s", "-t"),
                        _git(tree["path"], "status", "--porcelain", "--no-renames", "--untracked-files=no")))
        else:
            out.append((tree["path"], tree["head"], tree["branch"]))
    return out


def _store(objects: Path) -> list[Path]:
    """Every file of the object store as it is now (what arrives later is not on the list, so it stays)."""
    files = [p for p in (objects / "pack").glob("*") if p.is_file()]
    files += [p for d in objects.iterdir() if re.fullmatch("[0-9a-f]{2}", d.name) for p in d.iterdir() if p.is_file()]
    info = objects / "info"
    files += [p for p in (info / "commit-graph", info / "packs") if p.is_file()]
    files += [p for p in (info / "commit-graphs").glob("*") if p.is_file()]
    # readers look at these two before the packs they speak of
    return sorted(files, key=lambda p: not p.name.startswith(("multi-pack-index", "commit-graph")))


# ------------------------------------------------------------------ what stays

def _published(repo: Path, dot: Path, work: Path, tips: set) -> list[str]:
    """Commits here that origin has: its tips, and for a tip that is not here (the branch moved on) what it has of
    ours behind it. For that the commits alone, no files, are fetched into a throwaway repository. If that fails,
    the commits behind such a tip count as nowhere else: more is kept, nothing is lost."""
    known = set(_commits_here(repo, tips))
    new = sorted(tips - known)
    if not new:
        return sorted(known)
    probe = work / "tips.git"
    try:
        _git(work, "init", "--quiet", "--bare", "--template=", str(probe))
        (probe / "objects/info/alternates").write_text(str((dot / "objects").resolve()) + "\n")
        if (dot / "shallow").exists():
            shutil.copyfile(dot / "shallow", probe / "shallow")
        _git(probe, "config", "remote.origin.url", _git(repo, "config", "remote.origin.url").strip())
        _git(probe, "fetch", "--quiet", "--no-tags", "--filter=tree:0", "--stdin", "origin", stdin=_lines(new),
             network=True)
        behind = _walk(probe, [*new, *("^" + s for s in known)])[0]
        return sorted(known | set(_commits_here(repo, behind)))
    except (Skip, OSError):
        return sorted(known)
    finally:
        shutil.rmtree(probe, ignore_errors=True)


def _named_in_logs(dot: Path) -> set[str]:
    """Branches of origin the reflogs speak of: `pull origin main`, `fetch -q origin main`, `moving from … to
    origin/main`, `merge origin/main`. Words that are no branch may be among them: the caller checks."""
    out = set()
    for path, _ref in _log_files(dot):
        try:
            data = path.read_text(errors="replace")
        except FileNotFoundError:
            continue
        for line in data.split("\n"):
            said = line.partition("\t")[2]
            if said.startswith("commit"):
                continue                                             # what follows is the title of a commit
            out.update(re.findall(r"(?<![^\s/])origin/([^\s~^:@]+)", said))
            words = said.split()
            if words and words[0] in ("pull", "fetch") and "origin" in words:
                for word in words[words.index("origin") + 1:]:
                    out.add(word.lstrip("+").split(":")[0].removeprefix("refs/heads/"))
                    if word.endswith(":"):
                        break                                        # the command ends here, the outcome follows
    return out


def _tracked(repo: Path, dot: Path, refs: dict, trees: list, remote: dict) -> tuple[dict, list[str]]:
    """(remote-tracking refs that stay, the fetch setting). A branch the setting names keeps the ref it has."""
    head = refs.get(ORIGIN + "HEAD", ("", ""))[1].removeprefix(ORIGIN)
    default = next((b for b in (head, "main", "master") if b and "refs/heads/" + b in remote), None)
    fixed = [b for b in (RELEASE, default) if b]
    wanted = {t["branch"].removeprefix("refs/heads/") for t in trees if t["branch"]} | _named_in_logs(dot)
    settings = {}
    for line in _git(repo, "config", "--get-regexp", r"^branch\..*\.(remote|merge)$", check=False).splitlines():
        key, _, value = line.partition(" ")
        settings[key] = value
    for key, value in settings.items():
        branch = key[len("branch."):].removesuffix(".merge")
        if key.endswith(".merge") and "refs/heads/" + branch in refs and \
                settings.get(f"branch.{branch}.remote") == "origin":
            wanted.add(value.removeprefix("refs/heads/"))

    old = _git(repo, "config", "--get-all", "remote.origin.fetch", check=False).splitlines()
    spec = re.compile(r"\+?refs/heads/([^:*]+)(\*?):" + ORIGIN + r"\1\2")
    chosen = {m[1]: line for line in old if (m := spec.fullmatch(line))}   # somebody asked for these by name
    everything = any(re.fullmatch(r"\+?refs/heads/\*:" + ORIGIN + r"\*", line) for line in old)

    names = dict.fromkeys([*fixed, *sorted(chosen), *sorted(wanted - {"HEAD"})])
    kept = {ORIGIN + b: refs[ORIGIN + b][0] for b in names if ORIGIN + b in refs}
    kept |= {n: sha for n, (sha, target) in refs.items() if n == ORIGIN + "HEAD" and target in kept}
    fetch = []
    for b in names:
        if "refs/heads/" + b not in remote or not (ORIGIN + b in kept or b in chosen or b == RELEASE
                                                   or (everything and b == default)):
            continue
        # A bare `git fetch` fails as a whole when a branch it names is gone from origin; a pattern is only skipped.
        end = "" if b in fixed else "*"
        fetch.append(f"+refs/heads/{b}{end}:{ORIGIN}{b}{end}")
    return kept, fetch


def _plan(repo: Path, dot: Path, work: Path, refs: dict, trees: list, logged: dict) -> dict:
    remote = {}
    for line in _git(repo, "ls-remote", "origin", network=True).splitlines():
        sha, _, name = line.partition("\t")
        remote[name] = sha                          # a tag also has "<name>^{}", the commit it names
    tips = {sha for name, sha in remote.items() if name.startswith("refs/heads/") or name.endswith("^{}")
            or (name.startswith("refs/tags/") and name + "^{}" not in remote)}
    if not tips:
        raise Skip("读不到远端分支")
    # the tips of origin this repository has: what they reach can be fetched again, nothing else can
    published = ["^" + s for s in _published(repo, dot, work, tips)]

    local = {n: s for n, (s, target) in refs.items() if not n.startswith(ORIGIN) and not target}
    stashes = _git(repo, "log", "-g", "--format=%H", "refs/stash").split() if "refs/stash" in refs else []
    heads = [t["head"] for t in trees if t["head"]]

    def only_here(shas, *args):
        return _walk(repo, [*shas, *published], *args)

    # what no ref holds: the commits of the reflogs, and remote-tracking refs whose branch is gone from origin
    named = [*local.values(), *stashes, *heads]
    when = {s: 0 for n, (s, _t) in refs.items() if n.startswith(ORIGIN)} | logged
    loose = set(_commits_here(repo, when))
    loose = (loose & set(only_here(loose)[0])) - set(only_here(named)[0])
    latest = sorted(loose, key=lambda s: (-when[s], s))
    chosen = latest[:HELD_MAX]
    lines = _git(repo, "rev-list", "--parents", "--missing=allow-any", "--stdin",
                 stdin=_lines([*chosen, *published])).splitlines() if chosen else []
    over = len(loose - {line.split()[0] for line in lines})
    inner = {p for line in lines for p in line.split()[1:]}
    held = {HELD + s: s for s in chosen if s not in inner}           # the others are reached from these

    here, lost = only_here([*named, *chosen], "--objects")
    keep = set(here)
    # and both sides of what those commits changed, so `git show` works without origin too
    ours = only_here([*named, *chosen])[0]
    for line in _git(repo, "diff-tree", "--stdin", "--root", "-r", "-m", "--raw", "--no-renames", "--no-abbrev",
                     stdin=_lines(ours)).splitlines() if ours else ():
        if line.startswith(":"):
            old_mode, mode, old, new = line[1:].split(" ")[:4]
            keep.update(s for m, s in ((old_mode, old), (mode, new)) if m not in ("000000", "160000"))
    borders = {s[1:] for s in only_here([*named, *chosen], "--boundary")[0] if s.startswith("-")}

    in_use = {t["branch"] for t in trees if t["branch"]}
    shared = any(t["live"] for t in trees[1:])
    kept_refs = {}
    for name, sha in local.items():
        if (name in in_use or name in ("refs/stash", CURRENT) or (shared and name.startswith(("refs/ar-site/", "refs/heads/")))
                or (name.startswith("refs/tags/") and remote.get(name) != sha) or only_here([sha])[0]):
            kept_refs[name] = sha
    tip = ORIGIN + RELEASE
    tracked, fetch = _tracked(repo, dot, refs, trees, remote)
    kept_refs |= tracked

    code = (upgrade.git_state(repo) or {}).get("sha")
    whole = {trees[0]["head"], *([code] if code else []), *(kept_refs[n] for n in (tip, CURRENT) if n in kept_refs),
             *(t["head"] for t in trees[1:] if t["live"] and t["head"] and not t["sparse"])}
    part = {*borders, *kept_refs.values(), *held.values(), *(h for h in heads if h not in whole)} - whole
    history = [s for n, s in kept_refs.items() if shared and (n == tip or n.startswith("refs/ar-site/"))]
    # Other work trees pull and compare: a cut at one kept commit would hide what lies behind it from another. The
    # commits and directories of all branches are small (示例工位: 22 MB); file contents are what takes the space.
    depth = () if shared else ("--no-walk",)
    for revs, args in ((whole, ("--no-walk",)), (history, ()), (part | whole, (*depth, "--filter=blob:none"))):
        here, gone = _walk(repo, revs, "--objects", *args)
        keep.update(here)
        lost |= gone

    light, gone = _walk(repo, part | whole if shared else part, "--objects", *depth)
    later = set(light) | gone                       # may be left out: origin has them
    for tree in trees:
        if tree["live"]:
            for line in _git(tree["path"], "ls-files", "-s", "-t").splitlines():
                tag, mode, sha = line.split(None, 3)[:3]
                if mode != "160000" and not (tag == "S" and sha in later) and sha not in lost:
                    keep.add(sha)
    already = _git(repo, "config", "--bool", "remote.origin.promisor", check=False).strip() == "true"
    if lost and not already:
        raise Skip("仓库本来就缺对象")

    rows, absent = {}, set()
    for line in _git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize:disk)",
                     stdin=_lines(sorted(keep))).splitlines():
        sha, kind, *size = line.split(" ")
        if kind == "missing":
            absent.add(sha)
        else:
            rows[sha] = (kind, int(size[0]))
    if absent and not already:
        raise Skip("仓库本来就缺对象")
    omitted = (later - set(rows)) | lost | absent
    commits = [s for s, (kind, _) in rows.items() if kind == "commit"]
    cut = {s for s in (dot / "shallow").read_text().split() if s in rows} if (dot / "shallow").exists() else set()
    for line in _git(repo, "rev-list", "--no-walk", "--parents", "--missing=allow-any", "--stdin",
                     stdin=_lines(commits)).splitlines() if commits else ():
        sha, *parents = line.split()
        if any(p not in rows for p in parents):
            cut.add(sha)
    return {"objects": sorted(rows), "bytes": sum(n for _, n in rows.values()), "omitted": omitted,
            "partial": bool(omitted) or already, "shallow": sorted(cut), "refs": kept_refs,
            "new_refs": held | ({CURRENT: code} if code and CURRENT not in refs else {}),
            "held": len(chosen), "over": over, "shared": shared,
            "roots": sorted(whole | part | set(heads)), "code": code,
            "fetch": fetch}


# ------------------------------------------------------------------ the new store, checked on its own

def _missing_ok(repo, plan, revs) -> None:
    _, missing = _walk(repo, revs, "--objects")
    if missing - plan["omitted"]:
        raise Skip(f"核对不通过：缺 {len(missing - plan['omitted'])} 个对象")


def _build(repo: Path, work: Path, plan: dict) -> list[Path]:
    new = work / "new.git"
    _git(work, "init", "--quiet", "--bare", "--template=", str(new))
    name = _git(repo, "-c", "pack.threads=2", "-c", "pack.windowMemory=256m", "pack-objects", "-q",
                str(new / "objects/pack/pack"), stdin=_lines(plan["objects"])).strip()
    pack = new / f"objects/pack/pack-{name}.pack"
    if not SHA.fullmatch(name) or not pack.is_file():
        raise Skip("新对象包没有生成")
    if plan["partial"]:
        pack.with_suffix(".promisor").write_text("")
        _git(new, "config", "remote.origin.url", "https://example.invalid/none")
        _git(new, "config", "remote.origin.promisor", "true")
    if plan["shallow"]:
        (new / "shallow").write_text(_lines(plan["shallow"]))
    _git(new, "verify-pack", str(pack.with_suffix(".idx")))          # reads it all: every object, its checksum
    held = {line.split()[0] for line in _git(new, "cat-file", "--batch-all-objects", "--batch-check").splitlines()}
    if held != set(plan["objects"]):
        raise Skip("新对象包和清单不一致")
    _missing_ok(new, plan, [*plan["roots"], *plan["refs"].values(), *plan["new_refs"].values()])
    return sorted(pack.parent.glob(f"pack-{name}.*"), key=lambda p: p.suffix == ".idx")   # the index last


# ------------------------------------------------------------------ in place

def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".ar-tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _put_back(repo: Path, dot: Path, work: Path) -> None:
    """The old objects and the refs that went, as they were. Also what a process killed halfway left behind."""
    aside = work / "old"
    if aside.is_dir():
        for base, _dirs, files in pace.walk(aside):
            for name in files:
                src = Path(base) / name
                dst = dot / "objects" / src.relative_to(aside)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists():
                    os.rename(src, dst)
    try:
        refs = json.loads((work / "refs.json").read_text())
    except (OSError, ValueError):
        return
    now = _refs(repo)
    plain = [f"create {n} {s}" for n, (s, target) in refs.items() if n not in now and not target]
    if plain:
        _git(repo, "update-ref", "--stdin", stdin=_lines(plain))
    for name, (_sha, target) in refs.items():
        if name not in now and target:
            _git(repo, "symbolic-ref", name, target)
    logs = work / "logs"
    if logs.is_dir():
        for base, _dirs, files in pace.walk(logs):
            for name in files:
                src = Path(base) / name
                dst = dot / "logs/refs" / src.relative_to(logs)
                if not dst.exists() or dst.stat().st_size < src.stat().st_size:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)


def _recover(repo: Path, dot: Path) -> None:
    work = dot / WORK
    if work.is_symlink():
        raise Skip("临时目录是链接")
    if work.is_dir():
        if (work / "checked").exists():
            _trim_logs(repo, dot, work)
        else:
            _put_back(repo, dot, work)
        shutil.rmtree(work)


def _swap(repo: Path, dot: Path, work: Path, plan: dict, refs: dict, trees: list, before: list, files: list,
          store: list[Path], logged: dict) -> None:
    old_config = (dot / "config").read_bytes()
    old_shallow = (dot / "shallow").read_bytes() if (dot / "shallow").exists() else None
    gone = {n: v for n, v in refs.items() if n not in plan["refs"]}
    if (dot / "logs/refs").is_dir():
        shutil.copytree(dot / "logs/refs", work / "logs")
    (work / "refs.json").write_text(json.dumps(gone))
    added = []
    try:
        for src in files:                                            # 1. the new pack, beside the old ones
            dst = dot / "objects/pack" / src.name
            if not dst.exists():
                os.rename(src, dst)
                added.append(dst)
        if plan["partial"]:
            _git(repo, "config", "remote.origin.promisor", "true")
            _git(repo, "config", "remote.origin.partialclonefilter", "blob:none")
        if plan["fetch"]:                                            # a bare `git fetch` brings these branches only
            _git(repo, "config", "--replace-all", "remote.origin.fetch", plan["fetch"][0])
            for spec in plan["fetch"][1:]:
                _git(repo, "config", "--add", "remote.origin.fetch", spec)
        _git(repo, "config", "remote.origin.tagOpt", "--no-tags")
        if plan["shallow"]:                                          # 2. the cut, then the refs beyond it
            _write(dot / "shallow", _lines(plan["shallow"]))
        text = _lines(f"option no-deref\ndelete {n}" + ("" if target else f" {sha}") for n, (sha, target) in gone.items())
        text += _lines(f"create {n} {s}" for n, s in plan["new_refs"].items())
        if text:
            _git(repo, "update-ref", "--stdin", stdin=text)
        fresh = {p.name for p in files}
        for path in store:                                           # 3. the old objects, aside
            if path.parent.name == "pack" and path.name in fresh:
                continue
            dst = work / "old" / path.relative_to(dot / "objects")
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(path, dst)
            except FileNotFoundError:
                pass                                                 # Git itself packed or removed it meanwhile
        _check(repo, dot, plan, refs, trees, before, logged)                 # 4. without them
        (work / "checked").write_text("")
    except BaseException:
        _put_back(repo, dot, work)
        _write_bytes(dot / "config", old_config)
        if old_shallow is not None:
            _write_bytes(dot / "shallow", old_shallow)
        elif plan["shallow"]:
            (dot / "shallow").unlink(missing_ok=True)
        _git(repo, "update-ref", "--stdin", stdin=_lines(f"delete {n}" for n in plan["new_refs"]), check=False)
        for path in added:
            path.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
        raise


def _write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".ar-tmp")
    tmp.write_bytes(data)
    shutil.copymode(path, tmp) if path.exists() else None
    os.replace(tmp, path)


def _check(repo: Path, dot: Path, plan: dict, refs: dict, trees: list, before: list,
           logged: dict) -> None:
    now_refs, now_trees = _refs(repo), _trees(repo)
    want = {n: refs[n] for n in plan["refs"]} | {n: (s, "") for n, s in plan["new_refs"].items()}
    if now_refs != want or now_trees != trees or not _logged(dot).keys() <= logged.keys():
        raise Skip("期间有人动了仓库")
    if _state(repo, now_trees) != before:
        raise Skip("瘦身后状态不一致")
    _missing_ok(repo, plan, [*plan["roots"], *(s for s, _ in now_refs.values())])
    _busy(dot)


def slim(repo: Path, limit: int, borrowed=(), told: dict = None) -> tuple[int, int]:
    """-> (bytes before, bytes after); (n, n): nothing to do. Skip: left as it was, and why.
    told gets held / over: how many commits only a reflog named were kept, and how many were beyond HELD_MAX."""
    dot = repo / ".git"
    if dot.is_symlink() or not dot.is_dir():
        return 0, 0                                                  # installed from the package, or a linked work tree
    try:
        with upgrade.repo_lock(repo, wait=0):
            _recover(repo, dot)
            size = storage.tree_bytes(dot, set())
            if not limit or size < limit:
                return size, size
            if (dot / "objects/info/alternates").exists() or str((dot / "objects").resolve()) in borrowed:
                raise Skip("和别的仓库共用对象")
            _busy(dot)
            store, refs, trees = _store(dot / "objects"), _refs(repo), _trees(repo)
            logged, before = _logged(dot), _state(repo, trees)
            work = dot / WORK
            work.mkdir()
            try:
                plan = _plan(repo, dot, work, refs, trees, logged)
                if plan["bytes"] > size * (1 - MIN_GAIN):
                    shutil.rmtree(work)
                    return size, size                                # it is all in use
                need, free = 2 * plan["bytes"] + SPARE, shutil.disk_usage(dot).free
                if free < need:
                    raise Skip(f"余量不足：要 {size_text(need)}，只有 {size_text(free)}")
                files = _build(repo, work, plan)
                _busy(dot)
                if _refs(repo) != refs or _trees(repo) != trees or _state(repo, trees) != before \
                        or _logged(dot) != logged:
                    raise Skip("期间有人动了仓库")
            except BaseException:
                shutil.rmtree(work, ignore_errors=True)
                raise
            _swap(repo, dot, work, plan, refs, trees, before, files, store, logged)
            if told is not None:
                told.update({k: plan[k] for k in ("held", "over")})
            with (dot / DROPPED).open("a") as out:                   # how to get one back: git fetch origin <commit>
                out.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                out.writelines(f"{sha} {n}\n" for n, (sha, _t) in refs.items() if n not in plan["refs"])
            if not plan["shared"]:
                for name in ("HEAD", *plan["refs"]):
                    if name != "refs/stash":
                        _git(repo, "reflog", "expire", "--expire=now", name, check=False)
            _trim_logs(repo, dot, work)
            shutil.rmtree(work)
            return size, storage.tree_bytes(dot, set())
    except upgrade.RepoBusy:
        raise Skip("升级正在进行") from None


def sweep(repo: Path = upgrade.INSTALL_DIR, borrowed=()) -> dict:
    """The receipt row, or {} when the repository is below the threshold: 「执行器仓库：15.37 GiB → 0.21 GiB」."""
    repo, told = Path(repo), {}
    try:
        before, after = slim(repo, threshold(), borrowed, told)
    except (Skip, OSError, ValueError, subprocess.SubprocessError) as e:
        why = str(e) if isinstance(e, Skip) else type(e).__name__
        size = storage.tree_bytes(repo / ".git", set())
        return {"name": NAME, "removed": 0, "freed_bytes": 0, "skipped": 1,
                "line": f"{NAME}：{size_text(size)}，本轮未收（{why}），保持原样，下轮再试"[:200]}
    if after >= before:
        return {}
    return {"name": NAME, "removed": 1, "freed_bytes": before - after, "skipped": 0,
            "line": f"{NAME}：从 {size_text(before)} 收到 {size_text(after)}"
                    + (f"；保留只在 reflog 里的提交 {told['held']} 个" if told.get("held") else "")
                    + (f"；另有 {told['over']} 个更早的 reflog 提交未保留" if told.get("over") else "")}
