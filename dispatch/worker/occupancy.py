"""One inventory of visible references for a cleanup round, including partial Linux observations."""
import ctypes
import json
import logging
import os
import re
import stat
import struct
import subprocess
import sys
from functools import cache
from pathlib import Path

from worker import cleanup_proc, pace

TASK = re.compile(r"(t_[a-f0-9]{16})(?:-retry-\d+)?")
UNKNOWN = "有进程的占用情况无法核实，下轮重新检查"
SHARED = "无法检查其他用户的进程，路径上没有本用户独占的目录（如 0700），下轮重新检查"

# Exact executable names only. In particular, never match "docker" in a path,
# a command-line argument, a truncated name or a file opened by another program.
MAC_VM_SHARES = frozenset({
    "com.apple.Virtualization.VirtualMachine",
    "colima", "lima", "limactl", "lima-hostagent", "virtiofsd",
    "com.docker.virtualization", "com.docker.vmm", "com.docker.hyperkit",
    "com.docker.driver.amd64-linux", "com.docker.driver.arm64-linux",
    "com.docker.backend", "com.docker.osxfs", "com.docker.grpcfuse", "com.docker.virtiofsd",
})
ARGUMENT = re.compile(r"\s+(?=[-/]|\w+=)")


@cache
def mac_pidpath():
    try:
        return ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath if sys.platform == "darwin" else None
    except (OSError, AttributeError):
        return None


def display_program(command):
    # lsof's c field is not argv. If it nevertheless looks like a command
    # line, never show options or paths and never exempt it as a VM.
    return os.path.basename(ARGUMENT.split(command, 1)[0])


def mac_command(pid, raw):
    if ARGUMENT.search(raw):
        return raw
    name = os.path.basename(raw) if raw.startswith("/") else raw
    # +c 0 removes lsof's column limit. Darwin can still supply a short
    # kernel name. A prefix alone is never enough to grant an exception.
    if len(os.fsencode(name)) >= 15 and (resolve := mac_pidpath()):
        buf = ctypes.create_string_buffer(4096)
        if resolve(pid, buf, len(buf)) > 0:
            full = os.path.basename(os.fsdecode(buf.value))
            if full.startswith(name):
                return full
    return name


def mac_files(output):
    """Each p starts a new process, even when two PIDs hold the very same file."""
    pid, command = None, None
    for line in output.splitlines():
        if line.startswith(b"p"):
            value = line[1:]
            pid = int(value) if value.isdigit() and len(value) <= 9 else None
            command = None
        elif line.startswith(b"c") and pid is not None:
            command = mac_command(pid, os.fsdecode(line[1:]))
        elif line.startswith(b"n/"):
            yield os.fsdecode(line[1:]), command


def birth(path):
    """ctime is *not* creation time. Linux statx may lack STATX_BTIME on older filesystems."""
    value = getattr(path.lstat(), "st_birthtime", None)
    if value is not None or sys.platform != "linux":
        return value
    statx = getattr(ctypes.CDLL(None), "statx", None)
    buf = ctypes.create_string_buffer(256)
    if statx and not statx(-100, os.fsencode(path), 0x100, 0x800, buf):
        if struct.unpack_from("=I", buf)[0] & 0x800:
            return struct.unpack_from("=q", buf, 80)[0]
    return None


def identity(proc):
    try:
        _, group, start = cleanup_proc.fields(proc)
        return group, start
    except (OSError, IndexError, ValueError):
        return None, None


def token(proc, info):
    """The same process as before? Its start tick and owner say so. Not the inode: procfs makes a new one for a
    live process whenever the kernel drops its cache, which is all the time on a machine short of memory."""
    start = identity(proc)[1]
    return (("inode", info.st_ino) if start is None else ("start", start)), info.st_uid


def status(proc):
    try:
        with (proc / "status").open("rb") as f:
            return dict(line.split(b":", 1) for line in f if b":" in line)
    except OSError:
        return {}


def command_paths(proc):
    """Cache users may name an idle directory without keeping an open FD there."""
    try:
        for arg in (proc / "cmdline").read_bytes().split(b"\0"):
            for word in os.fsdecode(arg).split("="):
                if word.startswith("/"):
                    yield word
        for item in (proc / "environ").read_bytes().split(b"\0"):
            key, _, value = item.partition(b"=")
            if key in (b"TMPDIR", b"TMP", b"TEMP", b"UV_CACHE_DIR") and value.startswith(b"/"):
                yield os.fsdecode(value)
    except OSError:
        return


