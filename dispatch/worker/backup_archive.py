"""Archive only enrolled main snapshots. Remote storage may allow anonymous GET.

The enrolment marker `~/agent-runtime-backups/.archive-worker` is also the configuration: KEY=value lines with
paths and names only, never a secret (see deploy/cloud/archive-worker.example). endpoint, bucket and prefix are
required; nothing about the storage location is built in.
"""
from contextlib import closing
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

from common.object_store import S3, StorageError, load_creds
from worker.clean_policy import Keep

SNAP = re.compile(r"[0-9]{8}T[0-9]{6}Z\.sqlite3")
PULL = re.compile(r"\.pull-[a-z0-9_]{8}")
SHA = re.compile(r"[0-9a-f]{64}")
CHUNK = 8 << 20
AGE_HEADER = b"age-encryption.org/v1\n"
# Keys the marker may set. cloudctl.py pull reads max_snapshots / max_gb (the local hard cap) from the same file.
DEFAULTS = {"region": "us-east-1", "credentials": "~/.config/agent-runtime/s3.env", "identity": "~/.ssh/exampleuser",
            "max_attempts": "3", "max_snapshots": "1", "max_gb": "10"}   # 2026-12-22: one snapshot per machine
REQUIRED = ("endpoint", "bucket", "prefix")


class Exhausted(Keep):
    """This snapshot failed max_attempts times: it is not encrypted or sent again (the local cap still applies)."""

    def __init__(self):
        super().__init__("unknown", "ARCHIVE_RETRY_EXHAUSTED")


def settings(marker):
    try:
        text = marker.read_bytes()[:65536].decode()
    except (OSError, UnicodeDecodeError):
        raise Keep("unknown", "snapshot archive failed: ARCHIVE_CONFIG_INVALID") from None
    conf = dict(DEFAULTS)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip().lower(), value.strip()
        if not sep or not value or key not in set(DEFAULTS) | set(REQUIRED):
            raise Keep("unknown", "snapshot archive failed: ARCHIVE_CONFIG_INVALID")
        conf[key] = value
    if any(k not in conf for k in REQUIRED):
        raise Keep("unknown", "snapshot archive failed: ARCHIVE_UNCONFIGURED")
    try:
        conf["max_attempts"] = int(conf["max_attempts"])
    except ValueError:
        conf["max_attempts"] = 0
    if (not re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]+)?/?", conf["endpoint"])
            or not re.fullmatch(r"[A-Za-z0-9._-]+", conf["bucket"])
            or not conf["prefix"].endswith("/") or conf["prefix"].startswith("/")
            or ".." in conf["prefix"].split("/") or conf["max_attempts"] < 1):
        raise Keep("unknown", "snapshot archive failed: ARCHIVE_CONFIG_INVALID")
    conf["endpoint"] = conf["endpoint"].rstrip("/")
    conf["credentials"] = Path(conf["credentials"]).expanduser()
    conf["identity"] = Path(conf["identity"]).expanduser()
    return conf


class Attempts:
    """Failed archive rounds per snapshot content (plain sha256), kept next to the marker."""
    LIMIT = 256

    def __init__(self, path, limit):
        self.path, self.limit = path, limit
        try:
            data = json.loads(path.read_text())
            self.failed = {k: int(v) for k, v in data.items() if SHA.fullmatch(k)}
        except (OSError, ValueError, AttributeError, TypeError):
            self.failed = {}

    def exhausted(self, sha):
        return self.failed.get(sha, 0) >= self.limit

    def fail(self, sha):
        self.failed[sha] = self.failed.pop(sha, 0) + 1
        self.save()

    def clear(self, sha):
        if self.failed.pop(sha, None) is not None:
            self.save()

    def save(self):
        keep = dict(list(self.failed.items())[-self.LIMIT:])
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(keep))
        os.replace(tmp, self.path)


def digest(stream):
    count, sha = 0, hashlib.sha256()
    while data := stream.read(CHUNK):
        count += len(data)
        sha.update(data)
    return count, sha.hexdigest()


