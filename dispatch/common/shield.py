"""Keep the worker itself alive when its orders use up the memory (2026-12-23, 示例工位: the worker shared one cgroup with 7
orders, sat an hour behind MemoryHigh, then one order's OOM kill made systemd stop the whole unit: OOMPolicy=stop).

- order(pid), every install: what the worker starts for an order gets a higher oom_score_adj, so the kernel ends that
  before the worker. Raising needs no privilege; children inherit it. The worker's own value stays as it is (only root
  can lower it).
- setup(), only where deploy/install-worker.sh set Delegate=memory and AGENT_RUNTIME_CGROUP_SPLIT=1: the unit's cgroup
  is divided into ar-daemon (supervisor and worker, memory.min) and ar-orders (memory.high below the unit's own), so
  the orders are slowed and reclaimed first and the heartbeat keeps running. Where cpu / io are delegated as well,
  ar-daemon (which also prepares, pushes and uploads) gets the larger cpu.weight and io.weight. ar-orders keeps the
  default 100, so chats in it lose nothing to other services; among the orders common/priority.py decides.

Linux only, best effort: whatever cannot be set leaves everything as it was. Never stops or moves a running order.
"""
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from common import machine, priority, protection

ENV = "AGENT_RUNTIME_CGROUP_SPLIT"
DAEMON, ORDERS, CLEANER = "ar-daemon", "ar-orders", "ar-cleaner"
CLEANER_HIGH = 512 << 20       # a cleanup subprocess keeps its page cache under this
ORDER_OOM_ADJ = 500            # counts like half the machine's memory more: always before the worker (about 100 MB)
DAEMON_MIN = protection.DAEMON_MB << 20
ORDER_MARGIN = DAEMON_MIN + CLEANER_HIGH
DAEMON_LOW = 256 << 20         # soft fallback where memory.min is unavailable
DAEMON_WEIGHT, ORDERS_WEIGHT = 400, 100
CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC = Path("/proc")

_orders: Optional[Path] = None


def own_cgroup(proc: Path = PROC, root: Path = CGROUP_ROOT) -> Optional[Path]:
    try:
        for line in (proc / "self/cgroup").read_text().splitlines():
            if line.startswith("0::/"):
                parts = line[4:].split("/")
                if any(part in ("", ".", "..") for part in parts):
                    return None
                here = root
                for part in parts:
                    here /= part
                    if here.is_symlink():
                        return None
                return here
    except (OSError, ValueError):
        pass
    return None


def _weights(unit: Path) -> None:
    """Each controller by itself: one that is not delegated or not supported is skipped."""
    try:
        available = (unit / "cgroup.controllers").read_text().split()
    except OSError:
        return
    for name in ("cpu", "io"):
        if name not in available:
            continue
        try:
            (unit / "cgroup.subtree_control").write_text("+" + name)
            for group, weight in ((ORDERS, ORDERS_WEIGHT), (DAEMON, DAEMON_WEIGHT)):
                (unit / group / f"{name}.weight").write_text(str(weight))
        except OSError as e:
            print(f"{name} weight: not set ({type(e).__name__})", flush=True)


def _stay_in_memory(daemon: Path) -> None:
    """2026-12-24 (示例工位): the worker's own pages went to the swap while a cleanup filled its cgroup with file cache, and
    every heartbeat then waited for a slow disk. What the kernel or the delegation does not offer is skipped."""
    for name, value in (("memory.swap.max", "0"), ("memory.low", str(DAEMON_LOW))):
        path = daemon / name
        try:
            if not path.exists():       # no swap accounting: never create a file in a cgroup's place
                raise FileNotFoundError
            if path.read_text().strip() != value:
                path.write_text(value)
        except OSError as e:
            print(f"memory protection: {name} not set ({type(e).__name__})", flush=True)


def _bytes(path: Path) -> Optional[int]:
    try:
        raw = path.read_text().strip()
        if raw == "max":
            return (1 << 63) - 1
        if raw.isdigit() and len(raw) <= 20:
            return int(raw)
    except (OSError, ValueError):
        pass
    return None


