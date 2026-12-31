"""SQLite backup and restore for the local site."""
from __future__ import annotations
import errno, fcntl, itertools, os, secrets, shutil, sqlite3, stat, sys, tempfile, threading, time
from array import array
from contextlib import closing, contextmanager, nullcontext, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Layout

HERE = Path(__file__).resolve().parent

def _audit():
    # cloudctl also runs directly under the system interpreter.
    if str(HERE.parents[1]) not in sys.path:
        sys.path.insert(0, str(HERE.parents[1]))
    from common import audit_log
    return audit_log

CORE_TABLES = ("workers", "tasks", "events", "sessions")   # every restorable system database has these real tables

SERVICE_USER = "agent-runtime"

def die(msg: str, code: int = 1):
    print(f"cloudctl: {msg}", file=sys.stderr)
    sys.exit(code)

def say(msg: str) -> None:
    print(f"[cloudctl] {msg}", flush=True)

def utcnow() -> datetime:
    return datetime.now(timezone.utc)

def chown_service(path: Path, lay: Layout, group: str = SERVICE_USER) -> None:
    if lay.mode == "system":
        shutil.chown(path, SERVICE_USER, group)

def write_private(path: Path, text: str, lay: Layout, owner: str = "service") -> None:
    """Write via a 0600 temp file in the same directory + rename: never world-readable, never partial."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if owner == "service":
            chown_service(Path(tmp), lay)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise

def read_env(path: Path) -> dict:
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out

def _sample(read):
    try:
        return read()
    except Exception:
        return -1

@contextmanager
def _measure(records, stage, snapshot=None):
    """Stages: 1 transfer, 2 integrity, 3 candidate health, 4 recovery health.
    Result: 0 completed, 1 error, 2 timeout. Missing counters use -1.
    Never write to the report pipe while the site is stopped.
    """
    if records is None:
        yield
        return
    wall = _sample(lambda: time.monotonic_ns())
    cpu = _sample(lambda: time.process_time_ns())
    result = 1
    try:
        yield
        result = 0
    except (TimeoutError, SystemExit) as exc:
        # wait_health exits via die() only when its existing deadline expires.
        if isinstance(exc, TimeoutError) or stage in (3, 4):
            result = 2
        raise
    finally:
        with suppress(Exception):
            used = _sample(lambda: (time.process_time_ns() - cpu) // 1_000_000) if cpu >= 0 else -1
            elapsed = _sample(lambda: (time.monotonic_ns() - wall) // 1_000_000) if wall >= 0 else -1
            size = load = -1
            if snapshot is not None:
                size = _sample(lambda: snapshot.stat().st_size)
                load = _sample(lambda: round(os.getloadavg()[0] * 100))
            records.append(f"stage={stage:d} result={result:d} wall_ms={elapsed:d} cpu_ms={used:d} "
                           f"db_bytes={size:d} load1_x100={load:d}")

def _discard_snapshot(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        with suppress(OSError):
            Path(str(path) + suffix).unlink(missing_ok=True)

def _publish_target_ready(target: Path, source: os.stat_result) -> bool:
    """True only when target is still our regular-file link to source and standalone."""
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (source.st_dev, source.st_ino):
        return False
    return not snapshot_sidecars(target)

def _remove_publish_link(target: Path, source: os.stat_result) -> None:
    """Withdraw only the link this publication just created, never a replaced file or sidecar."""
    try:
        info = os.lstat(target)
    except OSError:
        return
    if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (source.st_dev, source.st_ino):
        with suppress(OSError):
            os.unlink(target)

def _publish_snapshot(tmp: Path, dest: Path) -> Path:
    """Atomically publish tmp under a fresh official timestamp name without replacing or
    deleting any existing snapshot, including one created in the same second. A name is
    usable only when its main file and all journal/WAL sidecars are absent (including
    dangling symlinks); the published official path is verified standalone before use."""
    source = os.lstat(tmp)
    if not stat.S_ISREG(source.st_mode):
        raise ValueError("snapshot candidate is not a regular file")
    require_standalone_snapshot(tmp)
    base = utcnow().replace(microsecond=0)
    for offset in range(86400):
        target = dest / ((base + timedelta(seconds=offset)).strftime("%Y%m%dT%H%M%SZ") + ".sqlite3")
        if os.path.lexists(target) or snapshot_sidecars(target):
            continue
        try:
            os.link(tmp, target)
        except FileExistsError:
            continue
        # A directory change between the check and link (or during validation) must not
        # leave an official snapshot next to foreign sidecars; withdraw only our own link.
        try:
            ready = _publish_target_ready(target, source)
            if ready:
                require_standalone_snapshot(target)
        except BaseException:
            _remove_publish_link(target, source)
            raise
        if not ready:
            _remove_publish_link(target, source)
            continue
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            _discard_snapshot(tmp)
            if tmp.exists():
                raise
        try:
            ready = _publish_target_ready(target, source)
        except BaseException:
            _remove_publish_link(target, source)
            raise
        if not ready:
            _remove_publish_link(target, source)
            raise OSError("published snapshot is not a standalone regular file")
        return target
    raise OSError("could not publish snapshot: no free timestamp name")

def _change_state(db: Path):
    """Cheap file-stat state used only as a negative signal to reject reuse. Equal state
    never proves the database is unchanged; content proof is still required."""
    try:
        base = db.resolve()
        entries = []
        for suffix in ("", "-wal", "-journal"):
            path = Path(str(base) + suffix)
            try:
                info = path.stat()
            except FileNotFoundError:
                entries.append((suffix, None))
                continue
            if not stat.S_ISREG(info.st_mode):
                entries.append((suffix, ("nonregular", info.st_mode)))
            else:
                entries.append((suffix, (info.st_dev, info.st_ino, info.st_size,
                                         info.st_mtime_ns, info.st_ctime_ns)))
        return (str(base), tuple(entries))
    except OSError:
        return None

def _stopped_wal_empty(db: Path) -> bool:
    """True only when the main file alone can hold all committed pages: no -wal sidecar,
    or a regular non-symlink zero-byte -wal. Anything else vetoes the raw-copy path."""
    wal = Path(str(db) + "-wal")
    try:
        if not os.path.lexists(wal):
            return True
        info = os.lstat(wal)
        return stat.S_ISREG(info.st_mode) and info.st_size == 0
    except OSError:
        return False

def _checkpoint_stopped_wal(db: Path) -> None:
    """Best-effort merge of committed WAL frames into the main file of a stopped WAL
    database so the fast main-file copy can run instead of SQLite's page-by-page backup.
    Only called after halt_server with no writers. Never blocks (busy_timeout=0) and never
    raises: a busy reader, permissions, error or sidecar uncertainty leaves the database
    for the original SQLite-backup path, which still runs the full integrity check."""
    try:
        base = db.resolve()
        if not base.is_file():
            return
        if os.path.lexists(Path(str(base) + "-journal")):
            return
        wal = Path(str(base) + "-wal")
        if not os.path.lexists(wal):
            return
        info = os.lstat(wal)
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            return
        with closing(sqlite3.connect(base, timeout=0.0, isolation_level=None)) as conn:
            conn.execute("PRAGMA busy_timeout=0")
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                return
            # busy_timeout=0: a concurrent reader makes TRUNCATE return busy immediately.
            # A partial checkpoint is harmless (WAL keeps the frames); the guards in
            # _build_snapshot decide whether the main file can be copied directly.
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except (Exception, SystemExit):
        return

def _build_snapshot(db: Path, tmp: Path, *, stopped: bool, started: float, parts: dict,
                    metrics=None, materialize: bool = False, budget=None, drop_behind: bool = False) -> None:
    """Write a consistent standalone copy (DELETE journal) of db into the existing tmp file.
    Fills parts with transfer and journal timings; does not check or publish the copy.
    materialize is release-only: after the service stopped, a best-effort checkpoint may
    merge WAL frames so the main file is copied directly. Any uncertainty keeps the
    original SQLite backup path; the full integrity check always runs on the copy.
    drop_behind: write tmp to the disk piece by piece and give its memory back at once, so that the copy does not
    push the running site's own database out of the page cache. Only ever for tmp, never for db."""
    # Keep the raw descriptor open until after SQLite releases its POSIX locks.
    db = db.resolve()
    with _measure(metrics, 1):
        copy_start = time.monotonic()
        if stopped and materialize:
            _checkpoint_stopped_wal(db)
            db = db.resolve()
        with db.open("rb") if stopped else nullcontext() as raw, \
                closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as src:
            def deadline(*_):
                if time.monotonic() - started > 1800:
                    raise TimeoutError("snapshot timed out")
                if budget is not None and (reason := budget.stop_reason()) is not None:
                    raise reason

            # Pin one WAL read snapshot so concurrent commits cannot restart each batch.
            src.execute("BEGIN")
            src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            # A stopped WAL database with no or zero WAL bytes has all committed pages
            # in the main file. The pinned reader prevents checkpointing over them.
            # Never use this shortcut for live backups or uncheckpointed migrations.
            journal = Path(str(db) + "-journal")
            raw_copied = False
            attempted_raw = False
            if (stopped and not os.path.lexists(journal) and _stopped_wal_empty(db)
                    and src.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                    and os.path.samestat(os.fstat(raw.fileno()), db.stat())):
                attempted_raw = True
                state = _change_state(db)
                size = src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0]
                try:
                    with open(tmp, "wb") as target:
                        while block := raw.read(1 << 20):
                            target.write(block)
                            deadline()
                        if target.tell() != size:
                            raise ValueError("unexpected database size")
                        sync_start = time.monotonic()
                        parts["copy"] = sync_start - copy_start
                        target.flush()
                        os.fsync(target.fileno())
                        parts["sync"] = time.monotonic() - sync_start
                    # A concurrent writer/checkpoint or journal change during the copy
                    # invalidates the raw copy; drop its timings and let the original
                    # SQLite backup path take a consistent pinned snapshot instead.
                    if (state is not None and _change_state(db) == state
                            and not os.path.lexists(journal) and _stopped_wal_empty(db)):
                        raw_copied = True
                    else:
                        parts.pop("copy", None)
                        parts.pop("sync", None)
                except ValueError:
                    parts.pop("copy", None)
                    parts.pop("sync", None)
                if not raw_copied:
                    with open(tmp, "wb"):
                        pass
            if not raw_copied:
                if attempted_raw:
                    # The raw copy observed a change; re-pin the read snapshot so the
                    # backup includes any commit that arrived while the copy was running.
                    src.execute("ROLLBACK")
                    src.execute("BEGIN")
                    src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
                # SQLite performs its own sync inside backup; no separate fsync timer.
                # tmp is opened before SQLite opens it and closed after: closing it would drop SQLite's locks.
                with (tmp.open("rb") if drop_behind else nullcontext()) as copied, \
                        closing(sqlite3.connect(tmp)) as out:
                    step = deadline
                    if drop_behind:
                        steps = itertools.count(1)

                        def step(*_):
                            deadline()
                            if next(steps) % 8 == 0:         # 32 MB with pages of 4 KB
                                _drop_copy(copied.fileno())
                    src.backup(out, pages=1024, progress=step)
                parts["backup"] = time.monotonic() - copy_start
    journal_start = time.monotonic()
    with closing(sqlite3.connect(tmp)) as out:
        out.execute("PRAGMA journal_mode=DELETE")
    parts["journal"] = time.monotonic() - journal_start

