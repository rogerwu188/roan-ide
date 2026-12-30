"""WB-HIST: optional workbench history files, worker side.

History is reference material, never a required input. The lease carries a bounded manifest (id, name, size,
sha256) and a cache scope; the server signs URLs only on request, outside its write lock. Files are reused from a
per-scope, content-addressed cache on this machine after their sha256 is checked again; only what is missing is
downloaded, within a byte and time budget. Nothing here fails a task, unpacks an archive or writes into
attachments/ or outputs/: every problem becomes a warning.

The scope is the server's fingerprint of site, member, project and session, so a cache is never shared across
members, projects or sessions. Lookups go by sha256 and size, never by file name.
"""
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from pathlib import Path

import httpx

from worker import attachments as att
from worker import cleanup

DIR = ".ar-history"          # legacy single directory: never written, emptied or removed any more
DIR_PREFIX = ".ar-history-"  # one managed directory per turn: .ar-history-<task id>
MARKER = ".ar-history-owner.json"
TURN = re.compile(r"t_[0-9a-f]{16}")
MANAGED = re.compile(r"\.ar-history-(t_[0-9a-f]{16}|x[0-9a-f]{16})")
EXCLUDE = ".ar-history-*"    # for .git/info/exclude when the task directory is itself a checkout
CACHE = ".wb-history-cache"
LEDGER = ".wb-cache-owner.json"   # in each scope directory: which files this worker placed there
HEX64 = re.compile(r"[a-f0-9]{64}")
STALE_S = 14 * 86400
# Optional copies (cache writes, downloads, per-turn copies of cache hits) only when the disk keeps at least this
# much free after the actual bytes are written; otherwise that copy is skipped with a note and the order goes on.
KEEP_FREE_BYTES = 2 << 30
SPACE_NOTE = "磁盘余量不足，已跳过部分可选历史副本（不影响本单）。"


class Unavailable(Exception):
    pass


def spec_of(task):
    """The manifest from the lease, or None when absent or malformed (then history is simply not used)."""
    spec = task.get("wb_history")
    if not isinstance(spec, dict) or not HEX64.fullmatch(str(spec.get("scope") or "")):
        return None
    files = []
    for f in spec.get("files") or []:
        if (isinstance(f, dict) and isinstance(f.get("id"), str) and isinstance(f.get("name"), str)
                and isinstance(f.get("size"), int) and f["size"] >= 0
                and HEX64.fullmatch(str(f.get("sha256") or "").lower())):
            files.append(f | {"sha256": f["sha256"].lower()})
    return {"scope": spec["scope"], "files": files[:20],
            "bytes": max(0, int(spec.get("bytes") or 0)), "seconds": max(0, float(spec.get("seconds") or 0))}


def cache_dir(root: Path, scope: str):
    if not HEX64.fullmatch(scope or ""):
        return None
    base, d = root / CACHE, root / CACHE / scope
    if not cleanup.inside(root, base) or not cleanup.inside(root, d):
        return None
    base.mkdir(mode=0o700, exist_ok=True)
    d.mkdir(mode=0o700, exist_ok=True)
    if base.is_symlink() or d.is_symlink() or not d.is_dir():
        return None
    return d