def sleeping(fields):
    """A single sleeping thread cannot acquire new references without being scheduled.
    Take this sample *before* the inventory. No counters, or other threads: recheck."""
    try:
        if fields[b"Threads"].strip() == b"1" and fields[b"State"].strip().startswith(b"S"):
            return int(fields[b"voluntary_ctxt_switches"]), int(fields[b"nonvoluntary_ctxt_switches"])
    except (KeyError, ValueError):
        pass
    return None


def records(base):
    """Read PGIDs, (PID, start tick) pairs and attempt scopes once. Only a complete
    agents registry can rule out ancestry in a task group. Keep positive matches even
    when another record is unreadable."""
    groups, pids, scopes, all_groups = {}, {}, {}, set()
    found, valid = False, True
    if base:
        for pattern in ("agents-*.json", "guard-*.json"):
            agents = pattern.startswith("agents-")
            for path in base.glob(pattern):
                try:
                    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                        info = os.fstat(f.fileno())
                        if info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode):
                            raise ValueError()
                        data = json.load(f)
                    found |= agents
                    for task, row in data.items():
                        pgid = row.get("pgid")
                        if agents and (type(pgid) is not int or pgid < 1):
                            valid = False
                        for group in [pgid, *row.get("pgids", ())]:
                            if type(group) is int and group > 0:
                                all_groups.add(group)
                                if group > 1 and TASK.fullmatch(task):
                                    groups.setdefault(group, set()).add(task)
                        if not TASK.fullmatch(task):
                            continue
                        for pid, start in row.get("pids", {}).items():
                            pids.setdefault((pid, start), set()).add(task)
                        if row.get("scope"):
                            scopes[row["scope"]] = task
                except (OSError, ValueError, TypeError, AttributeError):
                    valid = False
    return (groups, pids, scopes), all_groups if found and valid else None


def denied_task(proc, scan, refused, before):
    """Only keep task identifiers. Never retain or log process environments or command lines."""
    groups, pids, scopes = scan.records
    group, start = identity(proc)
    tasks = groups.get(group, set()) | pids.get((proc.name, start), set())
    unresolved = False
    try:
        env = (proc / "environ").read_bytes().split(b"\0")
        for field in env:
            key, _, value = field.partition(b"=")
            if key == b"AR_WORKER_TASK":
                tasks.add(os.fsdecode(value))
            if key == b"AR_WORKER_SCOPE":
                task = scopes.get(os.fsdecode(value))
                if task:
                    tasks.add(task)
                else:
                    unresolved = True
    except PermissionError:
        refused.add("environ")
    except OSError:
        pass
    hints = set()
    try:
        args = (proc / "cmdline").read_bytes()
        hints.update(os.fsdecode(t) for t in re.findall(rb"t_[0-9a-f]{16}", args))
    except PermissionError:
        refused.add("cmdline")
    except OSError:
        pass
    # A preview may be launched in a terminal, outside the worker service.
    # Look at the entire hierarchy, including nested transient task scopes.
    try:
        lines = (proc / "cgroup").read_text().splitlines()
        for line in lines:
            hints.update(re.findall(r"t_[0-9a-f]{16}", line))
            if line.startswith("0::") or ":name=systemd:" in line:
                units = {p for p in line.split("/") if p.endswith((".service", ".scope"))}
                if scan.unit in units or cleanup_proc.worker_group(line):
                    unresolved |= not tasks
    except PermissionError:
        refused.add("cgroup")
        unresolved = True
    except (OSError, UnicodeError):
        pass
    if not tasks and scan.pgids and group in scan.pgids:
        unresolved = True  # registered group without a usable task identity
    started = scan.boot + start / os.sysconf("SC_CLK_TCK") if start and scan.boot and scan.boot > 0 else None
    separate = (not tasks and not unresolved and
                cleanup_proc.independent(proc, before, scan.pgids, scan.unit))
    if (group, start) != identity(proc):
        unresolved = True
    return tasks, hints, started, unresolved, separate