def _order_limit(unit: Path, proc: Path) -> Optional[int]:
    # Leave space below *both* service boundaries for the cleaner and all
    # daemon generations. Also cover unbounded services on small machines.
    bounds = []
    for key in ("memory.high", "memory.max"):
        value = _bytes(unit / key)
        if value and value < (1 << 63) - 1:
            bounds.append(value - min(ORDER_MARGIN, value // 2))
    try:
        for line in (proc / "meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                bounds.append(protection.order_ceiling(int(line.split()[1]) * 1024))
                break
    except (OSError, ValueError, IndexError):
        pass
    return min(bounds) // 4096 * 4096 if bounds else None


def _limits(unit: Path, proc: Path) -> None:
    """An older launcher may already have divided the unit. Keep stricter local limits."""
    for path, want, minimum in ((unit / DAEMON / "memory.min", DAEMON_MIN, True),
                                (unit / ORDERS / "memory.high", _order_limit(unit, proc), False)):
        if not want:
            continue
        current = _bytes(path)
        if current is not None and (current >= want if minimum else current <= want):
            continue
        try:
            # A blocking decrease of memory.high can make the caller do synchronous reclaim.
            with open(path, "w", opener=lambda name, flags: os.open(
                    name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)) as f:
                f.write(str(want))
        except OSError:
            pass  # the next check reports the read-back, even if only one write worked


def _ensure_min(path: Path, publisher: bool, wsl: bool, repair=None) -> Optional[int]:
    """Raise a known floor only. A successful systemctl exit alone is not proof."""
    unit = path.name
    want = protection.target(unit, publisher)
    value = _bytes(path / "memory.min")
    if value is None or value >= want << 20 or unit == DAEMON or (wsl and protection.SYSTEM.fullmatch(unit)):
        return value
    if repair:
        repair(unit, want)
    elif args := protection.min_command(unit, publisher):
        try:
            subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3)
        except (OSError, subprocess.SubprocessError):
            pass
    return _bytes(path / "memory.min")


def install_parents(publisher: bool, wsl: bool, root: Path = CGROUP_ROOT) -> None:
    """The installer runs outside the worker service, before the first heartbeat."""
    path = root
    for name in protection.parents():
        path /= name
        if path.is_symlink():
            return
        _ensure_min(path, publisher, wsl)


def enable_split(service: str) -> None:
    """Install a missing managed drop-in once. No service restart or changes to custom drop-ins."""
    match = protection.WORKER.fullmatch(service)
    if not match or not match[1]:
        return
    unit = Path.home() / ".config/systemd/user" / service
    directory = unit.with_name(service + ".d")
    if not unit.is_file() or directory.is_symlink() or os.path.lexists(directory / "10-memory-protection.conf"):
        return
    installer = Path(__file__).resolve().parents[1] / "deploy/install-worker.sh"
    try:
        subprocess.run(["bash", str(installer), "--protect", "--name", match[1]], timeout=10,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def check(publisher: bool, proc: Path = PROC, root: Path = CGROUP_ROOT, repair=None,
          worker_name: str = "") -> Optional[dict]:
    """Run away from the heartbeat. Only repair the known systemd user service hierarchy."""
    if not sys.platform.startswith("linux"):
        return None
    here = own_cgroup(proc, root)
    split = here is not None and here.name == DAEMON
    unit = here.parent if split else here
    if unit is None or not protection.WORKER.fullmatch(unit.name):
        service = f"agent-runtime-worker-{worker_name}.service"
        if worker_name and protection.WORKER.fullmatch(service):
            return dict(service=service, levels={}, state="unavailable", publisher=publisher)
        return None
    levels = {}
    result = dict(service=unit.name, levels=levels, state="ok", publisher=publisher)
    path = unit
    while path != root:
        if path != unit and path.name != "app.slice" and not protection.SYSTEM.fullmatch(path.name):
            result["state"] = "unavailable"
            return result
        levels[path.name] = None
        path = path.parent
    if split:
        levels[DAEMON] = None
        if (unit / ORDERS).is_dir():
            _limits(unit, proc)
    wsl = machine.is_wsl()
    path = here
    while path != root:
        name = path.name
        want = protection.target(name, publisher)
        value = _ensure_min(path, publisher, wsl, repair)
        levels[name] = value >> 20 if value is not None else None
        if value is None or value < (want << 20):
            if not protection.SYSTEM.fullmatch(name):
                result["state"] = "min"
            elif result["state"] == "ok":
                result["state"] = "basic"
        path = path.parent
    if not split or not (unit / ORDERS).is_dir() or os.environ.get(ENV) != "1":
        result["state"] = "split"
    else:
        high = _bytes(unit / ORDERS / "memory.high")
        limit = _order_limit(unit, proc)
        if high is None or limit is None or high > limit:
            result["state"] = "high"
    return result


def setup(proc: Path = PROC, root: Path = CGROUP_ROOT) -> bool:
    """Called by the supervisor before it starts a worker, and by each worker (which then only finds the groups)."""
    global _orders
    _orders = None
    if not sys.platform.startswith("linux") or os.environ.get(ENV) != "1":
        return False
    here = own_cgroup(proc, root)
    if here is None:
        return False
    if here.name == DAEMON:
        if not (here.parent / ORDERS).is_dir():
            return False
        _orders = here.parent / ORDERS
        _limits(here.parent, proc)
        _weights(here.parent)   # divided by an older supervisor, which knew nothing of weights
        _stay_in_memory(here)
        return True
    if not here.name.endswith(".service"):   # started by hand: that cgroup is not ours to divide
        return False
    daemon, orders = here / DAEMON, here / ORDERS
    try:
        # Only the initial supervisor can divide a service. A rolling upgrade
        # from an unsplit service must never move its existing tasks.
        pids = (here / "cgroup.procs").read_text().split()
        if len(pids) != 1 or (proc == PROC and pids[0] != str(os.getpid())):
            return False
        daemon.mkdir(exist_ok=True)
        orders.mkdir(exist_ok=True)
        (daemon / "cgroup.procs").write_text(pids[0])
        (here / "cgroup.subtree_control").write_text("+memory")
        _limits(here, proc)
    except OSError as e:
        print(f"memory protection: cgroup not divided ({type(e).__name__})", flush=True)
        return False
    _orders = orders
    _weights(here)
    _stay_in_memory(daemon)
    print("memory protection: worker and orders in separate cgroups", flush=True)
    return True


def cleaner_group(pid: Optional[int] = None, proc: Path = PROC, root: Path = CGROUP_ROOT) -> bool:
    """Put the cleaner subprocess in its own ar-cleaner group with memory.high 512M. Best effort: no delegation,
    no cgroup v2 or no permission leaves it where it is, with one line."""
    if not sys.platform.startswith("linux"):
        return False
    here = own_cgroup(proc, root)
    unit = here.parent if here is not None and here.name in (DAEMON, ORDERS) else None
    if unit is None:
        print("cleaner cgroup: not set (no ar-daemon group)", flush=True)
        return False
    group = unit / CLEANER
    try:
        group.mkdir(exist_ok=True)
        high = group / "memory.high"
        if not high.exists():
            raise FileNotFoundError
        high.write_text(str(CLEANER_HIGH))
        (group / "cgroup.procs").write_text(str(pid or os.getpid()))
        return True
    except OSError as e:
        print(f"cleaner cgroup: not set ({type(e).__name__})", flush=True)
        return False


def order(pid: Optional[int], proc: Path = PROC, low: bool = False) -> None:
    """A process just started for an order; what it starts from now on inherits the settings.
    low: an order on a repository, which gives way to the worker's own steps and to chats."""
    if low:
        priority.lower(pid, proc)
    if not pid or not sys.platform.startswith("linux"):
        return
    try:
        path = proc / str(pid) / "oom_score_adj"
        if int(path.read_text()) < ORDER_OOM_ADJ:
            path.write_text(str(ORDER_OOM_ADJ))
    except (OSError, ValueError):
        pass
    if _orders is not None:
        try:
            (_orders / "cgroup.procs").write_text(str(pid))
        except OSError:
            pass
