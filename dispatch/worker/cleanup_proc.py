"""Linux evidence for a *partially* visible PID, after checking visible references.

Never use a ctime or mtime as a birth time. Never infer independence from
a name alone or from an absent process registry. Only the verdict for this
specific path may be used, and only for the current procfs scan.
"""
import os
import re


def fields(proc):
    # comm may itself contain spaces, ')' and newlines.
    raw = (proc / "stat").read_bytes()
    if raw.partition(b" ")[0] != proc.name.encode():
        raise ValueError
    tail = raw.rsplit(b") ", 1)[-1].split()
    parent, group, ticks = int(tail[1]), int(tail[2]), int(tail[19])
    if parent < 0 or group <= 0 or ticks <= 0:
        raise ValueError
    return parent, group, ticks


def cgroup(proc):
    groups = [line[3:] for line in (proc / "cgroup").read_text().splitlines() if line.startswith("0::/")]
    if len(groups) != 1 or groups[0] == "/" or ".." in groups[0].split("/"):
        raise ValueError
    return groups[0]


def worker_group(cg):
    return any(part == "ar-orders" or part.startswith("agent-runtime-worker") for part in cg.split("/"))


def system_agent(proc, cg):
    """Only exact service and executable combinations. No argv in reports."""
    uid = os.geteuid()
    base = f"/user.slice/user-{uid}.slice/"
    unit = base + f"user@{uid}.service/"
    if not cg.startswith(base) or worker_group(cg):
        return False
    comm = (proc / "comm").read_text().rstrip("\n")
    argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    if comm == "(sd-pam)" and cg == unit + "init.scope":
        return argv == [b"(sd-pam)"]
    if comm == "ssh-agent" and re.fullmatch(re.escape(base) + r"session-c?\d+\.scope", cg):
        return argv == [b"/usr/bin/ssh-agent", b"-s"]
    if comm == "gpg-agent" and cg == unit + "app.slice/gpg-agent.service":
        return argv == [b"/usr/bin/gpg-agent", b"--supervised"]
    if comm == "fusermount3" and cg == unit + "session.slice/xdg-document-portal.service":
        return (len(argv) == 5 and argv[0] in (b"fusermount3", b"/usr/bin/fusermount3")
                and argv[1] == b"-o" and argv[3:] == [b"--", f"/run/user/{uid}/doc".encode()])
    if comm in ("chrome-sandbox", "chrome") and re.fullmatch(
            re.escape(unit) + r"app.slice/app-(google-chrome|chromium)-[\w-]+\.scope", cg):
        return argv[0] in (b"/opt/google/chrome/chrome", b"/usr/lib/chromium/chromium") and b"--type=zygote" in argv
    return False


def outside(proc, groups, unit):
    if groups is None:
        return False
    lineage = []
    while len(lineage) < 128:
        info, cg = fields(proc), cgroup(proc)
        parent, pgid, _ = info
        if pgid in groups or worker_group(cg) or (unit and unit in cg.split("/")):
            return False
        lineage.append((proc, info, cg))
        if proc.name == "1" and parent == 0:
            return all(fields(p) == stat and cgroup(p) == group for p, stat, group in reversed(lineage))
        if not parent:
            break
        proc = proc.parent / str(parent)
    return False


def independent(proc, before, groups, unit):
    """Positive evidence only. Recheck identity and ancestry before accepting an exemption."""
    try:
        info, cg = fields(proc), cgroup(proc)
        if (unit and unit in cg.split("/")) or worker_group(cg) or (groups and info[1] in groups):
            return False
        try:
            known = system_agent(proc, cg) and cg == cgroup(proc)
        except (OSError, ValueError):
            known = False
        return ((known or outside(proc, groups, unit)) and info == fields(proc)
                and before.st_uid == proc.lstat().st_uid)   # info has the start tick; a procfs inode is not an identity
    except (OSError, ValueError, IndexError):
        return False
