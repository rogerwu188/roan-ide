"""Validate the IDE's ordered USTAR format in memory. Never extract or run a user's files."""
import gzip
import hashlib
import io
import json
import re
import tarfile
import unicodedata
import zlib
from datetime import datetime

from fastapi import HTTPException

from server.ide_sharing import IDENTIFIER, MIB, require

MAX_ARCHIVE = 40 * MIB
BUNDLE = "dev.roan.skill-sharing/manifest.json"
RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", re.I)
NAME = re.compile("[a-z0-9][a-z0-9-]{0,63}")
PLUGIN = re.compile(r"(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?")
COMMON = {"schemaVersion", "packageId", "versionId", "description", "createdAt"}
FILE_KEYS = {"path", "size", "executable", "classification", "sha256", "identitySha256"}


def valid(condition):
    require(condition, 422, "invalid_skill_package")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def identity(rows, keys):
    # JSON.stringify in computeSkillPackageDigest / computeSkillBundleDigest uses insertion order.
    values = [{key: row[key] for key in keys} for row in rows]
    return digest(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode())


def path_check(path):
    parts = path.split("/")
    valid(len(parts) <= 16 and len(path.encode()) <= 1024 and unicodedata.normalize("NFC", path) == path)
    for part in parts:
        valid(part and not part.endswith((" ", ".")) and not RESERVED.fullmatch(part)
              and len(part.encode()) <= 255 and not re.search(r'[\x00-\x1f\\:*?"<>|]', part))


def read_entry(stream, *, manifest=False):
    header = stream.read(512)
    valid(len(header) == 512 and header[257:265] == b"ustar\x0000" and header[156] in (0, 48))
    info = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
    valid(info.size >= 0 and not info.linkname and not info.mode & 0o7000)
    require(info.size <= (MIB if manifest else 4 * MIB), 413, "skill_package_expanded_size_limit")
    data = stream.read(info.size)
    padding = -info.size % 512
    valid(len(data) == info.size and stream.read(padding) == bytes(padding))
    if manifest:
        valid(not info.mode & 0o111)
        value = json.loads(data.decode())
        valid(isinstance(value, dict))
        return info.name, value
    return info, data


def check_files(stream, skill, prefix):
    files = skill["files"]
    name = skill["name"]
    valid(NAME.fullmatch(name) and not RESERVED.fullmatch(name))
    valid(isinstance(skill["description"], str) and len(skill["description"]) <= 4096)
    valid(isinstance(files, list) and 1 <= len(files) <= 512)
    seen = set()
    directories = set()
    previous = b""
    for file in files:
        valid(isinstance(file, dict) and file.keys() == FILE_KEYS)
        path = file["path"]
        path_check(path)
        order = path.encode("utf-16-be")
        valid(order > previous)
        previous = order
        folded = path.lower()
        parts = folded.split("/")
        parents = {"/".join(parts[:i]) for i in range(1, len(parts))}
        valid(folded not in seen and folded not in directories and not parents.intersection(seen))
        directories.update(parents)
        seen.add(folded)
        info, data = read_entry(stream)
        valid(info.name == prefix + path and type(file["size"]) is int and file["size"] == info.size
              and file["executable"] is bool(info.mode & 0o111) and file["sha256"] == digest(data))
        normalized = None
        if b"\0" not in data:
            try:
                normalized = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").encode()
            except UnicodeError:
                pass
        valid(file["classification"] == ("binary" if normalized is None else "text"))
        expected = data if normalized is None or file["executable"] else normalized
        valid(file["identitySha256"] == digest(expected))
    valid(any(f["path"] == "SKILL.md" for f in files))
    valid(identity(files, ("path", "executable", "classification", "identitySha256")) == skill["digest"])


def inspect_stream(stream):
    path, manifest = read_entry(stream, manifest=True)
    if path == "plugin.json":
        plugin = manifest
        path, manifest = read_entry(stream, manifest=True)
        valid(path == BUNDLE and manifest.keys() == COMMON | {"skills", "bundleName", "bundleDigest"})
        valid(plugin["name"] == manifest["bundleName"] and plugin["version"] == manifest["versionId"]
              and PLUGIN.fullmatch(plugin["name"]) and isinstance(plugin.get("description", ""), str))
        if "$schema" in plugin:
            valid(plugin["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json")
        skills = manifest["skills"]
        valid(isinstance(skills, list) and 1 <= len(skills) <= 512)
        names, ids = [], set()
        for skill in skills:
            valid(isinstance(skill, dict) and skill.keys() == {"name", "id", "description", "digest", "files"})
            valid(IDENTIFIER.fullmatch(skill["id"]) and skill["id"] not in ids)
            valid(not names or names[-1] < skill["name"])
            names.append(skill["name"])
            ids.add(skill["id"])
        valid(identity(skills, ("id", "name", "digest")) == manifest["bundleDigest"])
    else:
        valid(path == "manifest.json" and manifest.keys() == COMMON | {"files", "name", "packageDigest"})
        skills = [manifest | {"digest": manifest["packageDigest"]}]
    valid(type(manifest["schemaVersion"]) is int and manifest["schemaVersion"] == 1)
    valid(IDENTIFIER.fullmatch(manifest["packageId"]) and IDENTIFIER.fullmatch(manifest["versionId"]))
    valid(isinstance(manifest["description"], str) and len(manifest["description"]) <= 4096)
    stamp = manifest["createdAt"]
    valid(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)", stamp))
    datetime.fromisoformat(re.sub(r"\.\d+", "", stamp).replace("Z", "+00:00"))
    total = count = 0
    for skill in skills:
        valid(isinstance(skill["files"], list))
        count += len(skill["files"])
        total += sum(f["size"] for f in skill["files"])
        require(count <= 512 and total <= 32 * MIB, 413, "skill_package_total_size_limit")
        prefix = f"skills/{skill['name']}/" if "skills" in manifest else "skill/"
        check_files(stream, skill, prefix)
    valid(stream.read(1024) == bytes(1024))
    while True:
        tail = stream.read(65536)
        require(stream.tell() <= MAX_ARCHIVE, 413, "skill_package_expanded_size_limit")
        if not tail:
            break
        valid(len(tail) % 512 == 0 and not any(tail))
    return json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode().decode()


def inspect_archive(data):
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            return inspect_stream(stream)
    except (KeyError, TypeError, AttributeError, ValueError, EOFError, OSError, zlib.error,
            tarfile.TarError, RecursionError, OverflowError):
        raise HTTPException(422, {"code": "invalid_skill_package"}) from None
