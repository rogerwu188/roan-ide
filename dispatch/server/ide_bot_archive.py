"""Read the IDE's ordered bot transport without extracting any files on the server."""
import gzip
import io
import re
import tarfile
import zlib
from datetime import datetime

from fastapi import HTTPException

from server import ide_skill_archive as archive
from server.ide_cloud import MIB, check, identifier, parse, sha

ROOT = "dev.roan.bot-sharing/"
ROLES = {"SOUL.md": "soul", ROOT + "bot.json": "manifest", "avatar.png": "avatar"}
DIGEST_FIELDS = ("path", "role", "executable", "classification", "identitySha256")


def valid(ok):
    check(ok, 422, "invalid_bot_package")


def role_for(path):
    archive.path_check(path)
    if re.fullmatch(r"memory/[a-z0-9][a-z0-9-]{0,63}\.md", path):
        return "memory"
    skill = re.fullmatch(r"skills/([a-z0-9][a-z0-9-]{0,63})/.+", path)
    if skill:
        return "skill:" + skill[1]
    valid(path in ROLES)
    return ROLES[path]


def declared(bot, paths, roles):
    valid(isinstance(bot["skills"], list) and len(bot["skills"]) <= 64)
    valid(isinstance(bot["memory"], list) and len(bot["memory"]) <= 64)
    memory = {"memory/" + x["topic"] + ".md" for x in bot["memory"]}
    skills = {x["name"] for x in bot["skills"]}
    valid(len(memory) == len(bot["memory"]) and len(skills) == len(bot["skills"]))
    valid(memory == {path for path in paths if path.startswith("memory/")})
    valid(skills == {role[6:] for role in roles if role.startswith("skill:")})
    valid(all(f"skills/{skill}/SKILL.md" in paths for skill in skills))
    valid(("image" in bot.get("avatar", {})) == ("avatar" in roles))


def inspect(stream):
    path, meta = archive.read_entry(stream, manifest=True)
    valid(path == ROOT + "manifest.json" and meta.keys() == archive.COMMON |
          {"kind", "name", "displayName", "files", "botDigest"})
    valid(meta["kind"] == "bot" and type(meta["schemaVersion"]) is int and meta["schemaVersion"] == 1)
    for key in ("packageId", "versionId"):
        identifier(meta, key)
    valid(re.fullmatch("bot-[a-z0-9-]{1,60}", meta["name"]))
    stamp = meta["createdAt"]
    valid(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)", stamp))
    datetime.fromisoformat(re.sub(r"\.\d+", "", stamp).replace("Z", "+00:00"))
    for key, limit in (("displayName", 80), ("description", 200)):
        line = meta[key]
        valid(isinstance(line, str) and line.strip() == line and len(line.encode("utf-16-be")) <= 2 * limit
              and line.isprintable())
    valid(meta["displayName"])
    inventory = meta["files"]
    valid(isinstance(inventory, list) and 2 <= len(inventory) <= 512)
    seen, folders, roles, total = set(), set(), set(), 0
    previous = b""
    bot = None
    for file in inventory:
        valid(isinstance(file, dict) and file.keys() == archive.FILE_KEYS | {"role"})
        path = file["path"]
        role = role_for(path)
        order = path.encode("utf-16-be")
        valid(order > previous)
        previous = order
        folded = path.casefold()
        parts = folded.split("/")
        parents = {"/".join(parts[:i]) for i in range(1, len(parts))}
        valid(folded not in seen and folded not in folders and not parents.intersection(seen))
        folders.update(parents)
        seen.add(folded)
        roles.add(role)
        valid(role == file["role"] and type(file["executable"]) is bool)
        if not role.startswith("skill:"):
            valid(not file["executable"] and (file["classification"] == "binary") == (role == "avatar"))
        info, payload = archive.read_entry(stream)
        valid(info.name == path and bool(info.mode & 0o111) == file["executable"])
        valid(type(file["size"]) is int and info.size == file["size"] and sha(payload) == file["sha256"])
        valid(file["classification"] in ("text", "binary"))
        normalized = payload
        if file["classification"] == "text":
            valid(b"\0" not in payload)
            text = payload.decode("utf-8-sig")
            if not file["executable"]:
                normalized = text.replace("\r\n", "\n").replace("\r", "\n").encode()
        valid(sha(normalized) == file["identitySha256"])
        if role == "avatar":
            valid(len(payload) <= 2 * MIB and payload.startswith(b"\x89PNG\r\n\x1a\n"))
        if role == "manifest":
            valid(len(payload) <= 256 * 1024)
            bot = parse(payload)
        total += len(payload)
        valid(total <= 32 * MIB)
    valid("soul" in roles and bot and bot["name"] == meta["displayName"] and bot["schemaVersion"] == 1)
    declared(bot, {file["path"] for file in inventory}, roles)
    valid(archive.identity(inventory, DIGEST_FIELDS) == meta["botDigest"])
    valid(stream.read(1024) == bytes(1024))
    while True:
        tail = stream.read(65536)
        check(stream.tell() <= archive.MAX_ARCHIVE, 413, "skill_package_expanded_size_limit")
        if not tail:
            return meta
        valid(len(tail) % 512 == 0 and not any(tail))


def manifest(data):
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            return inspect(stream)
    except HTTPException as exc:
        if exc.status_code == 413:
            raise
        valid(False)
    except (KeyError, TypeError, AttributeError, OSError, EOFError, ValueError, zlib.error,
            tarfile.TarError, RecursionError, OverflowError):
        valid(False)
