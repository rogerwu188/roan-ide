"""Memory protection of a Linux user service. The server builds commands from validated facts only."""
import re
from typing import Optional

DAEMON_MB = 512     # supervisor, current worker and up to three finishing earlier orders
PUBLISH_MB = 512    # each of the publisher and the local rehearsal
WORKER = re.compile(r"agent-runtime-worker(?:-([A-Za-z0-9._-]{1,40}))?\.service")
SYSTEM = re.compile(r"user(?:-[0-9]+)?\.slice|user@[0-9]+\.service")


def target(unit: str, publisher: bool) -> int:
    return DAEMON_MB + (2 * PUBLISH_MB if publisher and not WORKER.fullmatch(unit) and unit != "ar-daemon" else 0)


def clean(report) -> Optional[dict]:
    if not isinstance(report, dict):
        return None
    service = report.get("service")
    if not isinstance(service, str) or not WORKER.fullmatch(service):
        return None
    state = report.get("state")
    if state not in ("ok", "split", "min", "high", "unavailable"):
        return None
    levels = report.get("levels")
    if not isinstance(levels, dict) or len(levels) > 12:
        return None
    safe = {}
    for unit, mb in levels.items():
        if not isinstance(unit, str) or not (unit in (service, "app.slice", "ar-daemon") or SYSTEM.fullmatch(unit)):
            return None
        if mb is not None and (type(mb) is not int or not 0 <= mb < 1 << 44):
            return None
        safe[unit] = mb
    return dict(service=service, state=state, levels=safe, publisher=report.get("publisher") is True)


def details(raw) -> Optional[dict]:
    """No shell text, paths, or arbitrary unit names from a worker are ever offered for copying."""
    r = clean(raw)
    if not r:
        return None
    service = r["service"]
    commands, missing = [], []
    for unit, mb in r["levels"].items():
        want = target(unit, r["publisher"])
        if mb is not None and mb >= want:
            continue
        missing.append(dict(unit=unit, mb=mb, need=want))
        if unit != "ar-daemon":
            ctl = "sudo systemctl" if SYSTEM.fullmatch(unit) else "systemctl --user"
            commands.append(f"{ctl} set-property {unit} MemoryMin={want}M")
    if r["state"] in ("split", "high") or any(row["unit"] == "ar-daemon" for row in missing):
        name = WORKER.fullmatch(service)[1]
        if name:
            commands.append(f'bash "$(systemctl --user show {service} -p WorkingDirectory --value)/deploy/install-worker.sh"'
                            f' --protect --name {name}')
    if r["state"] != "ok" and not commands:
        commands.append(f"systemctl --user show {service} -p ControlGroup -p Delegate -p MemoryMin -p MemoryHigh")
    return dict(state=r["state"], missing=missing, command=" && ".join(commands))
