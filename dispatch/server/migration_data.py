"""Content-addressed, independently verifiable migration snapshots. Only a copy is edited."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

BLOCK = 2 * 1024 * 1024
HEX = re.compile("[a-f0-9]{64}")


SETTINGS = {
    "AGENT_RUNTIME_LEASE_SECONDS": r"[0-9]{1,8}",
    "AGENT_RUNTIME_SESSION_TTL_DAYS": r"[0-9]{1,6}",
    "AGENT_RUNTIME_ENROLL_MAX_TTL_S": r"[0-9]{1,9}",
    # Historical object keys use the namespace even when read from local disk.
    "AGENT_RUNTIME_S3_PREFIX": r"[a-zA-Z0-9_-]+(?:[./][a-zA-Z0-9_-]+)*",
}


def settings(get):
    result = {}
    for key, pattern in SETTINGS.items():
        value = get(key)
        if value:
            check(len(value) <= 512 and re.fullmatch(pattern, value))
            result[key] = value
    return result


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encode(value))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def check(ok):
    if not ok:
        raise ValueError("migration verification failed")


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def scrub(conn):
    # Never copy server.env, provider vaults, relay credentials, active web logins
    # or platform channel documents. VACUUM also removes old content in free pages.
    names = tables(conn)
    conn.execute("PRAGMA secure_delete=ON")
    with conn:
        for table in names & {"site_model_channels", "site_model_audit",
                              "site_cloudflare", "login_codes", "sessions_web", "enroll_codes",
                              "storage_leftovers", "relay_objects", "relay_snapshots", "relay_keys"}:
            conn.execute(f'DELETE FROM "{table}"')
        if "media_providers" in names:
            conn.execute("UPDATE media_providers SET key_alg=NULL,key_nonce=NULL,key_ct=NULL,key_set_at=NULL")
        if "meta" in names:
            for pattern in ("%secret%", "%credential%", "%api_key%", "%smtp%", "ses_*", "s3_*", "*_ses_*", "*_s3_*",
                            "%cloudflare%", "%site_models%", "%channel_key%", "%private_key%"):
                conn.execute("DELETE FROM meta WHERE lower(key) GLOB ?", (pattern.replace("%", "*"),))
    conn.execute("VACUUM")


def objects(conn, at):
    items = []
    for row in conn.execute("""SELECT id, size, sha256 FROM attachments WHERE status='ready'
                               AND deleted_at IS NULL AND expires_at>? ORDER BY id""", (at,)):
        items.append(["attachment", *row])
    names = tables(conn)
    if "rescue_files" in names:
        for row in conn.execute("""SELECT id,size,sha256 FROM rescue_files WHERE status='ready'
                                   AND expires_at>? ORDER BY id""", (at,)):
            items.append(["rescue", *row])
    if "work_snapshots" in names:
        for row in conn.execute("SELECT id,size,sha256 FROM work_snapshots WHERE state='current' ORDER BY id"):
            items.append(["snapshot", *row])
    for kind, name, size, sha in items:
        check(isinstance(name, str) and type(size) is int and size >= 0 and HEX.fullmatch(sha))
    return items


def audit(conn, files, owner):
    names = tables(conn)
    def count(table):
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    # Bind each individual voucher, its original number and the original owner.
    # A matching count alone cannot detect substitution or reordered entries.
    ledger = hashlib.sha256()
    last = 0
    for row in conn.execute("SELECT * FROM internal_events ORDER BY id"):
        check(row["owner"] == owner and row["id"] == last + 1)
        last += 1
        ledger.update(encode(dict(row)) + b"\n")
    if "internal_origin" in names:
        check(conn.execute("SELECT 1 FROM internal_origin WHERE owner=? AND primary_site=0", (owner,)).fetchone())
    for table in ("settlement_delivery", "internal_rates", "internal_dates", "internal_corrections"):
        if table in names:
            ledger.update(encode(table))
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1,2,3"):
                check(row["owner"] == owner)
                ledger.update(encode(dict(row)) + b"\n")
    tokens = conn.execute("SELECT coalesce(sum(tokens),0) FROM task_tokens").fetchone()[0]
    if "openai_usage_daily" in names:
        tokens += conn.execute("""SELECT coalesce(sum(input_tokens+cache_read+cache_write+output_tokens),0)
                                 FROM openai_usage_daily""").fetchone()[0]
        for row in conn.execute("SELECT parts FROM openai_usage_finance"):
            parts = json.loads(row["parts"])
            if "total_only" in parts:
                tokens += parts["total_only"]["counts"][-1]
    for table in ("openai_usage_vouchers", "openai_usage_reviews", "usage_answer_corrections"):
        if table in names:
            ledger.update(encode(table))
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1"):
                ledger.update(encode(dict(row)) + b"\n")
    return dict(tasks=count("tasks"), members=count("members"), files=len(files), tokens=tokens,
                vouchers=last + (count("openai_usage_vouchers") if "openai_usage_vouchers" in names else 0),
                ledger=ledger.hexdigest())


def readonly(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def index(path, at, owner):
    with closing(readonly(path)) as conn:
        check(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
        files = objects(conn, at)
        summary = audit(conn, files, owner)
        workers = [list(r) for r in conn.execute("SELECT id,name,host FROM workers ORDER BY id")]
    return dict(files=files, summary=summary, workers=workers)


def snapshot(db, directory, at, owner, commit, project, vault=None):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "runtime.db"
    with closing(readonly(db)) as src, closing(sqlite3.connect(path)) as copy:
        src.backup(copy, pages=512)
        copy.execute("PRAGMA journal_mode=DELETE")
        copy.row_factory = sqlite3.Row
        before = audit(copy, objects(copy, at), owner)
        scrub(copy)
    path.chmod(0o600)
    result = index(path, at, owner)
    check(result["summary"] == before)
    parts = []
    with path.open("rb") as f:
        while chunk := f.read(BLOCK):
            parts.append(digest(chunk))
    result.update(at=at, owner=owner, commit=commit, project=project, parts=parts, size=path.stat().st_size)
    # Only this customer's personal access-key vault, never provider or signing material.
    if vault is not None and vault.is_file():
        check(not vault.is_symlink() and vault.stat().st_size < 1024)
        data = vault.read_bytes()
        result["vault"] = [vault.name, digest(data), len(data)]
        (directory / "vault").write_bytes(data)
        (directory / "vault").chmod(0o600)
    write(directory / "manifest", result)
    return result


def read_chunk(path, offset):
    with path.open("rb") as f:
        f.seek(offset)
        return f.read(BLOCK)


def transfer(path, size, sha, fetch, tick=None):
    """Retain only flushed ranges on interruption. Never publish an unverified object."""
    check(HEX.fullmatch(sha) and type(size) is int and size >= 0)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    partial = path.with_suffix(".part")
    if path.exists():
        partial = path
    h = hashlib.sha256()
    with partial.open("a+b") as f:
        os.fchmod(f.fileno(), 0o600)
        f.seek(0)
        while buf := f.read(BLOCK):
            h.update(buf)
            if tick:
                tick()
        while f.tell() < size:
            chunk = fetch(f.tell())
            check(len(chunk) == min(BLOCK, size - f.tell()))
            f.write(chunk)
            f.flush()
            h.update(chunk)
        valid = f.tell() == size and h.hexdigest() == sha
        os.fsync(f.fileno())
    if not valid:
        partial.unlink()
        raise ValueError("checksum")
    if partial != path:
        os.replace(partial, path)


def receive(manifest, staging, cache, fetch, owner, commit, tick=None):
    """Both passes share blocks. The second pass fetches just new bytes and new files."""
    m = manifest
    check(m["owner"] == owner and m["commit"] == commit and m["size"] > 0)
    check(len(m["parts"]) == (m["size"] + BLOCK - 1) // BLOCK)
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = staging / "runtime.db"
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    with db.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        for n, sha in enumerate(m["parts"]):
            check(HEX.fullmatch(sha))
            block = cache / sha
            # A DB block is the smallest independently verifiable unit. A
            # crashed write to its temporary file must not shift the range.
            block.with_suffix(".part").unlink(missing_ok=True)
            transfer(block, min(BLOCK, m["size"] - n * BLOCK), sha,
                     lambda _: fetch("db", n, n * BLOCK), tick)
            out.write(block.read_bytes())
        out.flush()
        os.fsync(out.fileno())
    actual = index(db, m["at"], owner)
    check(all(actual[key] == m[key] for key in actual))
    files = staging / "files"
    files.mkdir(mode=0o700, exist_ok=True)
    for n, (_, _, size, sha) in enumerate(m["files"]):
        transfer(files / sha, size, sha, lambda offset: fetch("file", n, offset), tick)
    if "vault" in m:
        name, sha, size = m["vault"]
        check(re.fullmatch(r"site-[0-9a-f]{24}\.key", name) and 0 < size < 1024)
        material = staging / "agent-key-vault" / name
        material.with_suffix(".part").unlink(missing_ok=True)
        transfer(material, size, sha, lambda _: fetch("vault", 0, 0))
    keep = {item[3] for item in m["files"]}
    for path in files.iterdir():
        if path.name not in keep:
            path.unlink()
    vault = staging / "agent-key-vault"
    if vault.exists():
        for path in vault.iterdir():
            if "vault" not in m or path.name != m["vault"][0]:
                path.unlink()
    return actual["summary"]
