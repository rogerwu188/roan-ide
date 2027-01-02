"""Names of countries and regions, and which addresses are the exits of a known proxy or VPN.

Names come from scripts/build_regions.py (Unicode CLDR, see UNICODE-LICENSE.txt).
Lookups are offline. A site without bundled ranges can import its own copy next to its database.
"""
import ipaddress
import json
from bisect import bisect_right
from functools import lru_cache
from pathlib import Path

from common import config
from server import i18n

HERE = Path(__file__).resolve().parent
BUNDLED = HERE / "proxy_ranges.txt"
HAS_BUNDLE = BUNDLED.is_file()
UNKNOWN = "地区未知"


@lru_cache(maxsize=1)
def _table():
    return json.loads((HERE / "regions.json").read_text(encoding="utf-8"))


def names(codes) -> dict:
    """{code: {zh, en, ja, es, ko}} for the codes that stand for a place (not XX, T1 or an empty one)."""
    return {code: _table()[code] for code in sorted({c for c in codes if c in _table()})}


def name(code, lang="zh") -> str:
    """For text that leaves the server: exports and mail."""
    place = _table().get(code)
    return place[lang if lang in place else "zh"] if place else i18n.tr(lang, UNKNOWN)


@lru_cache(maxsize=1)
def _exits(path=BUNDLED, modified=0):
    ranges = {4: ([], []), 6: ([], [])}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ranges
    for line in lines:
        if line and not line.startswith("#"):
            net = ipaddress.ip_network(line)
            starts, ends = ranges[net.version]          # sorted and without overlaps in the file
            starts.append(int(net.network_address))
            ends.append(int(net.broadcast_address))
    return ranges


def proxy_exit(ip) -> bool:
    """Only for an address inside a published range. Anything else, even a likely one, is False."""
    if HAS_BUNDLE:
        return _lookup(ip, BUNDLED, 0)
    path = Path(config.get("AGENT_RUNTIME_DB")).with_name(BUNDLED.name)
    try:
        modified = path.stat().st_mtime_ns
    except FileNotFoundError:
        return False
    return _lookup(ip, path, modified)


@lru_cache(maxsize=4096)
def _lookup(ip, path, modified):
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    starts, ends = _exits(path, modified)[address.version]
    at = bisect_right(starts, int(address)) - 1
    return at >= 0 and int(address) <= ends[at]