def verified(path: Path, size: int, sha: str, single: bool = False) -> bool:
    """A plain file of this size and sha256. single=True (reusing a cache file): also not hard-linked anywhere
    else, so no other writable name can change the bytes after this check."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISREG(st.st_mode) and st.st_size == size and (not single or st.st_nlink == 1)
            and att.sha256_file(path) == sha)


def room(where: Path, size: int) -> bool:
    """Is there space for `size` more bytes at `where` while keeping KEEP_FREE_BYTES free? Unknown: no."""
    try:
        free = shutil.disk_usage(where).free
    except OSError:
        return False
    return free - max(0, int(size)) >= KEEP_FREE_BYTES


def _no_space(e: OSError) -> bool:
    return e.errno in (errno.ENOSPC, errno.EDQUOT)


def _place(src: Path, target: Path, size: int, sha: str, space=None) -> bool:
    """Copy src to target through a temporary name; target appears only when it checks out.
    Always an independent copy, never a hard link: editing a history copy can never change the original,
    the cache or another copy of the same content. Checked against the disk first (the actual size of the source
    file); with too little room, or when the disk fills up meanwhile, nothing is kept and `space` (a list) gets
    the target's name."""
    try:
        need = os.lstat(src).st_size
    except OSError:
        return False
    if not room(target.parent, max(need, size)):
        if space is not None:
            space.append(target.name)
        return False
    fd, tmp = tempfile.mkstemp(prefix=".in-", dir=target.parent)
    tmp = Path(tmp)
    try:
        try:
            src_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            os.close(fd)
            return False
        try:
            with os.fdopen(src_fd, "rb") as inp, os.fdopen(fd, "wb") as out:
                copied = 0
                while chunk := inp.read(1024 * 1024):
                    copied += len(chunk)
                    if copied > size:   # the source grew past the manifest: not the verified content
                        return False
                    out.write(chunk)
        except OSError as e:
            if not _no_space(e):
                raise
            if space is not None:
                space.append(target.name)
            return False
        if not verified(tmp, size, sha):
            return False
        os.replace(tmp, target)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _ledger(d: Path, scope: str) -> dict:
    """{sha256: size} of files this worker itself put in a scope's cache directory; {} without evidence."""
    try:
        st = os.lstat(d / LEDGER)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1 << 20:
            return {}
        info = json.loads((d / LEDGER).read_text())
    except (OSError, ValueError):
        return {}
    files = info.get("files") if isinstance(info, dict) and info.get("scope") == scope else None
    if not isinstance(files, dict):
        return {}
    return {k: v for k, v in files.items() if HEX64.fullmatch(k) and isinstance(v, int) and v >= 0}


def _write_ledger(d: Path, scope: str, files: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".ledger-", dir=d)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump({"scope": scope, "files": files, "touched": time.time()}, out)
        os.replace(tmp, d / LEDGER)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _own(d: Path, scope: str, sha: str, size: int) -> None:
    files = _ledger(d, scope)
    files[sha] = size
    _write_ledger(d, scope, files)


def _drop_owned(d: Path, scope: str, ledger: dict, keep=()) -> bool:
    """Remove only cache files with evidence: listed in this scope's ledger, a plain file, content unchanged
    (its sha256 is still its name). Anything else - unknown names, links, subdirectories - stays.
    -> True when nothing but the ledger is left."""
    left = False
    for p in list(d.iterdir()):
        if p.name == LEDGER:
            continue
        if p.name in keep:
            left = True
            continue
        size = ledger.get(p.name)
        if size is not None and verified(p, size, p.name):
            p.unlink(missing_ok=True)
            ledger.pop(p.name, None)
        else:
            left = True
    return not left


def remember(root: Path, scope: str, path: Path, size: int, sha: str, space=None) -> bool:
    """Keep a file this worker itself verified (a current input, an uploaded output) for later turns.
    Optional: with too little disk room it is simply not kept (`space` gets its name)."""
    try:
        d = cache_dir(root, scope)
        sha = (sha or "").lower()
        if not d or not HEX64.fullmatch(sha) or path.is_symlink() or not path.is_file():
            return False
        # A cache file hard-linked elsewhere is replaced by an independent copy, never reused.
        if not (verified(d / sha, size, sha, single=True) or _place(path, d / sha, size, sha, space)):
            return False
        _own(d, scope, sha, size)
        return True
    except OSError:
        return False


