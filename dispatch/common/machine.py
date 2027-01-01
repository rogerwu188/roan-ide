"""an earlier change 补充4 / 补充1: what a machine says about itself, and how /admin names and draws it.

Worker side (read_identity, read_resources): the computer's own name and model, and how much memory and disk is
free. macOS: `scutil --get ComputerName` + `sysctl -n hw.model`; Linux (os "wsl" inside Windows): the host name +
/sys/devices/virtual/dmi/id/product_name. What cannot be read is left empty (never guessed, never an error).
WSL also needs the distribution and Linux account for sign-in. No serial number or network address.

Server side (clean_report, describe): the report is cut down to short plain text; the machine's kind (laptop /
desktop / Linux host) picks its icon, and the title is 「编号# 读到的电脑名」 with 「型号 · 系统」 under it (an
admin's note goes after them, it never replaces the name). A worker that reports nothing is named by its host.
"""
import hashlib
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

CTRL = re.compile(r"[\x00-\x1f\x7f<>]")
# what DMI says when the maker filled in nothing
JUNK = {"", "to be filled by o.e.m.", "to be filled by oem", "default string", "system product name", "none",
        "not applicable", "not specified", "o.e.m.", "oem", "unknown", "invalid", "n/a", "na", "product name"}
OS_LABELS = {"macos": "macOS", "linux": "Linux", "windows": "Windows", "wsl": "Windows（WSL）"}
NAME_MAX, MODEL_MAX = 64, 64

# Apple's model ids: the old ones name the product; the newer MacNN,N do not, so the known ones are listed
MAC_PREFIX = (("MacBookAir", "MacBook Air"), ("MacBookPro", "MacBook Pro"), ("MacBook", "MacBook"),
              ("Macmini", "Mac mini"), ("iMacPro", "iMac Pro"), ("iMac", "iMac"), ("MacPro", "Mac Pro"))
MAC_IDS = {
    "Mac13,1": "Mac Studio", "Mac13,2": "Mac Studio",
    "Mac14,2": "MacBook Air", "Mac14,15": "MacBook Air", "Mac15,12": "MacBook Air", "Mac15,13": "MacBook Air",
    "Mac16,12": "MacBook Air", "Mac16,13": "MacBook Air",
    "Mac14,5": "MacBook Pro", "Mac14,6": "MacBook Pro", "Mac14,7": "MacBook Pro", "Mac14,9": "MacBook Pro",
    "Mac14,10": "MacBook Pro", "Mac15,3": "MacBook Pro", "Mac15,6": "MacBook Pro", "Mac15,7": "MacBook Pro",
    "Mac15,8": "MacBook Pro", "Mac15,9": "MacBook Pro", "Mac15,10": "MacBook Pro", "Mac15,11": "MacBook Pro",
    "Mac16,1": "MacBook Pro", "Mac16,5": "MacBook Pro", "Mac16,6": "MacBook Pro", "Mac16,7": "MacBook Pro",
    "Mac16,8": "MacBook Pro",
    "Mac14,3": "Mac mini", "Mac14,12": "Mac mini", "Mac16,10": "Mac mini", "Mac16,11": "Mac mini",
    "Mac14,13": "Mac Studio", "Mac14,14": "Mac Studio", "Mac15,14": "Mac Studio", "Mac16,9": "Mac Studio",
    "Mac14,8": "Mac Pro", "Mac15,4": "iMac", "Mac15,5": "iMac", "Mac16,2": "iMac", "Mac16,3": "iMac",
}
# product words in a computer name / host name ("Maintainer 的 MacBook Air", "example-MacBook-Pro.local")
NAME_WORDS = (("macbook air", "MacBook Air"), ("macbook-air", "MacBook Air"), ("macbook pro", "MacBook Pro"),
              ("macbook-pro", "MacBook Pro"), ("macbook", "MacBook"), ("mac mini", "Mac mini"),
              ("mac-mini", "Mac mini"), ("macmini", "Mac mini"), ("mac studio", "Mac Studio"),
              ("mac-studio", "Mac Studio"), ("imac", "iMac"), ("mac pro", "Mac Pro"), ("mac-pro", "Mac Pro"))
KINDS = {"laptop": "ti-device-laptop", "desktop": "ti-device-desktop", "server": "ti-server"}
KIND_LABELS = {"laptop": "Mac 笔记本", "desktop": "Mac 台式", "server": "Linux 主机"}


def clean(v, n: int = NAME_MAX) -> Optional[str]:
    """One short line of plain text, or None (junk the maker left in, or nothing)."""
    if not isinstance(v, str):
        return None
    s = " ".join(CTRL.sub(" ", v).split())[:n].strip()
    return None if s.lower() in JUNK else s


