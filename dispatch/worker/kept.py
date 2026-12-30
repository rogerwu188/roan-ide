"""What a cleanup round looked at and had to leave (2026-12-24, 示例工位: one directory took 584 s to find 「no push receipt for
HEAD」, the round before had found the same, the next would again). While neither the directory nor what the server says
about its task has changed, the verdict stands for HOURS. It can only keep a directory, never let one go.

<work root>/.state/cleanup-kept.json, at most MOST rows, for one version of the code. A verdict about the moment (in
use, no answer from the remote, no room, out of time) is not remembered."""
import hashlib
import json
import os
import re
import time
from pathlib import Path

HOURS = 6
MOST = 2000
MOMENT = {"cloud_pending", "cloud_unverified", "running", "not_reached", "salvage_deferred", "strip_deferred", "push_failed", "upload_failed",
          "remote_unreachable", "delete_failed", "not_finished", "session_busy", "retention", "snapshot_pending"}
PASSING = re.compile(r"did not answer|cannot list the remote|no room|no space|timed out|disk is filling up|not checked within"
                     r"|changed while|not confirmed|(?:push|upload)_failed|not uploaded|Git LFS upload|unreachable")


def lasting(code, detail) -> bool:
    return bool(code) and code not in MOMENT and not (code == "unknown" and not detail) \
        and not PASSING.search(detail or "")


class Kept:
    def __init__(self, root: Path = None, version: str = ""):
        self.root, self.version = root, str(version or "")
        self.file = Path(root) / ".state/cleanup-kept.json" if root else None
        self.rows, self.skipped, self.asked = {}, 0, False
        try:
            data = json.loads(self.file.read_text()) if self.file else {}
            if data.get("version") == self.version:
                self.rows = {k: v for k, v in data["rows"].items()
                             if isinstance(v, dict) and {"head", "mtime", "reason", "told", "at"} <= set(v)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    @staticmethod
    def look(path: Path, told) -> dict:
        """What a verdict depends on, read without walking the tree."""
        from worker import cleanup
        from worker.clean_policy import head_as_data
        try:
            newest = max(path.lstat().st_mtime, cleanup.age(path))
            out = path / "outputs"
            outputs = sorted([p.name, st.st_size, st.st_mtime_ns]
                             for p in out.iterdir() for st in [p.lstat()]) if out.is_dir() else []
        except OSError:
            return {}
        return {"head": head_as_data(path / "repo")[0] or "", "mtime": newest, "outputs": outputs,
                "told": hashlib.sha256(json.dumps(told, sort_keys=True, default=str).encode()).hexdigest()[:16]}

    def key(self, step: str, path: Path) -> str:
        return step + ":" + (path.relative_to(self.root).as_posix() if self.root and path.is_relative_to(self.root)
                             else str(path))

    def known(self, step: str, path: Path, told=None):
        """The row of a verdict that would only be found again, else None."""
        if self.asked and step != "cloud":   # cloud keys include the complete current tree inventory
            return None
        row = self.rows.get(self.key(step, path))
        ttl = 900 if step == "cloud" else HOURS * 3600
        if not row or not 0 <= time.time() - row["at"] < ttl:
            return None
        now = self.look(path, told)
        if not now or any(now[k] != row.get(k) for k in now):
            return None
        self.skipped += 1
        return row

    def add(self, step: str, path: Path, told, before: dict, code, detail="", **more) -> None:
        """before: look() from before the check. A tree that changed meanwhile was not judged as it is now."""
        key = self.key(step, path)
        self.rows.pop(key, None)
        if (not before or not (lasting(code, detail) or step == "cloud" and code == "push_failed")
                or self.look(path, told) != before):
            return
        self.rows[key] = {**before, "reason": code, "detail": (detail or "")[:300], "at": time.time(), **more}

    def save(self) -> None:
        if self.file is None:
            return
        now = time.time()
        rows = sorted(((k, v) for k, v in self.rows.items() if 0 <= now - v["at"] < HOURS * 3600),
                      key=lambda kv: kv[1]["at"])[-MOST:]
        self.rows = dict(rows)
        try:
            self.file.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": self.version, "rows": self.rows}, ensure_ascii=False))
            os.replace(tmp, self.file)
        except OSError:
            pass


class Sizes:
    """Read the storage scanner's completed records, never its partial walks. Keep a small independent
    checkpoint so a storage rescan or a new cleaner process need not measure a kept directory."""
    def __init__(self, root):
        self.root = Path(root)
        self.file = self.root / ".state/cleanup-sizes.json"
        self.storage = self.file.with_name("storage.json")
        self.rows = self.results = None
        self.dirty = False

    @staticmethod
    def read(path):
        try:
            data = json.loads(path.read_bytes())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, path):
        if self.rows is None:
            data = self.read(self.storage)
            results = data.get("results")
            self.results = results if (isinstance(results, dict) and data.get("root", str(self.root)) == str(self.root)) else {}
            rows = self.read(self.file).get("rows")
            self.rows = rows if isinstance(rows, dict) else {}
        try:
            info = path.lstat()
        except OSError:
            return None
        key = str(path)
        signature = [info.st_dev, info.st_ino, info.st_mtime_ns]
        for source in (self.results, self.rows):
            row = source.get(key)
            if not isinstance(row, dict) or row.get("skipped") or not isinstance(row.get("signature"), list):
                continue
            if row["signature"][:3] != signature:
                continue
            size, links = row.get("bytes"), row.get("links", {})
            if (type(size) is not int or size < 0 or not isinstance(links, dict)
                    or any(type(n) is not int or n < 0 for n in links.values())):
                continue
            size += sum(links.values())
            if source is self.results:
                item = {"signature": signature, "bytes": size}
                if self.rows.get(key) != item:
                    self.rows[key] = item
                    self.dirty = True
            return size
        return None

    def record(self, path, size):
        """Reuse the completed scan for prioritization. Never a proof of safe deletion."""
        self.get(path)
        info = path.lstat()
        self.rows[str(path)] = {"signature": [info.st_dev, info.st_ino, info.st_mtime_ns], "bytes": size}
        self.dirty = True

    def save(self):
        if not self.dirty:
            return
        from worker.storage import _save
        try:
            _save(self.file, {"version": 1, "rows": dict(list(self.rows.items())[-MOST:])})
        except OSError:
            pass
