"""An upgrade in place is on trial until the new version's first heartbeat has reached the server.

2026-12-24: an idle machine switched in place to a version that could not start there, and stayed away. So the code it
replaces is kept, with a note beside it. ar.py has the note looked at before anything else of the new version is
loaded, by the copy of this file that came with the previous version (ar.py look_back): it counts the starts, and
after STARTS of them without a heartbeat the previous version comes back. The supervisor does the same for a version
that starts but never beats although the server answers. A version that was turned back is not tried again; a newer
one is.

Files, in .ar-runtimes/ of the entry installation: trial.json, previous/ (its code; a git checkout has the commit in
refs/ar-runtime/previous as well), refused.json. Only the standard library is loaded here.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

STARTS = 3
MODULE = "worker/trial.py"
PREVIOUS_REF = "refs/ar-runtime/previous"
REQ = "deploy/requirements-worker.txt"
NOTES = (".package", ".release-version")


def _root(base):
    return Path(base) / ".ar-runtimes"


def _read(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write(path, data):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def pending(base):
    return _read(_root(base) / "trial.json")


def refused(base):
    """{target, version, at} of the version last turned back here, or None."""
    return _read(_root(base) / "refused.json")


def _git(base, *args, timeout=300):
    return subprocess.run(["git", "-C", str(base), *args], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"})


def begin(base, target, selection, parts, commit=None, version=None, previous=None):
    """Before the first file of `base` changes: keep what is there. selection: the runtime in use ("" = base)."""
    root = _root(base)
    root.mkdir(mode=0o700, exist_ok=True)
    if commit:
        done = _git(base, "update-ref", PREVIOUS_REF, commit)
        if done.returncode:
            raise RuntimeError("cannot keep the previous commit")
    kept = root / "previous"
    shutil.rmtree(kept, ignore_errors=True)
    for part in (*parts, *NOTES):
        src, dst = Path(base) / part, kept / part
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
        elif src.exists():
            shutil.copy2(src, dst)
    _write(root / "trial.json", dict(target=target, selection=selection, commit=commit, parts=list(parts), starts=0,
                                       version=version, previous=previous))


def passed(base):
    """The new version has beaten: nothing to go back to any more. Returns the runtime it replaced, if any."""
    root, note = _root(base), pending(base)
    (root / "trial.json").unlink(missing_ok=True)
    shutil.rmtree(root / "previous", ignore_errors=True)
    return (note or {}).get("selection") or ""


def cancel(base):
    (_root(base) / "trial.json").unlink(missing_ok=True)


def restore(base, refuse=True):
    """The previous version back in place. Safe to repeat: the note goes last. False: it could not be done."""
    base, root, note = Path(base), _root(base), pending(base)
    if not note:
        return False
    try:
        req = base / REQ
        tried = req.read_bytes() if req.exists() else b""
        if note.get("commit"):
            from worker import upgrade      # beside this file: normally the previous version's
            try:
                upgrade.git_apply(note["commit"], base, pip=False)
            except upgrade.Blocked:     # cut short halfway: the switch began on a clean tree
                done = _git(base, "checkout", "-q", "-f", note["commit"], "--", *upgrade.GIT_PARTS)
                if done.returncode:
                    raise RuntimeError("checkout failed") from None
                upgrade.git_apply(note["commit"], base, pip=False)
            if note.get("previous"):
                upgrade.write_version(note["commit"], note["previous"], base)
        else:
            kept = root / "previous"
            if not all((kept / part).exists() for part in note["parts"]):
                raise RuntimeError("the previous version is incomplete")
            for part in (*note["parts"], *NOTES):
                src, dst = kept / part, base / part
                if not src.exists():
                    dst.unlink(missing_ok=True)
                    continue
                new, old = dst.with_name(f".{dst.name}.new"), dst.with_name(f".{dst.name}.old")
                for path in (new, old):
                    shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink(missing_ok=True)
                shutil.copytree(src, new) if src.is_dir() else shutil.copy2(src, new)
                if dst.exists():
                    dst.rename(old)
                new.rename(dst)
                shutil.rmtree(old, ignore_errors=True) if old.is_dir() else old.unlink(missing_ok=True)
        if note.get("selection"):
            tmp = root / f".current-{os.getpid()}"
            tmp.write_text(note["selection"] + "\n")
            os.replace(tmp, root / "current")
        if refuse:
            _write(root / "refused.json", dict(target=note["target"], version=note.get("version"),
                                                at=int(time.time())))
        (root / "trial.json").unlink(missing_ok=True)
    except Exception as e:
        print(f"upgrade: cannot go back to the previous version ({type(e).__name__})", flush=True)
        return False
    if req.exists() and req.read_bytes() != tried:
        try:    # the code is back either way; its packages are usually still good enough
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check",
                            "-r", str(req)], check=True, timeout=600)
        except Exception as e:
            print(f"upgrade: packages of the previous version not installed ({type(e).__name__})", flush=True)
    return True


def started(base):
    """ar.py, on each start of the service. True: the previous version is back, start again from the top."""
    note = pending(base)
    if not note:
        return False
    if note.get("starts", 0) >= STARTS:
        print(f"upgrade: no heartbeat after {STARTS} starts, going back to the previous version", flush=True)
        if restore(base):
            return True
    try:
        _write(_root(base) / "trial.json", {**note, "starts": note.get("starts", 0) + 1})
    except OSError:
        pass
    return False


def forgive(base):
    """The service is being stopped before the first heartbeat: that start says nothing."""
    if note := pending(base):
        try:
            _write(_root(base) / "trial.json", {**note, "starts": max(0, note.get("starts", 0) - 1)})
        except OSError:
            pass