def _int(v, top: int = 1 << 40) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= top else None


# ---- worker side

def _run(cmd: list) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def _read(path: str) -> str:
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


def os_id(system: Optional[str] = None) -> str:
    s = (system or platform.system() or "").lower()
    return "macos" if s == "darwin" else s


def is_wsl(read: Callable = _read) -> bool:
    """Linux inside Windows (WSL): its kernel names Microsoft."""
    return "microsoft" in read("/proc/sys/kernel/osrelease").lower()


def cloud_provider(read: Callable = _read) -> str:
    """Positive local signals only. Never query a metadata service or infer cloud from a VM or hostname."""
    if read("/sys/devices/virtual/dmi/id/sys_vendor").strip().lower() == "amazon ec2":
        return "AWS"
    return {"aws": "AWS", "azure": "Azure", "gce": "Google Cloud", "digitalocean": "DigitalOcean",
            "aliyun": "阿里云"}.get(read("/run/cloud-init/cloud-id").strip().lower(), "")


def enrollment_cloud_id(server: str, previous: str = "", read: Callable = _read) -> str:
    """New Linux enrollments only. A cloned hostname and /etc/machine-id need not be unique.
    Keep the site-specific digest in the worker env so boot never depends on cloud-init timing."""
    provider = cloud_provider(read)
    if not provider or is_wsl(read):
        return ""
    instance = read("/var/lib/cloud/data/instance-id").strip()
    if provider == "AWS":
        # Prefer the live board tag to image contents, ignoring generic cloud-init placeholders.
        tag = read("/sys/devices/virtual/dmi/id/board_asset_tag").strip()
        instance = next((v for v in (tag, instance) if re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", v)), "")
    if instance and instance != "iid-datasource-none" and clean(instance):
        key = f"worker:{urlsplit(server).hostname}:{provider}:{instance}"
        return hashlib.sha256(key.encode()).hexdigest()[:32]
    return previous if re.fullmatch("[0-9a-f]{32}", previous) else secrets.token_hex(16)


def worker_host(hostname: str) -> str:
    """Keep the original hostname on existing installations, including after an upgrade."""
    ident = os.environ.get("AGENT_RUNTIME_CLOUD_ID")
    if ident and not re.fullmatch("[0-9a-f]{32}", ident):
        raise ValueError("Invalid cloud worker identity")
    return "cloud-" + ident if ident else hostname


# Older cloud workers accept site gateway grants only. Advertise support independently of login.
CLOUD_SUBSCRIPTIONS = "cloud_subscriptions_v1"
CLOUD_ADAPTERS = ("claude_code", "codex")


def is_cloud_host(host: Optional[str]) -> bool:
    """Match the enrollment identity, never a display label or a generic cloud-* hostname."""
    return bool(host and host.startswith("cloud-") and re.fullmatch(r"cloud-[0-9a-f]{32}", host))


def wsl_distro(run: Callable = _run) -> str:
    """A systemd user service may not inherit WSL_DISTRO_NAME. The UNC root also names the distribution."""
    if name := os.environ.get("WSL_DISTRO_NAME"):
        return name
    unc = run(["wslpath", "-w", "/"]).strip("\\").split("\\")
    return unc[1] if len(unc) == 2 and unc[0].lower() in ("wsl.localhost", "wsl$") else ""


def windows_disk(read: Callable = _read) -> str:
    """Where WSL shows the Windows drive that holds its disk file (written at install); C: when not known."""
    path = read(os.path.expanduser("~/.config/agent-runtime/windows-disk"))
    return path if path.startswith("/") else "/mnt/c"


def disk_usage(path, read: Callable = _read):
    """shutil.disk_usage. In WSL the Linux disk is a file on a Windows drive and says it has room (1 TB) that the
    drive may not have, so the reading with less free space counts."""
    own = shutil.disk_usage(path)
    if not is_wsl(read):
        return own
    try:
        drive = shutil.disk_usage(windows_disk(read))
    except OSError:   # Windows drives are not mounted here
        return own
    return drive if drive.free < own.free else own


def read_identity(system: Optional[str] = None, run: Callable = _run, read: Callable = _read,
                  hostname: Callable = socket.gethostname) -> dict:
    """{"os", "name", "model"}: the computer's own name and model; what cannot be read is None."""
    osn = os_id(system)
    if osn == "macos":
        return {"os": osn, "name": clean(run(["scutil", "--get", "ComputerName"])),
                "model": clean(run(["sysctl", "-n", "hw.model"]), MODEL_MAX)}
    try:
        host = hostname()
    except OSError:
        host = ""
    if osn == "linux":
        info = {"os": osn, "name": clean(host),
                "model": clean(read("/sys/devices/virtual/dmi/id/product_name"), MODEL_MAX)}
        if is_wsl(read):
            info.update(os="wsl", wsl_distro=wsl_distro(run), wsl_user=run(["id", "-un"]))
        elif provider := cloud_provider(read):
            info["model"] = clean(" · ".join(filter(None, [provider + " 云主机", info["model"]])), MODEL_MAX)
        return info
    return {"os": clean(osn, 16), "name": clean(host), "model": None}


def cpu_ticks(system: Optional[str] = None, read: Callable = _read):
    """Aggregate (busy, total) CPU counters. No process list or blocking measurement."""
    osn = os_id(system)
    try:
        if osn == "linux":
            fields = read("/proc/stat").partition("\n")[0].split()
            if len(fields) < 5 or fields[0] != "cpu":
                return None
            # Guest ticks are already counted in user and nice. I/O wait is idle.
            ticks = [int(v) for v in fields[1:9]]
            return sum(ticks) - sum(ticks[3:5]), sum(ticks)
        if osn == "macos":
            import ctypes as ct
            lib = ct.CDLL(None)
            host = lib.mach_host_self()
            try:
                ticks, count = (ct.c_uint * 4)(), ct.c_uint(4)
                # HOST_CPU_LOAD_INFO: user, system, idle, nice.
                if not lib.host_statistics(host, 3, ticks, ct.byref(count)) and count.value == 4:
                    return sum(ticks) - ticks[2], sum(ticks)
            finally:
                lib.mach_port_deallocate(ct.c_uint.in_dll(lib, "mach_task_self_"), host)
        if osn == "windows":
            import ctypes as ct
            idle, kernel, user = ct.c_ulonglong(), ct.c_ulonglong(), ct.c_ulonglong()
            if ct.windll.kernel32.GetSystemTimes(ct.byref(idle), ct.byref(kernel), ct.byref(user)):
                total = kernel.value + user.value
                return total - idle.value, total
    except (AttributeError, ValueError, OSError, TypeError):
        pass
    return None


def cpu_busy_pct(previous, current):
    """Only report a valid interval between two consecutive readings."""
    if previous and current:
        busy, total = current[0] - previous[0], current[1] - previous[1]
        if total > 0 and 0 <= busy <= total:
            return round(100 * busy / total, 1)
    return None


def read_memory(system: Optional[str] = None, run: Callable = _run, read: Callable = _read) -> dict:
    """Free / total memory in MB (None: not known). Never touches the work disk: the memory watchdog can keep
    sampling while an external volume is unresponsive."""
    osn = os_id(system)
    out = {"mem_avail_mb": None, "mem_total_mb": None}
    if osn == "linux":
        info = {}
        for line in read("/proc/meminfo").splitlines():
            k, _, v = line.partition(":")
            m = re.match(r"\s*(\d+)\s*kB", v)
            if m:
                info[k.strip()] = int(m.group(1)) // 1024
        out["mem_total_mb"], out["mem_avail_mb"] = info.get("MemTotal"), info.get("MemAvailable", info.get("MemFree"))
    elif osn == "macos":
        total = run(["sysctl", "-n", "hw.memsize"])
        out["mem_total_mb"] = int(total) // (1 << 20) if total.isdigit() else None
        vm = run(["vm_stat"])
        m = re.search(r"page size of (\d+) bytes", vm)
        if m:
            size = int(m.group(1))
            pages = 0
            for key in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
                pm = re.search(re.escape(key) + r":\s+(\d+)", vm)
                pages += int(pm.group(1)) if pm else 0
            out["mem_avail_mb"] = pages * size // (1 << 20) if pages else None
    return out


def read_resources(path, system: Optional[str] = None, run: Callable = _run, read: Callable = _read) -> dict:
    """Free / total memory and the free / total disk where the work directories are, in MB (None: not known)."""
    out = {"mem_avail_mb": None, "mem_total_mb": None, "disk_free_mb": None, "disk_total_mb": None}
    out.update(read_memory(system=system, run=run, read=read))
    out["cpu_count"] = os.cpu_count()   # orders per core when comparing machines (None: unknown)
    try:
        out["load1"] = round(os.getloadavg()[0], 2)   # queue for CPU and disk; cpu_busy_pct is low while all wait for I/O
    except (AttributeError, OSError):
        out["load1"] = None
    try:
        p = Path(path)
        while not p.exists() and p != p.parent:
            p = p.parent
        du = disk_usage(p, read)
        out["disk_free_mb"], out["disk_total_mb"] = du.free // (1 << 20), du.total // (1 << 20)
    except (OSError, ValueError, TypeError):
        pass
    return out


# ---- server side

def clean_report(r) -> dict:
    """A worker's report, kept to what is shown: short text and plain numbers; anything else is dropped."""
    if not isinstance(r, dict):
        return {}
    osn = clean(r.get("os"), 16)
    out = {"os": osn.lower() if osn and re.fullmatch(r"[A-Za-z0-9_-]{1,16}", osn) else None,
           "name": clean(r.get("name")), "model": clean(r.get("model"), MODEL_MAX)}
    if out["os"] == "wsl":
        # These values become PowerShell arguments. Reject the entire field if it contains shell syntax.
        for key, pattern in (("wsl_distro", r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,127}"),
                             ("wsl_user", r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")):
            value = r.get(key)
            if isinstance(value, str) and re.fullmatch(pattern, value):
                out[key] = value.strip()
        if r.get("wsl_opener") in ("/usr/local/bin/winopen", "~/.local/bin/winopen", ""):
            out["wsl_opener"] = r["wsl_opener"]
    for k in ("mem_avail_mb", "mem_total_mb", "disk_free_mb", "disk_total_mb"):
        out[k] = _int(r.get(k))
    return out


def clean_mem(r) -> Optional[dict]:
    """machine.mem of a heartbeat -> {high, psi_some, psi_full, mac_level, swap_pct, tasks: {task id: MB | None}}, or
    None (an older worker, or nothing usable)."""
    if not isinstance(r, dict) or not isinstance(r.get("high"), bool):
        return None
    out = {"high": r["high"], "mac_level": _int(r.get("mac_level"))}
    for k in ("psi_some", "psi_full", "swap_pct"):
        v = r.get(k)
        out[k] = v if type(v) in (int, float) and 0 <= v <= 100 else None
    from common import protection
    if check := protection.clean(r.get("protection")):
        out["protection"] = check
    for key in ("orders_used_mb", "orders_high_mb", "oom", "oom_kill", "group"):
        if (value := _int(r.get(key), (1 << 64) - 1)) is not None:
            out[key] = value
    tasks = r.get("tasks")
    out["tasks"] = ({t: _int(mb) for t, mb in list(tasks.items())[:200] if isinstance(t, str) and len(t) <= 64}
                    if isinstance(tasks, dict) else None)
    return out


def model_label(os_name: Optional[str], model: Optional[str], name: Optional[str] = None) -> Optional[str]:
    """MacBookAir10,1 -> MacBook Air; Mac14,3 -> Mac mini; otherwise a product word in the name; Linux: the
    DMI product name as it is."""
    if model:
        for prefix, label in MAC_PREFIX:
            if model.startswith(prefix):
                return label
        if model in MAC_IDS:
            return MAC_IDS[model]
    if os_name not in (None, "macos"):   # Linux / Windows: what the firmware says, as it is
        return model or None
    low = (name or "").lower()
    for word, label in NAME_WORDS:
        if word in low:
            return label
    if os_name == "macos":
        return "Mac" if not model else model
    return model or None


def kind_of(os_name: Optional[str], model: Optional[str], name: Optional[str] = None) -> str:
    """laptop (Mac 笔记本) | desktop (Mac 台式) | server (Linux 主机 / mini PC; also a machine that said nothing
    and whose name says no Mac)."""
    if os_name not in (None, "macos"):
        return "server"
    label = model_label(os_name, model, name)
    mac = os_name == "macos" or bool(label and label.startswith(("Mac", "iMac")))
    if not mac:
        return "server"
    return "laptop" if (label or "").startswith("MacBook") else "desktop"


def describe(info: Optional[dict], host: str, num: Optional[int] = None, note: Optional[str] = None) -> dict:
    """How /admin shows a machine (the 工位图 and the 设备 list alike)."""
    info = info or {}
    name = info.get("name") or host
    osn = info.get("os")
    label = model_label(osn, info.get("model"), name if info.get("name") else host)
    kind = kind_of(osn, info.get("model"), name if info.get("name") else host)
    os_label = OS_LABELS.get(osn or "", osn) if osn else ("macOS" if kind != "server" and label else None)
    sub = [x for x in (label, os_label) if x]
    return {"name": name, "reported_name": info.get("name"), "title": (f"{num}# " if num is not None else "未编号 ") + name,
            "kind": kind, "kind_label": KIND_LABELS[kind] if osn in (None, "macos", "linux") else "主机",
            "icon": KINDS[kind], "model": info.get("model"),
            "model_label": label, "os": osn, "os_label": os_label, "note": note,
            "sub": " · ".join(sub + ([note] if note else []))}