def _drop_copy(fd: int, start: int = 0, length: int = 0) -> None:
    """Give back the memory a finished part of our own copy takes. What is not on the disk yet cannot be dropped, so it
    is written first. The page cache belongs to the file: the running database is another one and keeps its own."""
    with suppress(OSError, AttributeError):
        if not length:
            os.fdatasync(fd)
        os.posix_fadvise(fd, start, length, os.POSIX_FADV_DONTNEED)

def read_copy(path: Path, *, timings=None, deadline=None) -> dict:
    """The timer's check of a copy: reads it once, from the first byte to the last, in large blocks, and no page twice.
    Proves that every byte can be read back, that the file has the length it says, and that the pages of all tables and
    indexes hang together: each is there, of the right kind, used once and at the right depth. Returns the rows of the
    core tables like check_db. Does not compare index entries with their rows: that is integrity_check, which jumps
    about in the file for hours on a busy disk. It runs once a day (paced_check) and before a copy is ever used."""
    started = time.monotonic()
    damaged = ValueError(f"copy is damaged: {path}")
    size = path.stat().st_size
    kinds, cells, children = bytearray(1), array("H", (0,)), {}
    with path.open("rb", buffering=0) as f:
        head = f.read(100)
        if len(head) < 100 or head[:16] != b"SQLite format 3\0":
            raise damaged
        page = int.from_bytes(head[16:18], "big")
        page = 65536 if page == 1 else page
        usable, pages = page - head[20], int.from_bytes(head[28:32], "big")
        if page < 512 or page & (page - 1) or pages * page != size:
            raise damaged
        f.seek(0)
        done = 0
        while done < size:
            block = f.read(1 << 20)
            if not block or len(block) % page:
                raise damaged
            _drop_copy(f.fileno(), done, len(block))
            for at in range(0, len(block), page):
                number, top = len(kinds), at
                if number == 1:
                    top = at + 100
                kind = block[top]
                # Pages that hold no rows (overflow, free) may look like anything. Only what a table leads to counts.
                count = int.from_bytes(block[top + 3:top + 5], "big") if kind in (2, 5, 10, 13) else 0
                first = top + (12 if kind in (2, 5) else 8)
                content = (int.from_bytes(block[top + 5:top + 7], "big") or 65536) if kind in (2, 5, 10, 13) else 0
                if kind not in (2, 5, 10, 13) or not first - at + 2 * count <= content <= usable:
                    kind = count = 0
                elif kind in (2, 5):
                    below = array("I", (int.from_bytes(block[top + 8:top + 12], "big"),))
                    for i in range(first, first + 2 * count, 2):
                        cell = at + int.from_bytes(block[i:i + 2], "big")
                        below.append(int.from_bytes(block[cell:cell + 4], "big"))
                    children[number] = below
                kinds.append(kind)
                cells.append(count)
            done += len(block)
            if deadline is not None and (reason := deadline.stop_reason()) is not None:
                raise reason
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as d:
        roots = d.execute("SELECT type, name, rootpage FROM sqlite_master WHERE rootpage>0").fetchall()
    counts = {}
    for sort, name, root in [("table", "sqlite_master", 1), *roots]:
        if not 0 < root <= pages or not kinds[root]:
            raise damaged
        # A table WITHOUT ROWID is stored like an index, where the pages above the last level hold rows too.
        above, last = (5, 13) if kinds[root] in (5, 13) else (2, 10)
        rows, level = 0, [root]
        while level:
            kind, below = kinds[level[0]], []
            for number in level:
                if kinds[number] != kind or kind not in (above, last):
                    raise damaged           # another tree's page, one that was used before, or a wrong depth
                kinds[number] = 1
                if kind != 5:
                    rows += cells[number]
                if kind == above:
                    below.extend(children[number])
            if below and not (0 < min(below) and max(below) <= pages):
                raise damaged
            level = below
        if sort == "table" and name in CORE_TABLES:
            counts[name] = rows
    if timings is not None:
        timings["read"] = time.monotonic() - started
    return {name: counts[name] for name in CORE_TABLES if name in counts}