class Scan:
    def __init__(self, root, state_dir=None, *, strict=False, log=None, worker_unit=None):
        self.root, self.state_dir = root, state_dir
        self.names = set()
        self.commands = set()
        self.unknown = self.foreign = False
        self.denied = {}
        self.refusals = {}
        self.log = log or logging.info
        self.seen = {}
        self.readable = {}
        self.checked = set()
        self.linux = (root / "self/fd").is_dir()
        if not self.linux:
            try:
                result = subprocess.run(pace.gently(["lsof", "-nP", "+c", "0", "-Fpcn"]),
                                        check=strict, capture_output=True, timeout=pace.left(30))
            except (OSError, subprocess.SubprocessError):
                if not strict:
                    raise
                from worker.clean_policy import Keep
                raise Keep("unknown", UNKNOWN) from None
            self.holders = {}
            for name, command in mac_files(result.stdout):
                self.names.add(name)  # cache and non-task checks still see every reference
                self.holders.setdefault(command, set()).add(name)
            if result.returncode and not result.stdout:
                raise subprocess.CalledProcessError(result.returncode, "lsof")
            self.unknown = bool(result.returncode or result.stderr or not self.names)
            self.commands = None
            return
        self.registry()
        from worker.resguard import service_unit
        self.unit = worker_unit or service_unit(root / "self")
        try:
            with (root / "stat").open("rb") as f:
                self.boot = next((int(s.split()[1]) for s in f if s.startswith(b"btime ")), None)
        except (OSError, ValueError, IndexError):
            self.boot = None
        for proc in root.iterdir():
            if proc.name.isdigit():
                self.inspect(proc)

    def registry(self):
        self.records, self.pgids = records(self.state_dir)

    def mac_holders(self, path):
        from worker.clean_policy import Keep
        target, prefix = str(path), str(path) + "/"
        programs = {program for program, names in self.holders.items()
                    if target in names or any(n.startswith(prefix) for n in names)}
        if self.unknown or not programs or not all(programs):
            raise Keep("unknown", UNKNOWN)
        return programs

    def cache_paths(self):
        if not self.linux and self.commands is None:
            self.commands = set()
            try:
                ps = subprocess.run(pace.gently(["ps", "-axo", "args="]), capture_output=True, timeout=30)
                for word in ps.stdout.decode(errors="replace").split():
                    self.commands.update(part for part in word.split("=") if part.startswith("/"))
                self.commands.update("/private" + p for p in self.names | self.commands
                                     if p.startswith(("/tmp/", "/var/")))
            except (OSError, subprocess.SubprocessError):
                self.commands = None
        if self.commands is None or (not self.linux and not self.names):
            return None
        return self.names | self.commands

    def inspect(self, proc):
        refused = set()
        try:
            before = proc.lstat()
            known = token(proc, before)
            fields = status(proc)
            self.commands.update(command_paths(proc))
            denied = no_exe = False
            try:
                descriptors = list((proc / "fd").iterdir())
                self.readable[proc.name] = sleeping(fields)
            except PermissionError:
                denied, descriptors = True, []
                refused.add("fd")
            for link in (proc / "cwd", proc / "exe", *descriptors):
                try:
                    name = os.readlink(link)
                    if name.startswith("/"):
                        self.names.add(name.removesuffix(" (deleted)"))
                except PermissionError:
                    denied = True
                    refused.add(link.relative_to(proc).as_posix())
                except FileNotFoundError:
                    if link.parent == proc:
                        denied = True
                        no_exe |= link.name == "exe"
            try:
                with (proc / "maps").open(errors="surrogateescape") as maps:
                    for line in maps:
                        if "/" in line:
                            self.names.add(line[line.index("/"):].rstrip("\n").removesuffix(" (deleted)"))
            except PermissionError:
                denied = True
                refused.add("maps")
            if denied:
                uids = fields.get(b"Uid", b"").split()
                if len(uids) != 4 or not all(u.isdigit() for u in uids):
                    self.unknown = True
                    refused.add("status/Uid")
                elif no_exe and b"VmSize" not in fields:
                    pass  # kernel thread or zombie
                elif os.geteuid() in map(int, uids):
                    self.readable.setdefault(proc.name, sleeping(fields))
                    self.denied[proc.name] = denied_task(proc, self, refused, before)
                elif before.st_uid != os.geteuid() and stat.S_ISDIR(before.st_mode):
                    self.foreign = True
                else:
                    self.unknown = True
            after = proc.lstat()
            current = token(proc, after)
            if known != current:
                self.unknown = True
            self.seen[proc.name] = current
        except (FileNotFoundError, ProcessLookupError):
            try:
                proc.lstat()
            except (FileNotFoundError, ProcessLookupError):
                return
            self.unknown = True
        except PermissionError:
            self.unknown = True
            refused.add("stat")
        finally:
            # Never include argv, env, the target of a descriptor, or file contents.
            if refused and self.refusals.get(proc.name) != refused:
                self.refusals[proc.name] = refused
                if proc.name in self.denied or self.unknown:
                    fields = ", ".join(sorted(refused)[:8])
                    self.log(f"cleanup: PID {proc.name} /proc/{proc.name} 无法读取 {fields}，按任务归属复核")

    def refresh(self, target):
        """Recheck partially visible processes, new/reused PIDs and mutable references.
        Visible references are sticky until the end of this round."""
        needle = os.fsencode(target)
        pids = os.listdir(self.root)
        if self.denied:
            self.registry()
            for pid in self.denied.keys() - set(pids):
                self.denied.pop(pid)
        for pid in pids:
            if not pid.isdigit():
                continue
            proc = self.root / pid
            try:
                info = proc.lstat()
                if pid in self.denied or self.seen.get(pid) != token(proc, info):
                    self.denied.pop(pid, None)
                    self.inspect(proc)
                elif pid in self.readable:
                    if self.readable[pid] is not None and self.readable[pid] == sleeping(status(proc)):
                        continue
                    try:
                        descriptors = os.listdir(proc / "fd")
                    except PermissionError:
                        if pid not in self.denied:
                            self.inspect(proc)
                            continue
                        descriptors = ()
                    for link in ("cwd", "exe", *("fd/" + n for n in descriptors)):
                        try:
                            name = os.readlink(str(proc) + "/" + link)
                            if name.startswith(target):
                                self.names.add(name.removesuffix(" (deleted)"))
                        except FileNotFoundError:
                            continue
                        except PermissionError:
                            if pid not in self.denied:
                                self.inspect(proc)
                            continue
                    with (proc / "maps").open("rb") as f:
                        for line in f:
                            if needle in line:
                                self.names.add(os.fsdecode(line[line.index(b"/"):].rstrip(b"\n")).removesuffix(" (deleted)"))
            except (FileNotFoundError, ProcessLookupError):
                if proc.exists():
                    self.inspect(proc)
            except PermissionError:
                if pid not in self.denied:
                    self.inspect(proc)

    def renew(self):
        """A partially visible PID that ended or was reused is looked at again now. Its old record must not hold
        back every other directory until the end of the round."""
        for pid in list(self.denied):
            proc = self.root / pid
            try:
                if self.seen.get(pid) == token(proc, proc.lstat()):
                    continue
            except (FileNotFoundError, ProcessLookupError):
                self.denied.pop(pid)
                continue
            except PermissionError:
                continue
            self.denied.pop(pid)
            self.inspect(proc)

    def check(self, path, chain, *, recheck=False):
        from worker.clean_policy import Keep
        target = str(path)
        self.renew()
        if target in self.names or any(n.startswith(target + "/") for n in self.names):
            return True
        if recheck and self.linux:
            self.refresh(target)
            return self.check(path, chain)
        if chain is not None and self.unknown:
            raise Keep("unknown", UNKNOWN)
        if chain is not None and self.foreign and not any(stat.S_ISDIR(mode) and uid == os.geteuid() and not mode & 0o077
                                    for _, _, uid, mode in chain):
            raise Keep("unknown", SHARED)
        if self.denied:
            task = next((p for p in (path, *path.parents) if TASK.fullmatch(p.name)), None)
            blocked = []
            created = birth(task or path)
            tid = task.name.split("-")[0] if task else None
            for pid, (tasks, hints, started, unresolved, separate) in self.denied.items():
                if tid and (any(t.split("-")[0] == tid for t in tasks) or tid in hints):
                    self.log(f"cleanup: {task.name} PID {pid} 仍关联此任务，保留目录")
                    return True
                if tid and tasks and not unresolved and all(TASK.fullmatch(t) for t in tasks):
                    continue
                # btime has only second precision. An unmatched worker scope is never a negative proof.
                if not unresolved and not tasks and (separate or started and created and started + 2 < created):
                    try:
                        proc = self.root / pid
                        if self.seen.get(pid) == token(proc, proc.lstat()):
                            continue
                    except (FileNotFoundError, ProcessLookupError):
                        continue
                    except PermissionError:
                        pass
                if chain is not None:
                    blocked.append(pid)
            if blocked:
                label = task.name if task else "当前目录"
                detail = f"{label} PID {','.join(blocked)} {UNKNOWN}"
                self.log("cleanup: " + detail)
                raise Keep("unknown", detail)
        return False