def fingerprint(path):
    info = path.lstat()
    if path.is_symlink() or not path.is_file() or info.st_nlink != 1 or not info.st_size:
        raise Keep("unsafe_path", "invalid snapshot")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verify_restore(encrypted, identity, plain, age):
    encrypted.seek(0)
    with subprocess.Popen([age, "-d", "-i", str(identity)], stdin=encrypted,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        restored = digest(proc.stdout)
        if proc.wait() or restored != plain:
            raise Keep("unknown", "archive restore mismatch")
        return restored


def transfer(store, key, encrypted, identity, plain, age):
    # Authenticate the entire file locally before even contacting the bucket.
    encrypted.seek(0)
    if not key.endswith(".age") or encrypted.readline(64) != AGE_HEADER:
        raise Keep("unknown", "unencrypted archive")
    # Discard buffered header reads before passing the descriptor to age.
    encrypted.seek(0, os.SEEK_END)
    verify_restore(encrypted, identity, plain, age)
    encrypted.seek(0)
    expected = digest(encrypted)
    # The key is fixed by the snapshot's content: an object left by an earlier round is read back and checked
    # instead of sending the whole ciphertext again (age is randomised, so only the decrypted original can match).
    reused = store.head_size(key) is not None
    if not reused:
        encrypted.seek(0)
        upload = store.start_multipart(key, "application/octet-stream")
        parts = []
        try:
            while chunk := encrypted.read(CHUNK):
                n = len(parts) + 1
                response = store.request("PUT", key, {"partNumber": n, "uploadId": upload}, chunk)
                parts.append((n, response.headers["etag"]))
            store.complete_multipart(key, upload, parts)
        except Exception:
            store.abort_multipart(key, upload)
            raise
    if store.head_size(key) != expected[0]:
        raise Keep("unknown", "archive size mismatch")
    encrypted.seek(0)
    encrypted.truncate()
    with httpx.stream("GET", store.presign("GET", key, 3600), timeout=120,
                      headers={"accept-encoding": "identity"}) as response:
        response.raise_for_status()
        for block in response.iter_raw(CHUNK):
            if encrypted.tell() + len(block) > expected[0]:
                raise Keep("unknown", "archive too large")
            encrypted.write(block)
    encrypted.seek(0)
    actual = digest(encrypted)
    if reused:
        # Same original, same recipient: same ciphertext size; the caller decrypts it and compares the original.
        encrypted.seek(0)
        if encrypted.readline(64) != AGE_HEADER:
            raise Keep("unknown", "unencrypted archive")
        encrypted.seek(0, os.SEEK_END)
        if actual[0] != expected[0]:
            raise Keep("unknown", "archive size mismatch")
    elif actual != expected:
        raise Keep("unknown", "archive checksum mismatch")
    return expected, actual


def archive(policy, store, path, latest, identity, prefix, age="age", attempts=None):
    if path == latest:
        raise Keep("unknown", "retaining latest snapshot")
    for p in (path, latest):
        policy.check(p)
    policy.idle(path)
    initial = fingerprint(path), fingerprint(latest)
    with path.open("rb") as source:
        plain = digest(source)
        if PULL.fullmatch(path.name):
            with latest.open("rb") as retained:
                if plain != digest(retained):
                    raise Keep("unknown", "incomplete pull")
        if attempts is not None and attempts.exhausted(plain[1]):
            raise Exhausted()
        # A verified .pull copy is the latest snapshot's content: same key, so it is stored once.
        key = prefix + (latest.name if PULL.fullmatch(path.name) else path.name) + "." + plain[1] + ".age"
        source.seek(0)
        try:
            with tempfile.TemporaryFile(dir=path.parent) as encrypted:
                subprocess.run([age, "-R", str(identity) + ".pub"], stdin=source, stdout=encrypted,
                               stderr=subprocess.DEVNULL, timeout=600, check=True)
                sent, received = transfer(store, key, encrypted, identity, plain, age)
                restored = verify_restore(encrypted, identity, plain, age)
        except Keep as exc:
            if attempts is not None and exc.code != "running":
                attempts.fail(plain[1])
            raise
        except Exception:
            if attempts is not None:
                attempts.fail(plain[1])
            raise
    if attempts is not None:
        attempts.clear(plain[1])
    policy.idle(path)
    policy.check(latest)
    if initial != (fingerprint(path), fingerprint(latest)):
        raise Keep("running", "snapshot changed during archive")
    path.unlink()
    policy.removed += 1
    return dict(name=path.name, key=key, original=plain, uploaded=sent, downloaded=received,
                restored=restored, deleted=True)


def sweep(policy, root):
    marker = root.parent / ".archive-worker"
    if not marker.is_file() or marker.is_symlink() or not root.is_dir():
        return
    policy.check(root)
    policy.check(marker)
    with marker.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snaps = sorted(p for p in root.iterdir() if SNAP.fullmatch(p.name))
        if not snaps:
            return
        latest = snaps.pop()
        # Managed daily pulls move superseded snapshots here under this
        # marker lock. They still need the same verified archive as before.
        pending = root / ".archive-pending"
        if os.path.lexists(pending):
            policy.check(pending)
            info = pending.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise Keep("unsafe_path", "unsafe archive queue")
            for path in sorted(pending.iterdir()):
                if SNAP.fullmatch(path.name) and path.name < latest.name:
                    info = path.lstat()
                    if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
                            and stat.S_IMODE(info.st_mode) == 0o600):
                        snaps.append(path)
        policy.check(latest)
        before = fingerprint(latest)
        try:
            with closing(sqlite3.connect(latest.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise Keep("unknown", "latest snapshot failed quick_check")
        except sqlite3.Error:
            raise Keep("unknown", "latest snapshot unreadable") from None
        pulls = [p for p in root.iterdir() if PULL.fullmatch(p.name)
                 and p.lstat().st_mtime < time.time() - 3600]
        conf = settings(marker)
        attempts = Attempts(marker.with_name(marker.name + ".state"), conf["max_attempts"])
        exhausted = 0
        try:
            store = S3(conf["endpoint"], conf["bucket"], load_creds(conf["credentials"]),
                       region=conf["region"], timeout=120)
            for path in snaps + pulls:
                if fingerprint(latest) != before:
                    raise Keep("running", "latest snapshot changed")
                try:
                    result = archive(policy, store, path, latest, conf["identity"], conf["prefix"],
                                     attempts=attempts)
                except Exhausted:
                    exhausted += 1
                    continue
                policy.note("archived", result["key"] + " " + result["original"][1])
            if exhausted:
                raise Keep("unknown", f"snapshot archive failed: ARCHIVE_RETRY_EXHAUSTED {exhausted}")
        except Keep:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)   # StorageError: a fixed code, never a URL or credential
            reason = code if isinstance(exc, StorageError) and isinstance(code, str) else type(exc).__name__
            raise Keep("unknown", "snapshot archive failed: " + reason) from None
