"""Where the Git repositories of the other task directories are, kept from round to round.

Before a checkout goes, no other directory may still borrow from it. Finding every nested repository took 48 s on 示例工位
(38 directories, 577,095 files), and a round beside orders has 60 s of work: every round began with the same walk and
ended inside it. The walk is now kept in <work root>/.state/cleanup-repos.json, also half done.

Only the places are remembered. What they point to is read again for every directory that goes."""
import json
import os
import time
from pathlib import Path

from worker import artifacts, cleanup, pace

KEEP = 6 * 3600          # a directory nobody works in
KEEP_BUSY = 600          # one an order is working in, or was when it was walked
MOST = 2000


class Locations:
    def __init__(self, root):
        self.root = Path(root)
        self.file = self.root / ".state/cleanup-repos.json"
        self.found, self.dirty = {}, False
        try:
            data = json.loads(self.file.read_bytes())
            rows = data["rows"] if data.get("version") == 1 else {}
            self.rows = {k: v for k, v in rows.items() if isinstance(v, dict)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.rows = {}

    @staticmethod
    def valid(row, signature, busy, now):
        if not isinstance(row, dict) or type(row.get("at")) not in (int, float):
            return False
        if not all(isinstance(row.get(k), list) and all(isinstance(n, str) and not os.path.isabs(n)
                                                        and ".." not in Path(n).parts for n in row[k])
                   for k in ("found", "left")):
            return False
        seen = row.get("signature")
        if not isinstance(seen, list) or len(seen) != 3 or seen[:2] != signature[:2]:
            return False
        limit = KEEP_BUSY if busy or row.get("busy") is not False else KEEP
        # Work in progress changes the times all the while: only the age counts there.
        return 0 <= now - row["at"] < limit and (busy or seen == signature)

    def of(self, policy, peer):
        """Every place below the directory that can hold a Git pointer. Raises TimeUp with the progress kept."""
        if peer in self.found:
            return self.found[peer]
        key, now = policy.rel(peer), time.time()
        info = peer.lstat()
        signature = [info.st_dev, info.st_ino, cleanup.age(peer)]
        busy = peer.name in policy.busy or peer in policy.in_use
        row = self.rows.get(key)
        if not self.valid(row, signature, busy, now):
            row = dict(at=now, signature=signature, busy=busy, found=[], left=[""])
        if row["left"]:
            self.rows[key], self.dirty = row, True
            self.walk(peer, row)
        self.found[peer] = {peer / name for name in row["found"]}
        return self.found[peer]

    @staticmethod
    def walk(peer, row):
        left, found = row["left"], row["found"]
        while left:
            rel = left[-1]
            dirs, files = [], []
            try:
                with os.scandir(peer / rel) as entries:
                    for entry in entries:
                        (dirs if entry.is_dir(follow_symlinks=False) else files).append(entry.name)
            except (FileNotFoundError, NotADirectoryError):
                dirs = files = ()    # a build in the other directory removed it meanwhile
            left.pop()
            prefix = rel + "/" if rel else ""
            if ".git" in dirs or ".git" in files:
                found.append(prefix + ".git")
            if "HEAD" in files and "objects" in dirs and "refs" in dirs:
                found.append(rel)
            else:
                left.extend(prefix + d for d in dirs
                            if d != ".git" and d.casefold() not in artifacts.REBUILDABLE)
            pace.tick(1 + len(dirs) + len(files))

    def save(self):
        if not self.dirty:
            return
        from worker.storage import _save
        rows = sorted(self.rows.items(), key=lambda kv: kv[1].get("at", 0))[-MOST:]
        try:
            self.file.parent.mkdir(mode=0o700, exist_ok=True)
            _save(self.file, dict(version=1, rows=dict(rows)))
            self.dirty = False
        except OSError:
            pass     # a full disk only costs the next round the same walk


def of(policy):
    if getattr(policy, "repo_locations", None) is None:
        policy.repo_locations = Locations(policy.work)
    return policy.repo_locations


def survey(policy):
    """All directories at once, before the first checkout needs them. Cut short, the next round goes on from there."""
    places = of(policy)
    try:
        with pace.step("references"):
            for peer in cleanup.candidates(policy.work):
                try:
                    places.of(policy, peer)
                except OSError:
                    continue       # reported by the check of the directory that needs to know
    finally:
        places.save()


def saved_parts(worker, path) -> int:
    """How many parts of this directory the server already has, for the receipt."""
    from worker import cloud_space
    try:
        file = cloud_space.state_dir(worker, readonly=True) / "verified-parts" / (path.name + ".json")
        return sum(k != "part_size" for k in json.loads(file.read_bytes()))
    except (cleanup.Keep, OSError, ValueError, TypeError):
        return 0