def plan(root: Path, spec: dict):
    """-> (cache dir, {id: cached path}, [entries to download], [ids not taken]). Prunes the cache to the manifest."""
    d = cache_dir(root, spec["scope"])
    if not d:
        raise Unavailable("cache")
    keep = {f["sha256"] for f in spec["files"]}
    if keep:   # an empty manifest proves nothing about what is still wanted: nothing is removed
        ledger = _ledger(d, spec["scope"])
        if ledger:
            _drop_owned(d, spec["scope"], ledger, keep)
            _write_ledger(d, spec["scope"], ledger)
    now = time.time()
    for other in (root / CACHE).iterdir():   # sessions not touched for a long time
        try:
            if (other == d or other.is_symlink() or not other.is_dir() or not HEX64.fullmatch(other.name)
                    or now - os.lstat(other / LEDGER).st_mtime <= STALE_S):
                continue
            ledger = _ledger(other, other.name)
            if ledger and _drop_owned(other, other.name, ledger):
                os.unlink(other / LEDGER)
                os.rmdir(other)
            elif ledger:
                _write_ledger(other, other.name, ledger)   # what is left is not ours to remove
        except OSError:
            pass
    os.utime(d)
    cached, need, skipped, budget = {}, [], [], spec["bytes"]
    for f in spec["files"]:
        if verified(d / f["sha256"], f["size"], f["sha256"], single=True):
            cached[f["id"]] = d / f["sha256"]
        elif f["size"] <= budget:
            budget -= f["size"]
            need.append(f)
        else:
            skipped.append(f["id"])
    return d, cached, need, skipped


def download(d: Path, files: list, deadline: float, space=None):
    """Blocking. -> ({id: cached path}, [failed ids]). Each file must finish before the shared deadline.
    Each download is checked against the disk first (its manifest size, which also caps what is written);
    with too little room, or when the disk fills up meanwhile, it is skipped and `space` gets its id."""
    got, failed = {}, []
    for f in files:
        target = d / f["sha256"]
        if verified(target, f["size"], f["sha256"], single=True):
            got[f["id"]] = target
            continue
        left = deadline - time.monotonic()
        if left <= 0 or not str(f.get("url") or "").startswith(("https://", "http://")):
            failed.append(f["id"])
            continue
        if not room(d, f["size"]):
            failed.append(f["id"])
            if space is not None:
                space.append(f["id"])
            continue
        fd, tmp = tempfile.mkstemp(prefix=".dl-", dir=d)
        tmp = Path(tmp)
        h, n = hashlib.sha256(), 0
        try:
            with os.fdopen(fd, "wb") as out, httpx.stream(
                    "GET", f["url"], timeout=min(30.0, left), follow_redirects=False,
                    headers={"Accept-Encoding": "identity"}) as r:
                if r.status_code != 200:
                    raise Unavailable(str(r.status_code))
                for chunk in r.iter_bytes(1024 * 1024):
                    n += len(chunk)
                    if n > f["size"] or time.monotonic() > deadline:
                        raise Unavailable("size or time")
                    h.update(chunk)
                    out.write(chunk)
            if n != f["size"] or h.hexdigest() != f["sha256"]:
                raise Unavailable("sha256")
            os.replace(tmp, target)
            _own(d, d.name, f["sha256"], f["size"])
            got[f["id"]] = target
        except (Unavailable, httpx.HTTPError, OSError) as e:
            failed.append(f["id"])
            if isinstance(e, OSError) and _no_space(e) and space is not None:
                space.append(f["id"])
        finally:
            tmp.unlink(missing_ok=True)
    return got, failed


