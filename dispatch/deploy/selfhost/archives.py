"""Site backups. Always run as the service user. TLS and activation identity stay on this machine."""
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from support import BACKUPS, ETC, LOCAL, SITE, Problem, cloudctl, installation, link_settings, read, write

DATA = SITE / "data"
ENV = SITE / "server.env"
DAILY = re.compile(r"daily-\d{8}T\d{6}Z-[a-f0-9]{8}\.tar\.gz")


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def backup(kind):
    full = kind == "export"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = BACKUPS / f"{kind}-{stamp}-{secrets.token_hex(4)}.tar.gz"
    with tempfile.TemporaryDirectory(dir=BACKUPS) as directory:
        tmp = Path(directory)
        db, _, _ = cloudctl.snapshot_db(DATA / "runtime.db", tmp, require_core=True)
        files = {"runtime.db": db, "server.env": ENV}
        if (SITE / "smtp.json").exists():
            files["smtp.json"] = SITE / "smtp.json"
        for path in DATA.rglob("*") if full else (DATA / "agent-key-vault").rglob("*"):
            if path.is_symlink():
                raise Problem("archive")
            if not path.is_file() or path.parent == DATA and path.name in (
                    "runtime.db", "runtime.db-wal", "runtime.db-shm", "runtime.db-journal"):
                continue
            files["data/" + path.relative_to(DATA).as_posix()] = path
        with tarfile.open(tmp / "archive", "w:gz", dereference=True) as tar:
            hashes = {}
            for name, path in files.items():
                if path.is_symlink() or not path.is_file():
                    raise Problem("archive")
                hashes[name] = checksum(path)
                tar.add(path, name, recursive=False)
            metadata = dict(format=1, full=full, site=installation(SITE)["site"], files=hashes)
            blob = json.dumps(metadata).encode()
            info = tarfile.TarInfo("index.json")
            info.size = len(blob)
            tar.addfile(info, io.BytesIO(blob))
        (tmp / "archive").chmod(0o600)
        os.replace(tmp / "archive", dest)
    return dest


def daily(days):
    result = backup("daily")
    cutoff = time.time() - days * 86400
    for path in BACKUPS.iterdir():
        if DAILY.fullmatch(path.name) and path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink()
    if (ETC / "s3.json").exists():
        try:
            upload(result, read(ETC / "s3.json"))
        except Exception:
            raise Problem("upload") from None
    return result


def upload(path, cfg):
    from common.object_store import Creds, S3
    store = S3(cfg["endpoint"], cfg["bucket"], Creds(cfg["access"], cfg["secret"]), cfg["region"], timeout=120)
    key = "roan-self/" + installation(SITE)["site"] + "/" + path.name
    upload_id = store.start_multipart(key, "application/gzip")
    parts = []
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(16 << 20):
                n = len(parts) + 1
                response = store.request("PUT", key, {"partNumber": str(n), "uploadId": upload_id}, chunk)
                parts.append((n, response.headers["etag"]))
        store.complete_multipart(key, upload_id, parts)
    except Exception:
        store.abort_multipart(key, upload_id)
        raise


def extract(stream, tmp, full, main, source_domain=None):
    hashes = {}
    valid = {"index.json", "server.env", "runtime.db", "smtp.json"}
    with tarfile.open(fileobj=stream, mode="r|gz") as tar:
        for member in tar:
            name = member.name
            path = Path(name)
            if (not member.isfile() or path.is_absolute() or ".." in path.parts or name != path.as_posix()
                    or not (name in valid or name.startswith("data/" if full else "data/agent-key-vault/"))
                    or re.match(r"data/runtime\.db(?:$|-)", name)):
                raise Problem("archive")
            target = tmp / path
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tar.extractfile(member) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)
            target.chmod(0o600)
            if name != "index.json":
                hashes[name] = checksum(target)
    meta = read(tmp / "index.json")
    if (meta["format"] != 1 or meta["full"] is not full or meta["files"] != hashes
            or not {"server.env", "runtime.db"} <= hashes.keys()
            or meta["site"] != installation(SITE)["site"]):
        raise Problem("archive")
    # A failed migration can destroy the live server.env completely. Validate against
    # the local registration and the installer layout, never the failed version.
    link = installation(SITE)
    project = ("pool-" if (SITE / "move-origin.json").exists() else "self-") + link["site"]
    expected = dict(PUBLIC_HOST=source_domain if full and source_domain else link["hostname"],
                    PROJECT=project, SITE_MODE="self",
                    HOST="127.0.0.1", PORT="8790", DB=str(DATA / "runtime.db"))
    env = cloudctl.read_env(tmp / "server.env")
    for key, value in expected.items():
        if env["AGENT_RUNTIME_" + key] != value:
            raise Problem("archive")
    # The target keeps its registered domain, endpoint and private identity.
    env["AGENT_RUNTIME_PUBLIC_HOST"] = link["hostname"]
    for key in ("STANDALONE", "SITE_LINK_URL", "SITE_LINK_KEY", "SITE_LINK_FILE"):
        env.pop("AGENT_RUNTIME_" + key, None)
    if (SITE / "activation.json").exists():
        target = link["main"] if link.get("connected") else main
        env.update({"AGENT_RUNTIME_" + k: v for k, v in link_settings(SITE, target).items()})
    elif link.get("connected"):
        raise Problem("archive")
    else:
        env["AGENT_RUNTIME_STANDALONE"] = "1"
    write(tmp / "server.env", "".join(f"{k}={v}\n" for k, v in env.items()))


def restore(stream, full, main, source_domain=None):
    """Called only with the HTTP server stopped. Validate before moving any live data."""
    with tempfile.TemporaryDirectory(dir=SITE) as directory:
        tmp = Path(directory)
        try:
            extract(stream, tmp, full, main, source_domain)
            new = tmp / "data"
            (new / "files").mkdir(parents=True, exist_ok=True, mode=0o700)
            cloudctl.place_db(tmp / "runtime.db", new / "runtime.db", LOCAL, force=False)
        except Exception:
            raise Problem("archive") from None
        aside = Path(tempfile.mkdtemp(dir=SITE, prefix="pre-restore-"))
        moves = []
        try:
            paths = [Path("server.env")]
            if (tmp / "smtp.json").exists():
                paths.append(Path("smtp.json"))
            if full:
                paths.append(Path("data"))
            else:
                (aside / "data").mkdir()
                paths.extend(Path("data") / k for k in ("agent-key-vault", "runtime.db", "runtime.db-wal",
                                                        "runtime.db-shm", "runtime.db-journal"))
            for name in paths:
                for source, target in ((SITE / name, aside / name), (tmp / name, SITE / name)):
                    if source.exists():
                        os.replace(source, target)
                        moves.append((source, target))
        except BaseException:
            for source, target in reversed(moves):
                os.replace(target, source)
            raise
    return aside
