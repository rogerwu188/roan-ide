"""Bind cloud attachments to the deployment, never to HTTP request attributes.

The system manager pins a read-only instance record into the mirror. Main
checks the peer independently before accepting any local attachment request.
"""
import json
import os
import re
import stat
from pathlib import Path

from common import config, site_spec
from common.object_store import StorageError

ROOT = Path("/etc/agent-runtime")
MOUNTS = Path("/run/agent-runtime-storage")
CGROUP = Path("/proc/self/cgroup")


def trusted(path, directory=False):
    st = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    return st.st_uid == 0 and not st.st_mode & 0o022 and kind(st.st_mode)


def unit_matches(name):
    # Unified hierarchy. A process sharing the service UID is not a site ID.
    unit = f"agent-runtime-cloud@{name}.service"
    # Do not accept a lookalike child under another service's delegated tree.
    pattern = r"0::/system[.]slice/(?:[^/]+[.]slice/)*" + re.escape(unit)
    return any(re.fullmatch(pattern, line) for line in CGROUP.read_text().splitlines())


def instance():
    path = ROOT / "instance.json"
    try:
        if not trusted(path):
            raise StorageError("STORAGE_IDENTITY")
        info = json.loads(path.read_text())
        if not isinstance(info, dict) or info.get("name") != config.ENV_FILE.parent.name:
            raise StorageError("STORAGE_IDENTITY")
        return info
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        raise StorageError("STORAGE_IDENTITY") from None


def managed_defaults():
    # Older releases did not always populate the two site-local defaults.
    # Never replace explicit settings, even if invalid. All uses still pass
    # identity(), source() and the platform's independent peer checks.
    if config.self_managed():
        return
    env = config.ENV_FILE
    if env.parent.parent != ROOT or env.name != "server.env" or env.parent.name == "main":
        return
    try:
        pinned = instance()
        if not pinned or not site_spec.ID.fullmatch(pinned.get("mirror_id", "")):
            return
        meta = env.parent / "project.json"
        if not trusted(ROOT, True) or not trusted(env.parent, True) or not trusted(meta):
            return
        record = json.loads(meta.read_text())
        if (not isinstance(record, dict) or record.get("mirror_id") != pinned["mirror_id"]
                or record.get("name") != pinned["name"]):
            return
    except (OSError, StorageError, TypeError, ValueError):
        return
    os.environ.setdefault("AGENT_RUNTIME_PROJECT", "pool-" + pinned["name"])
    os.environ.setdefault("AGENT_RUNTIME_S3_CREDS", str(env.parent / "s3.env"))


def moved_site():
    """Keep the original, immutable owner for billing, brands and access keys."""
    if config.self_managed():
        path = config.ENV_FILE.parent / "move-origin.json"
        if path.is_file():
            info = json.loads(path.read_bytes())
            if (info["hostname"] != config.get("AGENT_RUNTIME_PUBLIC_HOST")
                    or "pool-" + info["site"] != config.get("AGENT_RUNTIME_PROJECT")
                    or info["site"] in ("main", "samplesite") or not site_spec.ID.fullmatch(info["instance"])
                    or not site_spec.DOMAIN.fullmatch(info["source"])):
                raise StorageError("STORAGE_IDENTITY")
            return info


# Set once at database startup from the platform-installed copy of the registration.
_hosted_env = None


def remote_hosted():
    return _hosted_env == config.ENV_FILE and not config.self_managed()


def remote_accounting():
    # A migrated customer site has a separate transport but the same public ledger.
    return (config.self_managed() and not config.standalone()) or remote_hosted()


def uses_site_link():
    """A moved site keeps its original billing channel even on a customer server."""
    return remote_accounting() and not moved_site()


def identity():
    """None for ordinary deployments, fail closed for inconsistent pool metadata."""
    if moved := moved_site():
        return moved["instance"]  # keep the original namespace for imported files and snapshots
    if config.self_managed():
        return None
    env = config.ENV_FILE
    project = config.get("AGENT_RUNTIME_PROJECT")
    if env.parent.parent != ROOT or env.parent.name == "main":
        if project.startswith("pool-"):
            raise StorageError("STORAGE_IDENTITY")
        return None
    directory = env.parent
    name = directory.name
    meta = directory / "project.json"
    pinned = instance()
    try:
        if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name) or env.name != "server.env"
                or not trusted(ROOT, True) or not trusted(directory, True)
                or not trusted(meta) or (not pinned and not unit_matches(name))):
            raise StorageError("STORAGE_IDENTITY")
        record = json.loads(meta.read_text())
        if not isinstance(record, dict) or record.get("name") != name:
            raise StorageError("STORAGE_IDENTITY")
        if "mirror_id" not in record:
            if pinned or (directory / ".mirror.json").exists():
                raise StorageError("STORAGE_IDENTITY")
            return None
        mid = record["mirror_id"]
        if (pinned and pinned.get("mirror_id") != mid) or (not site_spec.ID.fullmatch(mid) or project != "pool-" + name
                or record["hostname"] != config.get("AGENT_RUNTIME_PUBLIC_HOST")):
            raise StorageError("STORAGE_IDENTITY")
        return mid
    except (OSError, ValueError, TypeError, KeyError):
        raise StorageError("STORAGE_IDENTITY") from None


def scope(conf):
    mid = identity()
    if mid:
        # An imported namespace still includes the mirror ID on a disk-only installation.
        bucket = conf["bucket"]
        if (conf["project"] != config.get("AGENT_RUNTIME_PROJECT")
                or not all(re.fullmatch(r"[A-Za-z0-9_-]+(?:[.][A-Za-z0-9_-]+)*", part)
                           for part in conf["prefix"].split("/"))
                or ((bucket or not config.self_managed()) and not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", bucket))):
            raise StorageError("STORAGE_CONFIG")
        return f"{conf['prefix']}/{conf['project']}/{mid}"
    return f"{conf['prefix']}/{conf['project']}"


def source(conf):
    mid = identity()
    path = Path(conf["creds"])
    if not mid or config.self_managed():  # even a moved site uses its own credentials, never managed mounts
        path = path.expanduser()
        if path.is_relative_to(MOUNTS):
            raise StorageError("STORAGE_IDENTITY")
        return path
    # Select exactly one source. The optional private mount is selected by
    # the service manager, never by probing after an error on the local file.
    local = config.ENV_FILE.parent / "s3.env"
    try:
        if path != local:
            if path != MOUNTS / mid / "s3.env" or not trusted(MOUNTS, True) or not trusted(path.parent, True):
                raise StorageError("STORAGE_CONFIG")
            # Even an invalid or broken local installation precludes switching.
            try:
                local.lstat()
            except FileNotFoundError:
                pass
            else:
                raise StorageError("STORAGE_CONFIG")
        try:
            st = path.lstat()
        except FileNotFoundError:
            if path == local and instance().get("independent") is False:
                return None  # only a root-enrolled, previously unconfigured mirror
            raise
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_mode & 0o027:
            raise StorageError("STORAGE_CONFIG")
        if path.resolve(strict=True) != path:
            raise StorageError("STORAGE_CONFIG")
    except (OSError, RuntimeError):
        raise StorageError("STORAGE_NOT_READY") from None
    return path


def object_key(conf, task, aid, name):
    if (not re.fullmatch(r"t_[0-9a-f]{16}", task) or not re.fullmatch(r"a_[0-9a-f]{16}", aid)
            or not re.fullmatch(r"[\w. ()-]{1,120}", name)):
        raise StorageError("STORAGE_SCOPE")
    return f"{scope(conf)}/{task}/{aid}-{name}"