def snapshot_db(db: Path, dest: Path, group_readable: bool = False, *, stopped=False, timings=None,
                metrics=None, release_snapshot=None, require_core=False, unique=False,
                materialize=False, deadline=None, quick=False, then=None) -> tuple:
    """Consistent copy of a SQLite DB (read-only live source) into dest/<UTC>.sqlite3,
    integrity-checked before it is published by rename. Returns (path, counts, seconds).
    Optional timings receive elapsed seconds only after successful publication.
    Timer/manual callers keep the original default publication behavior; release callers
    opt into require_core (before publication), unique (never replace an existing name)
    and materialize (stopped release only: best-effort WAL checkpoint before a direct copy).
    quick, the timer only: read_copy instead of the full check, and the copy leaves the page cache. Such a copy is
    checked in full before anyone uses it: place_db, pull and the release do so. then(copy): one more check before
    it is published."""
    parts = {}
    t0 = time.monotonic()
    dest.mkdir(parents=True, exist_ok=True)
    name = utcnow().strftime("%Y%m%dT%H%M%SZ") + ".sqlite3"
    fd, tmp = tempfile.mkstemp(dir=dest, prefix=".snap-", suffix=".sqlite3")
    try:
        # In use: _sweep_copies leaves it alone. Closed last, closing it drops SQLite's own locks on the file.
        fcntl.flock(fd, fcntl.LOCK_EX)
        _build_snapshot(db, Path(tmp), stopped=stopped, started=t0, parts=parts, metrics=metrics,
                        materialize=materialize, budget=deadline, **({"drop_behind": True} if quick else {}))
        if quick:
            counts = read_copy(Path(tmp), timings=parts, deadline=deadline)
        else:
            counts = check_db(Path(tmp), timings=parts,
                              release_snapshot=stopped if release_snapshot is None else release_snapshot,
                              metrics=metrics, **({"deadline": deadline} if deadline else {}))
        if then is not None:
            then(Path(tmp))
        if require_core:
            require_core_counts(counts)
        os.chmod(tmp, 0o640 if group_readable else 0o600)
        if unique:
            published = _publish_snapshot(Path(tmp), dest)
        else:
            os.replace(tmp, dest / name)
            published = dest / name
    except BaseException:
        _discard_snapshot(Path(tmp))
        raise
    finally:
        os.close(fd)
    if timings is not None:
        timings.clear()
        timings.update(parts)
    return published, counts, time.monotonic() - t0

