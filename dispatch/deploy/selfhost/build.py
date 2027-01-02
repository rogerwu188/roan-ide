#!/usr/bin/env python3
"""Build only tracked runtime files. Signing is detached and never changes the payload."""
import argparse
import gzip
import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

from bootstrap import number

ROOT = Path(__file__).resolve().parents[2]
GUIDES = tuple(f"docs/{name}{suffix}" for name in ("openai-entry", "API", "model-channels")
               for suffix in (".md", ".en.md"))
PATHS = ("ar.py", "requirements.txt", "server", "worker", "common", "adapters",
         "deploy/install-worker.sh", "deploy/requirements-worker.txt", "LICENSE", "COMMERCIAL.md",
         "third-party", "deploy/selfhost", *GUIDES)


def inputs():
    # A source ZIP has no Git index. In that case use only the enumerated,
    # verified runtime files, even if the ZIP was extracted inside another repo.
    manifest = ROOT / "SOURCES.json"
    if manifest.is_file() and not any((base / ".git").exists() for base in (ROOT, ROOT.parent)):
        raw = manifest.read_bytes()
        records = json.loads(raw)
        names = []
        for name, checksum in records.items():
            if not any(name == part or name.startswith(part + "/") for part in PATHS):
                continue
            path = ROOT / name
            if (".." in Path(name).parts or path.resolve() != path or not path.is_file()
                    or hashlib.sha256(path.read_bytes()).hexdigest() != checksum):
                raise ValueError(f"Source file does not match manifest: {name}")
            names.append(name)
        return names, (hashlib.sha256(raw).hexdigest()[:40] + "\n").encode()
    names = subprocess.check_output(["git", "ls-files", "-z", "--", *PATHS], cwd=ROOT).decode().split("\0")
    return names, subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT)


def build(dest, version=None, key=None):
    if version is None:
        version = (ROOT / "VERSION").read_text(encoding="ascii").strip()
    number(version)
    dest.mkdir(parents=True, exist_ok=True)
    names, revision = inputs()
    if not set(GUIDES).issubset(names):
        raise ValueError("Missing API guides in checkout")
    archive = dest / "site.tar.gz"
    with archive.open("wb") as f, gzip.GzipFile(filename="", mode="wb", fileobj=f, mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in sorted(["VERSION", ".release"] + [n for n in names if n]):
            if name == "VERSION":
                data = (version + "\n").encode()
            elif name == ".release":
                data = revision
            else:
                path = ROOT / name
                if path.is_symlink():
                    raise ValueError(name)
                data = path.read_bytes()
            info = tarfile.TarInfo(name)
            info.mode = 0o755 if name == "ar.py" or name.endswith(".sh") else 0o644
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    meta = {"version": version, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    manifest = dest / "release.json"
    manifest.write_text(json.dumps(meta, sort_keys=True) + "\n")
    bootstrap = dest / "install.py"
    bootstrap.write_bytes((ROOT / "deploy/selfhost/bootstrap.py").read_bytes())
    print("install.py SHA-256", hashlib.sha256(bootstrap.read_bytes()).hexdigest())
    print("site.tar.gz SHA-256", meta["sha256"])
    signature = dest / "release.sig"
    signature.unlink(missing_ok=True)
    if key:
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", manifest,
                        "-out", signature], check=True)
        pub = subprocess.check_output(["openssl", "pkey", "-in", key, "-pubout", "-outform", "DER"])
        if not pub.startswith(bytes.fromhex("302a300506032b6570032100")) or len(pub) != 44:
            signature.unlink()
            raise ValueError("Ed25519")
        print("--key", pub[-32:].hex())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", help="Override VERSION with a three-part release number")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--signing-key", type=Path)
    options = parser.parse_args()
    build(options.out, options.version, options.signing_key)