def _owned(entry: Path, scope: str):
    """The manifest of a managed per-turn directory this scope made, or None when ownership is unclear."""
    try:
        st = os.lstat(entry)
        if not stat.S_ISDIR(st.st_mode) or not MANAGED.fullmatch(entry.name):
            return None
        mst = os.lstat(entry / MARKER)
        if not stat.S_ISREG(mst.st_mode) or mst.st_size > 1 << 20:
            return None
        info = json.loads((entry / MARKER).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("scope") != scope or entry.name != DIR_PREFIX + str(info.get("turn")):
        return None
    files = info.get("files")
    if not isinstance(files, dict):
        return None
    return info


def _release(entry: Path, scope: str) -> bool:
    """Remove a managed directory only when every entry in it is a file this scope placed there, unchanged.
    Anything else (links, subdirectories, extra or edited files, a foreign marker) keeps the whole directory."""
    info = _owned(entry, scope)
    if info is None:
        return False
    try:
        names = os.listdir(entry)
        for name in names:
            if name == MARKER:
                continue
            want = info["files"].get(name)
            if not (isinstance(want, dict) and isinstance(want.get("size"), int)
                    and verified(entry / name, want["size"], str(want.get("sha256")))):
                return False
        for name in names:
            if name != MARKER:
                os.unlink(entry / name)
        os.unlink(entry / MARKER)
        os.rmdir(entry)
        return True
    except OSError:
        return False


def turn_name(turn) -> str:
    turn = str(turn or "")
    return turn if TURN.fullmatch(turn) else "x" + os.urandom(8).hex()


def materialize(workdir: Path, spec: dict, available: dict, turn=None, space=None):
    """Place this turn's history files in its own managed directory <workdir>/.ar-history-<turn>, each an
    independent copy of the verified cache file (edits there never reach the cache or the original).
    -> [{path, size, task_id}].

    Never touches anything it cannot prove it made: an empty manifest changes nothing; an earlier turn's managed
    directory of the same scope is removed only when it still holds exactly the verified files listed in its
    marker; a user's own `.ar-history`, a link, a foreign or edited directory is left as it is. Each copy of a cache
    hit is checked against the disk first; one that does not fit is skipped (`space` gets its id)."""
    if not available:
        return []                         # nothing to show: nothing on disk is looked at or changed
    if workdir.is_symlink() or not workdir.is_dir():
        raise Unavailable("unsafe history directory")
    scope = spec["scope"]
    name = DIR_PREFIX + turn_name(turn)
    try:
        earlier = [e for e in workdir.iterdir() if MANAGED.fullmatch(e.name) and e.name != name]
    except OSError:
        earlier = []
    for e in earlier:
        _release(e, scope)
    target = workdir / name
    if target.is_symlink() or target.exists():
        if not _release(target, scope):   # the same turn again (a retry): only its own unchanged files go
            raise Unavailable("history directory of unclear ownership")
    os.mkdir(target, 0o700)
    if not stat.S_ISDIR(os.lstat(target).st_mode):
        raise Unavailable("unsafe history directory")
    plan, taken = [], {MARKER}
    for f in spec["files"]:
        src = available.get(f["id"])
        if src:
            plan.append((f, src, att.safe_local_name(f"{f.get('task_id') or 'history'}-{f['name']}", taken)))
    # The marker is written before any file, so a directory interrupted halfway is still recognisably ours.
    marker = {"scope": scope, "turn": name[len(DIR_PREFIX):],
              "files": {local: {"size": f["size"], "sha256": f["sha256"]} for f, _, local in plan}}
    fd = os.open(target / MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump(marker, out)
    rows = []
    for f, src, local in plan:
        short = []
        if _place(src, target / local, f["size"], f["sha256"], short):
            rows.append({"id": f["id"], "path": f"{name}/{local}", "size": f["size"], "task_id": f.get("task_id")})
        elif short and space is not None:
            space.append(f["id"])
    if not rows:
        _release(target, scope)
    return rows


def note(rows: list, missing: int, low_space: int = 0) -> str:
    out = ""
    if rows:
        out += "\n\n可选历史文件（本机已校验 sha256，压缩包未自动解包，仅供参考，不是本轮附件）：\n"
        out += "\n".join(f"- {r['path']}（{r['size']} 字节，来自 {r['task_id']}）" for r in rows)
    if missing:
        out += (f"\n有 {missing} 份可选历史文件未带入（超出额度、已失效、下载失败、超时或校验不符），本单照常执行；"
                "需要时请提示用户查看原单或重新上传。")
    if low_space:
        out += "\n" + SPACE_NOTE
    return out