@contextmanager
def _interrupted_by(budget, conn, stopped: list):
    """Interrupt conn's statement when the budget says so. From a thread: SQLite before 3.41 calls no progress
    handler while integrity_check walks the pages, which is nearly all of its time."""
    if budget is None:
        yield
        return
    if (reason := budget.stop_reason()) is not None:       # do not depend on when the thread gets its turn
        raise reason
    done = threading.Event()

    def watch():
        while True:
            reason = budget.stop_reason()
            if reason is not None:
                if not stopped:
                    stopped.append(reason)
                conn.interrupt()               # again until it is noticed: it only hits a running statement
            if done.wait(0.05 if stopped else 0.25):
                return

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()

def check_db(path: Path, *, timings=None, release_snapshot=False, metrics=None, pull=False,
             deadline=None) -> dict:
    """deadline: a Budget; TimeoutError when it runs out in the middle of the check, ReleaseRunning when a
    release takes a site down meanwhile."""
    uri = path.resolve().as_uri() + "?mode=ro"
    if pull:
        # Only for a standalone, digest-matched snapshot under both locks.
        # SQLite otherwise creates -wal/-shm even on a read-only open.
        if has_journal(path):
            raise ValueError("snapshot in use")
        uri += "&immutable=1"
    stopped = []
    try:
        with closing(sqlite3.connect(uri, uri=True)) as d, _interrupted_by(deadline, d, stopped):
            if pull:
                # Return to Python during a long integrity_check so TERM/ALRM
                # can interrupt SQLite before the external service deadline.
                d.set_progress_handler(lambda: 0, 10000)
            with _measure(metrics, 2, path):
                start = time.monotonic()
                if release_snapshot:
                    # Retain frequently revisited table/index pages during the full release
                    # check. 64 MiB is a fixed, bounded per-connection target in KiB and is
                    # released when the read-only check connection closes.
                    d.execute("PRAGMA cache_size=-65536")
                elif pull:
                    # Pull restore keeps the original bounded 16 MiB cache.
                    d.execute("PRAGMA cache_size=-16384")
                elif path.name.startswith(".snap-"):
                    # Only our private, completed timer copy. Avoid repeated page copies while checking
                    # indexes. SQLite falls back to normal reads beyond this window or without mmap.
                    d.execute("PRAGMA mmap_size=67108864")
                result = d.execute("PRAGMA integrity_check").fetchall()
                if stopped:                    # a check that was cut short proves nothing either way
                    raise stopped[0]
                if result != [("ok",)]:
                    raise ValueError(f"integrity_check failed: {path}")
                checked = time.monotonic()
            count_start = time.monotonic()
            tables = {r[0] for r in d.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts = {t: d.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in CORE_TABLES if t in tables}
            if timings is not None:
                timings.update(integrity=checked - start, count=time.monotonic() - count_start)
            return counts
    except sqlite3.OperationalError:
        if stopped:
            raise stopped[0] from None
        raise

def snapshot_sidecars(path: Path) -> list:
    """Sidecar journal/WAL files that make a database path non-standalone (including through a symlink)."""
    bases = {str(path)}
    try:
        bases.add(str(path.resolve()))
    except OSError:
        pass
    return sorted(base + suffix for base in bases for suffix in ("-wal", "-shm", "-journal")
                  if os.path.lexists(base + suffix))

def require_standalone_snapshot(path: Path) -> None:
    if snapshot_sidecars(path):
        raise ValueError("snapshot is not a standalone database: journal/WAL sidecar files are present")

def require_core_counts(counts: dict) -> None:
    missing = [table for table in CORE_TABLES if table not in counts]
    if missing:
        raise ValueError("not a complete agent-runtime database: missing core table(s) "
                         + ", ".join(missing))

def place_db(snapshot: Path, db: Path, lay: Layout, force: bool, deadline=None, moved=None, *, restore=False) -> dict:
    """Put a fully checked copy of a standalone system database at db. An existing db (+ -wal/-shm) is moved
    aside, never deleted. The full integrity check, core table presence and table counts run on the exact
    temporary copy that will be restored, before the existing database is touched; any source, copy, check
    or rename error leaves it intact. moved: a list that is given the directory the old files went to."""
    db.parent.mkdir(parents=True, exist_ok=True)
    existing = [Path(str(db) + s) for s in ("", "-wal", "-shm", "-journal") if Path(str(db) + s).exists()]
    if existing and not force:
        die(f"{db} exists; --force moves it aside (kept) and restores over it")
    require_standalone_snapshot(snapshot)
    # Prepare and validate the replacement before touching the current database,
    # including on a full disk, a corrupt snapshot or a non-standalone source.
    # Undo partial moves if the final rename fails.
    with tempfile.TemporaryDirectory(dir=db.parent, prefix=".restore-") as folder:
        tmp = Path(folder) / db.name
        shutil.copyfile(snapshot, tmp)
        require_standalone_snapshot(snapshot)
        tmp.chmod(0o600)
        chown_service(tmp, lay)
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        counts = check_db(tmp, **({"deadline": deadline} if deadline else {}))
        require_core_counts(counts)
        if restore:
            _audit().restore_history(db, tmp)
            _audit().deployed(tmp, "site.restore")
        if not existing:
            os.replace(tmp, db)
        else:
            prefix = utcnow().strftime("pre-restore-%Y%m%dT%H%M%SZ-")
            aside = Path(tempfile.mkdtemp(dir=db.parent, prefix=prefix))
            done = []
            try:
                for p in existing:
                    os.replace(p, aside / p.name)
                    done.append(p)
                os.replace(tmp, db)
            except BaseException:
                for p in reversed(done):
                    os.replace(aside / p.name, p)
                with suppress(OSError):  # leave no empty pre-restore dir after a failed restore
                    aside.rmdir()
                raise
            if moved is not None:
                moved.append(aside)
            with suppress(OSError):  # a lost log pipe must not prevent restart
                say(f"previous database moved aside to {aside}")
    return counts

def has_journal(path):
    return any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))
