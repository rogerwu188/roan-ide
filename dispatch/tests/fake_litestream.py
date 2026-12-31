#!/usr/bin/env python3
"""Litestream as the HA programs use it, for machines without the real one: whole copies instead of pages, but real
processes, files, signals and exit codes. Only what ha_stream.py calls."""
import json
import os
import re
import signal
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def newest(folder):
    return max((p for p in folder.glob("ltx/0/*.ltx")), default=None)


def publish(db, folders, seen):
    """One file per state of the database, complete before it has its name."""
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)) as source:
        last = newest(folders[-1])
        number = int(last.name[:16], 16) + 1 if last else 1
        part = folders[-1] / "part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.unlink(missing_ok=True)
        with closing(sqlite3.connect(part)) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
    data = part.read_bytes()
    part.unlink()
    if data == seen:
        return seen
    for folder in folders:          # its own record first, then the other machine
        path = folder / "ltx/0" / f"{number:016x}-{number:016x}.ltx"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".tmp").write_bytes(data)
        path.with_suffix(".tmp").rename(path)
    return data


def replicate(config):
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    entry = json.loads(Path(config).read_text())["dbs"][0]
    folders = [Path(entry["meta-path"]), Path(entry["replica"]["path"])]
    seen = None
    while True:
        last = bool(stop)
        try:
            seen = publish(entry["path"], folders, seen)
        except (OSError, sqlite3.Error) as exc:
            print("fake litestream", exc, file=sys.stderr)
            if last:
                return 1
        if last:
            return 0
        time.sleep(.1)


def follow(target, source):
    target, done = Path(target), None
    while True:
        last = newest(source)
        if last and last != done:
            part = target.with_name(target.name + ".part")
            part.write_bytes(last.read_bytes())
            part.rename(target)
            mark = Path(str(target) + "-txid")           # never seen half written: a takeover reads it at any time
            part.write_text(re.match(r"[0-9a-f]{16}", last.name)[0])
            part.rename(mark)
            done = last
        time.sleep(.1)


if __name__ == "__main__":
    if sys.argv[1] == "replicate":
        sys.exit(replicate(sys.argv[sys.argv.index("-config") + 1]))
    follow(sys.argv[sys.argv.index("-o") + 1], Path(sys.argv[-1].removeprefix("file://")))
