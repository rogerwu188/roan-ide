"""The customer-installed ROAN OS release the main site offers, and whether it offers it.

self_host_release.json comes with a normal release of the main site and is written by the program that publishes it:
version, download address, signing public key, SHA-256 of install.py and source address. The six values of the
download page are made from it. A ROAN_SELF_HOST_* variable that is set replaces its own value. Without the file only
the variables count.
"""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from common import config, deployment

FILE = Path(__file__).with_name("self_host_release.json")
KEYS = ("PACKAGE", "SOURCE", "INSTALL", "BUILD", "UPGRADE", "BACKUP")
SWITCH = "self_host_enabled"         # meta key: "1" or "0", set by the main site's administrator
_FORMS = {"version": r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", "key": "[0-9a-f]{64}",
          "install_sha256": "[0-9a-f]{64}", "base": r"https://[A-Za-z0-9._~:/-]+[A-Za-z0-9]",
          "source": r"https://[A-Za-z0-9._~:/-]+"}


def valid(values) -> bool:
    return isinstance(values, dict) and values.keys() == _FORMS.keys() and all(
        isinstance(values[key], str) and re.fullmatch(form, values[key]) for key, form in _FORMS.items())


def read(path: Path = None):
    """The release information, None while there is none (or it is damaged)."""
    try:
        values = json.loads((path or FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return values if valid(values) else None


def commands(release) -> dict:
    base, version = release["base"], release["version"]
    # The public source names no main site, so a first installation has to be told which one to register with.
    main = f" --main https://{deployment.PRIMARY_HOST}" if deployment.PRIMARY_HOST else ""
    install = (f"(set -eu; f=$(mktemp); trap 'rm -f \"$f\"' EXIT; "
               f"curl -qfsS --proto '=https' --max-time 60 {base}/{version}/install.py -o \"$f\"; "
               f"printf '%s  %s\\n' {release['install_sha256']} \"$f\" | sha256sum -c -; "
               f"sudo python3 -I \"$f\" --source {base} --key {release['key']}{main} --lang zh)")
    return {"PACKAGE": f"{base}/{version}/site.tar.gz", "SOURCE": release["source"], "INSTALL": install,
            "BUILD": f"cd dispatch && python3 deploy/selfhost/build.py --version {version} --out ../../dist",
            "UPGRADE": "sudo roan-self upgrade", "BACKUP": "sudo roan-self backup"}


def values() -> dict:
    """{PACKAGE, SOURCE, INSTALL, BUILD, UPGRADE, BACKUP}, "" for one that nobody supplied."""
    release = read()
    made = commands(release) if release else {}
    return {key: config.get("ROAN_SELF_HOST_" + key).strip() or made.get(key, "") for key in KEYS}


def web(url) -> bool:
    """An https address without a login in it."""
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password
    except ValueError:
        return False


# ---- the switch
_chosen = False                      # what the main site's administrator chose, kept in step by load() and choose()


def forced():
    """True or False when the server's environment decides, None when the administrator does."""
    value = config.get("ROAN_SELF_HOST_ENABLED").strip()
    return value == "1" if value else None


def on() -> bool:
    fixed = forced()
    return _chosen if fixed is None else fixed


def choose(value: bool):
    global _chosen
    _chosen = bool(value)


def load(db):
    """At start. An installed site and a mirror have no switch, so nothing in their database can turn this on."""
    row = db.one("SELECT value FROM meta WHERE key=?", SWITCH)
    choose(bool(row) and row["value"] == "1")
