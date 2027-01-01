"""Names of countries and regions, and which addresses are the exits of a known proxy or VPN.

Both tables ship with the program and nothing is looked up outside. The pages get the same names from the answers.
"""
import ipaddress
import json
from bisect import bisect_right
from functools import lru_cache
from pathlib import Path

from server import i18n

HERE = Path(__file__).resolve().parent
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
def _exits():
    ranges = {4: ([], []), 6: ([], [])}
    for line in (HERE / "proxy_ranges.txt").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            net = ipaddress.ip_network(line)
            starts, ends = ranges[net.version]          # sorted and without overlaps in the file
            starts.append(int(net.network_address))
            ends.append(int(net.broadcast_address))
    return ranges


@lru_cache(maxsize=4096)
def proxy_exit(ip) -> bool:
    """Only for an address inside a published range. Anything else, even a likely one, is False."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    starts, ends = _exits()[address.version]
    at = bisect_right(starts, int(address)) - 1
    return at >= 0 and int(address) <= ends[at]
