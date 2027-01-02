"""the version-controlled 当前正式下载版本 of ROAN IDE, one per platform.

A site's ROAN_IDE_DOWNLOADS that is exactly the official three links of one older release
(mac.url / mac.x64_url / win.url = <official base>/<v>/ROAN-IDE-<v>-mac-arm64.dmg / -mac-x64.dmg / -win-x64.exe,
every version field present equal to <v>) follows MAC_VERSION / WIN_VERSION, each platform on its own, so no site's env
has to be edited per release. A platform already at or above its current version stays where it is.
The top-level version, when present, keeps its meaning: the Mac version (as in app.ide_downloads, Mac first).
Anything else is returned unchanged: a newer or equal version, a custom / non-official address, a missing,
partial, disabled or inconsistent config. Only those three URLs and the version fields are rewritten; every
other key is kept. Pure string work: no network, no files, no state.

Bump a platform's version only after its packages are verified in the official download directory.
"""
import re
from typing import Any

from common import deployment

# 切换 Mac 当前版本（如 0.1.8 正式签名包上传并验过后）：只改下面 MAC_VERSION 这一行；Windows 只改 WIN_VERSION。
MAC_VERSION = "0.1.43"
WIN_VERSION = "0.1.43"
OFFICIAL_BASE = deployment.IDE_RELEASE_BASE
_VERSION = r"\d+\.\d+\.\d+"
LINKS = {  # (platform, key) -> file suffix
    ("mac", "url"): "mac-arm64.dmg",
    ("mac", "x64_url"): "mac-x64.dmg",
    ("win", "url"): "win-x64.exe",
}


def official_url(version: str, suffix: str) -> str:
    return f"{OFFICIAL_BASE}/{version}/ROAN-IDE-{version}-{suffix}"


def _official_version(url: Any, suffix: str):
    if not isinstance(url, str):
        return None
    m = re.fullmatch(re.escape(OFFICIAL_BASE) + rf"/({_VERSION})/ROAN-IDE-({_VERSION})-" + re.escape(suffix),
                     url.strip())
    return m.group(1) if m and m.group(1) == m.group(2) else None


def _key(version: str) -> tuple:
    return tuple(int(part) for part in version.split("."))


CURRENT_VERSION = max(MAC_VERSION, WIN_VERSION, key=_key)  # derived: the newest release on any platform; never edit


def _disabled(d: dict) -> bool:
    return d.get("enabled") is False or bool(d.get("disabled"))


def follow_current(raw: Any) -> Any:
    """The config with an older complete official release moved to each platform's current version, else raw itself."""
    if not isinstance(raw, dict) or _disabled(raw):
        return raw
    platforms = {name: raw.get(name) for name in ("mac", "win")}
    if not all(isinstance(p, dict) and not _disabled(p) for p in platforms.values()):
        return raw
    versions = {_official_version(platforms[name].get(key), suffix) for (name, key), suffix in LINKS.items()}
    if len(versions) != 1 or None in versions:
        return raw
    (old,) = versions
    holders = [raw, *platforms.values()]
    if any("version" in d and (not isinstance(d["version"], str) or d["version"].strip() != old) for d in holders):
        return raw
    target = {"mac": max(old, MAC_VERSION, key=_key), "win": max(old, WIN_VERSION, key=_key)}
    if set(target.values()) == {old}:
        return raw
    out = dict(raw)
    for name in platforms:
        out[name] = dict(platforms[name])
    for (name, key), suffix in LINKS.items():
        out[name][key] = official_url(target[name], suffix)
    for d, version in ((out, target["mac"]), (out["mac"], target["mac"]), (out["win"], target["win"])):
        if "version" in d:
            d["version"] = version
    return out
